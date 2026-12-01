"""Review incomplete shipment costing using the existing transactional outbox."""

import logging
from calendar import monthrange
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
from re import fullmatch
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import func, literal, or_, select, true
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import aliased

from core.db.errors import is_retryable_transaction_error
from core.domain.models import OutboxEvent
from core.runtime.core import TICK_COMMIT_FAILURE
from core.services import nbrb
from modules.accounting import automatic_shipments, service
from modules.accounting import shipment_auto_post as posting
from modules.accounting.models import (
    Audit,
    Entry,
    Organization,
    Period,
    Policy,
    ShipmentAccountingReceipt,
    SourceControl,
)

logger = logging.getLogger(__name__)
MINSK = ZoneInfo("Europe/Minsk")
ACTOR = "system:shipment-cost-review"
ACTION = "shipment_cost_review_completed"
FAILED_ACTION = "shipment_cost_review_failed"
RETRY_DELAY = timedelta(minutes=1)


def configured_time(setting):
    setting = setting.strip()
    if not setting:
        return None
    if not fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", setting):
        raise ValueError("AIOS_ACCOUNTING_COST_REVIEW_TIME must be HH:MM in Europe/Minsk")
    return time.fromisoformat(setting)


def _now():
    return datetime.now(MINSK)


def _completed(day):
    return select(Audit.id).where(
        Audit.actor == ACTOR, Audit.action == ACTION, Audit.detail["day"].as_string() == day,
    )


def _last_failure(day, org_id):
    return select(
        Audit.id, Audit.detail["retry_after"].as_string().label("retry_after"),
        Audit.detail["scheduled_at"].as_string().label("scheduled_at"),
    ).where(
        Audit.organization_id == org_id, Audit.actor == ACTOR, Audit.action == FAILED_ACTION,
        Audit.detail["day"].as_string() == day,
    ).order_by(Audit.id.desc()).limit(1)


def _retry_clock(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


async def status_for_quarter(session, org_id, months, *, schedule: str):
    from modules.accounting.shipment_profit import physical_coverage

    successful = select(Audit.id).where(
        Audit.organization_id == org_id, Audit.actor == ACTOR, Audit.action == ACTION,
    ).order_by(Audit.id.desc()).limit(1).correlate(None)
    failure = aliased(Audit)
    failed_day = failure.detail["day"].as_string()
    completed = _completed(failed_day).where(Audit.organization_id == org_id).correlate(failure)
    unresolved = select(failure.id).where(
        failure.organization_id == org_id, failure.actor == ACTOR, failure.action == FAILED_ACTION,
        ~completed.exists(),
    ).order_by(failed_day.desc(), failure.id.desc()).limit(1).correlate(None)
    # Read both states together so a concurrent retry cannot disappear between queries.
    rows = (await session.execute(select(
        Audit.action,
        Audit.detail["day"].as_string().label("day"),
        Audit.detail["scheduled_at"].as_string().label("scheduled_at"),
        Audit.detail["completed_at"].as_string().label("completed_at"),
        Audit.detail["failed_at"].as_string().label("failed_at"),
        Audit.detail["retry_after"].as_string().label("retry_after"),
    ).where(or_(Audit.id == successful.scalar_subquery(), Audit.id == unresolved.scalar_subquery())))).mappings()
    states = {row["action"]: row for row in rows}
    last_run = states.get(ACTION)
    pending = states.get(FAILED_ACTION)
    start = date.fromisoformat(months[0] + "-01")
    last_month = date.fromisoformat(months[-1] + "-01")
    end = last_month.replace(day=monthrange(last_month.year, last_month.month)[1])
    review_time = configured_time(schedule)
    return {
        "time_zone": MINSK.key,
        "scheduled_time": review_time.isoformat(timespec="minutes") if review_time is not None else None,
        "last_run": ({key: last_run[key] for key in ("day", "scheduled_at", "completed_at")}
                     if last_run is not None else None),
        "pending_retry": ({key: pending[key] for key in ("day", "scheduled_at", "failed_at", "retry_after")}
                          if pending is not None else None),
        "quarter_coverage": await physical_coverage(session, org_id, start, end),
    }


async def tick(session, services, *, scheduled_time):
    if session.get_bind().dialect.name != "postgresql":
        return
    now = _now()
    today = now.date()
    due = datetime.combine(today, scheduled_time, MINSK)
    if now >= due and await _run_due_review(session, services, now, due):
        return
    # Start today's untried books first, then rotate failed reviews by their
    # most recent failure. A persistently failing book should not monopolize retries.
    failure = aliased(Audit)
    failed_day = failure.detail["day"].as_string()
    latest = _last_failure(failed_day, failure.organization_id).with_only_columns(Audit.id).correlate(failure)
    completed = _completed(failed_day).where(Audit.organization_id == failure.organization_id)
    last_due_day = today if now >= due else today - timedelta(days=1)
    retry_reviews = select(failed_day, failure.organization_id).where(
        failure.actor == ACTOR, failure.action == FAILED_ACTION, failed_day <= last_due_day.isoformat(),
        failure.detail["retry_after"].as_string() <= _retry_clock(now),
        failure.id == latest.scalar_subquery(), ~completed.exists(),
    ).order_by(failure.id)
    for day, org_id in await session.execute(retry_reviews):
        try:
            original_day = date.fromisoformat(day)
        except ValueError:
            continue
        original_due = datetime.combine(original_day, scheduled_time, MINSK)
        if await _run_due_review(session, services, now, original_due, retry_org_id=org_id):
            return


async def _run_due_review(session, services, now, due, *, retry_org_id=None):
    day = due.date()
    opted_in = select(Policy.id).where(
        Policy.organization_id == Organization.id, Policy.effective_from <= day,
        Policy.document_posting["auto_post_shipments"].as_boolean().is_(True),
    ).exists()
    day_key = day.isoformat()
    completed = _completed(day_key)
    retry_clock = _retry_clock(now)
    failure = _last_failure(day_key, Organization.id).correlate(Organization).lateral()
    eligible = failure.c.id.is_(None)
    if retry_org_id is not None:
        eligible = (Organization.id == retry_org_id) & (failure.c.retry_after <= retry_clock)
    # Match the WMS and ledger lock. One transaction per organization lets
    # another worker claim a different organization while this review runs.
    candidate = (
        select(Organization.id).outerjoin(failure, true())
        .where(
            opted_in, ~completed.where(Audit.organization_id == Organization.id).exists(),
            eligible,
        )
        .order_by(Organization.id)
        .limit(1)
        .with_for_update(of=Organization, skip_locked=True)
    )
    org_id = await session.scalar(candidate)
    if org_id is None:
        return False
    # Recheck in a fresh statement after obtaining the lock.
    if await session.scalar(select(completed.where(Audit.organization_id == org_id).exists())):
        return True
    latest_failure = (await session.execute(_last_failure(day_key, org_id))).one_or_none()
    if latest_failure is not None and (retry_org_id is None or latest_failure.retry_after > retry_clock):
        return True
    scheduled_at = latest_failure.scheduled_at if latest_failure is not None else due.isoformat()
    schedule = {"day": day.isoformat(), "scheduled_at": scheduled_at}
    previous_failure_id = latest_failure.id if latest_failure is not None else None
    recover = partial(_record_rolled_back_failure, services, org_id, schedule, previous_failure_id)
    try:
        async with session.begin_nested():
            result = await _review(session, services, org_id, day)
            service.audit(session, org_id, ACTOR, ACTION,
                          {**schedule, "completed_at": _now().isoformat(), **result})
    except Exception as error:
        if is_retryable_transaction_error(error) or (isinstance(error, DBAPIError) and error.connection_invalidated):
            try:
                await recover(session)
            except Exception:
                logger.exception("could not record rolled-back shipment cost review for organization %s", org_id)
            raise
        service.audit(session, org_id, ACTOR, FAILED_ACTION, _failure_detail(schedule))
        logger.exception("shipment cost review failed for organization %s", org_id)
    session.info[TICK_COMMIT_FAILURE] = recover
    return True


def _failure_detail(schedule):
    failed_at = _now()
    return {
        **schedule, "failed_at": failed_at.isoformat(), "retry_after": _retry_clock(failed_at + RETRY_DELAY),
    }


async def _record_rolled_back_failure(services, org_id, schedule, previous_failure_id, session):
    # Roll back the whole review and give up its book lock before opening a fresh transaction.
    detail = _failure_detail(schedule)
    await session.rollback()
    async with services.db.session_factory.begin() as journal:
        await service.lock_organization(journal, org_id)
        day = detail["day"]
        completed = _completed(day).where(Audit.organization_id == org_id)
        if await journal.scalar(select(completed.exists())):
            return
        latest_failure_id = await journal.scalar(_last_failure(day, org_id).with_only_columns(Audit.id))
        if latest_failure_id == previous_failure_id:
            service.audit(journal, org_id, ACTOR, FAILED_ACTION, detail)


async def _review(session, services, org_id, today):
    from modules.sales.accounting_ownership import DealOwnership
    from modules.sales.models import DealDocument
    from modules.wms.invoice_shipments import PhysicalShipmentAct as Act

    last_closed = await session.scalar(select(func.max(Period.month)).where(
        Period.organization_id == org_id, Period.closed.is_(True),
    ))
    source = literal(f"wms:physical-shipment:{org_id}:") + Act.source_key
    receipt = ShipmentAccountingReceipt
    ledger = aliased(Entry)
    existing_entry = select(ledger.id).where(
        ledger.organization_id == org_id, ledger.source == source, ledger.operation == "inventory_sale",
    ).correlate(Act).exists()
    invoice_owner = select(DealOwnership.deal_id).where(
        DealOwnership.deal_id == DealDocument.deal_id, DealOwnership.organization_id == org_id,
    ).correlate(DealDocument).exists()
    automatic = select(Policy.document_posting["auto_post_shipments"].as_boolean()).where(
        Policy.organization_id == org_id, Policy.effective_from <= Act.operation_date,
    ).order_by(Policy.effective_from.desc()).limit(1).correlate(Act).scalar_subquery()
    query = select(
        Act.id, Act.source_key, Act.document_id, Act.digest, Act.operation_date,
        receipt.id.label("receipt_id"), Entry.id.label("anchor"), SourceControl.entry_id.label("registered"),
        SourceControl.version.label("registered_version"), existing_entry.label("existing_entry"),
        DealDocument.number.label("document_number"),
    ).outerjoin(receipt, (receipt.organization_id == org_id) & (receipt.source == source)).outerjoin(
        Entry, (Entry.id == receipt.anchor_entry_id) & (Entry.organization_id == org_id)
        & (Entry.source == source) & (Entry.operation == "inventory_sale") & (Entry.source_version == 1)
        & (Entry.operation_date == Act.operation_date) & (receipt.act_digest == Act.digest),
    ).outerjoin(SourceControl, (SourceControl.organization_id == org_id) & (SourceControl.source == source)).outerjoin(
        DealDocument, (DealDocument.id == Act.document_id) & (DealDocument.kind == "invoice")
        & (DealDocument.version == Act.document_version) & (DealDocument.content_sha256 == Act.content_sha256)
        & invoice_owner,
    ).where(
        Act.organization_id == org_id, Act.operation_date <= today, automatic.is_(True),
    ).order_by(Act.operation_date, Act.id)
    if last_closed is not None:
        closed_start = date.fromisoformat(last_closed + "-01")
        query = query.where(Act.operation_date >= date(
            closed_start.year + int(closed_start.month == 12), closed_start.month % 12 + 1, 1,
        ))
    acts = (await session.execute(query)).all()
    matched = 0
    pending = []
    sales = getattr(services, "sales_source", None)
    wms = getattr(services, "wms_reservations", None)
    holds = {item.detail["source"]: item for item in await posting._latest_pending(session, org_id, {})} if acts else {}
    for act in acts:
        if act.anchor is not None and act.anchor == act.registered and act.registered_version == 1:
            matched += 1
            continue
        if (act.existing_entry or act.receipt_id is not None or act.registered is not None
                or act.registered_version not in (None, 1)):
            state = "accounting_source_conflict"
        else:
            state = await _review_act(session, services, org_id, act, holds, wms, sales)
        pending.append({
            "act_id": act.id, "source_key": act.source_key, "document_id": act.document_id,
            "document_number": act.document_number, "operation_date": act.operation_date.isoformat(), "state": state,
        })
    return {"checked": len(acts), "matched_postings": matched, "pending": pending}


async def _review_act(session, services, org_id, act, holds, wms, sales):
    payload = {"organization_id": org_id, "act_id": act.id, "document_id": act.document_id,
               "source_key": act.source_key, "digest": act.digest}
    origins = (await session.scalars(select(OutboxEvent).where(
        OutboxEvent.event_type == posting.EVENT_TYPE,
        OutboxEvent.payload["organization_id"].as_string() == str(org_id),
        or_(OutboxEvent.payload["act_id"].as_string() == str(act.id),
            OutboxEvent.payload["source_key"].as_string() == act.source_key),
    ))).all()
    exact = [
        event for event in origins
        if event.version == 1 and event.payload == payload
        and all(type(event.payload[key]) is int for key in ("organization_id", "act_id", "document_id"))
    ]
    if len(exact) != len(origins):
        return "shipment_event_conflict"
    if any(event.processed_at is None for event in exact):
        return "queued"
    source_key = f"wms:physical-shipment:{org_id}:{act.source_key}"
    recovery_state = None
    if exact:
        hold = holds.get(source_key)
        if hold is not None and hold.detail["origin_event_id"] in {event.id for event in exact}:
            dependency = await _processed_dependency(session, services, org_id, hold.detail)
            if dependency is not None:
                services.event_bus.emit(
                    session, posting.RETRY_EVENT, {"hold_id": hold.id, "dependency_event_id": dependency},
                )
                return "queued_verified_dependency"
            status = await posting.automation_for_closing(session, org_id, act.source_key, sales_source=sales)
            if status and status["state"] == "queued":
                return "queued"
            code = hold.detail["code"]
            if code == posting.SOURCE_EVIDENCE_HOLD:
                recovery_state = "queued_verified_source"
            elif code == posting.ACCOUNTS_HOLD:
                try:
                    await automatic_shipments.effective_settings(session, org_id, act.operation_date)
                except ValueError:
                    return code
                recovery_state = "queued_verified_accounts"
            else:
                return code
        else:
            status = await posting.automation_for_closing(session, org_id, act.source_key, sales_source=sales)
            if status is not None:
                return status["state"]

    # A missing origin or malformed retry can hide a hold from the pending list.
    if recovery_state is None:
        posting_history = await session.scalar(select(Audit.id).where(
            Audit.organization_id == org_id, Audit.actor == posting.ACTOR,
            Audit.action.in_(("shipment_auto_held", "shipment_auto_posted")),
            Audit.detail["source"].as_string() == source_key,
        ).limit(1))
        if posting_history is not None:
            return "posting_evidence_missing"

    # The source may have become readable since the first delivery.
    if wms is None or sales is None:
        return "shipment_evidence_unverified"
    try:
        result = await wms.accounting_shipment_source(session, org_id, act.source_key, sales)
    except (HTTPException, ValueError):
        return "shipment_evidence_unverified"
    source = (result or {}).get("receipt")
    if (not source or source["act_id"] != act.id or source["digest"] != act.digest
            or source["snapshot"]["document_id"] != act.document_id):
        return "shipment_evidence_unverified"
    services.event_bus.emit(session, posting.EVENT_TYPE, payload)
    return recovery_state or ("queued_missed_posting" if exact else "queued_missing_event")


async def _processed_dependency(session, services, org_id, detail):
    payload = OutboxEvent.payload
    code = detail.get("code")
    if code == "missing_package":
        kind = posting.PACKAGE_EVENT
        source = payload["invoice_id"].as_string() == str(detail.get("document_id"))
    elif code == posting.QUOTE_HOLD:
        kind = nbrb.QUOTE_AVAILABLE
        source = (payload["currency"].as_string() == detail.get("currency")) & (
            payload["rate_date"].as_string() == detail.get("rate_date"))
    elif code in ("purchase_not_posted", "earlier_shipment_pending"):
        kind = posting.ENTRY_EVENT
        key = ("procurement:receipt:" + str(detail.get("purchase_id"))
               if code == "purchase_not_posted" else detail.get("predecessor_source"))
        source = (payload["organization_id"].as_string() == str(org_id)) & (payload["source"].as_string() == key)
    else:
        return None
    attempt = detail.get("event_id")
    if type(attempt) is not int:
        return None
    candidates = (await session.scalars(select(OutboxEvent).where(
        OutboxEvent.event_type == kind, OutboxEvent.version == 1, OutboxEvent.processed_at.is_not(None),
        OutboxEvent.id > attempt, source,
    ).order_by(OutboxEvent.id.desc()))).all()
    for dependency in candidates:
        if kind == nbrb.QUOTE_AVAILABLE:
            selector = await posting._quote_dependency(session, dependency)
        else:
            match = await posting._dependency(session, services, dependency)
            selector = match[1] if match is not None and match[0] == org_id else None
        if selector and all(detail.get(key) == value for key, value in selector.items()):
            return dependency.id
    return None
