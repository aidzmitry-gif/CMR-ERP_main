"""Bind the historical 1C VAT registers to posted ERP lines in the rehearsal."""

from calendar import monthrange
from collections import Counter
from datetime import date
from decimal import InvalidOperation

from sqlalchemy import select

from modules.accounting import onec_ledger_intake, onec_ledger_replay, onec_vat_source, service
from modules.accounting.closing_commands import checksum
from modules.accounting.models import Audit, Period
from modules.accounting.onec_cost_intake import is_fixture
from modules.accounting.quarter_closing import quarter_months

ACTION = "onec_vat_register_reconciled"
ACTOR = onec_ledger_intake.ACTOR


async def _saved(session, org_id, quarter):
    row = (await session.scalars(select(Audit).where(
        Audit.organization_id == org_id, Audit.action == ACTION, Audit.actor == ACTOR,
        Audit.detail["quarter"].as_string() == quarter,
    ))).one_or_none()
    if row is not None:
        snapshot = row.detail["snapshot"]
        if (snapshot["quarter"] != quarter or snapshot["organization_id"] != org_id
                or checksum(snapshot) != row.detail["digest"]):
            raise service.AccountingError("Не совпадает контрольная сумма сохранённого регистра НДС 1С.")
    return row


def _result(row):
    snap = row.detail["snapshot"]
    counts = Counter()
    cents = Counter()
    for group in snap["groups"]:
        counts[group["kind"]] += len(group["ledger_lines"])
        cents[group["kind"]] += group["cents"]
    return {"receipt_id": row.id, "digest": row.detail["digest"],
            "quarter": row.detail["quarter"], "ledger_lines": dict(counts),
            "signed_cents": dict(cents), "purchase_events": len(snap["purchase_events"])}


async def register(session, org_id, quarter, source_receipt_id, source_digest, vat):
    receipt, payload = await onec_ledger_intake.read_source(session, org_id, source_receipt_id, source_digest)
    await service.lock_organization(session, org_id)
    incoming = checksum(vat)
    previous = await _saved(session, org_id, quarter)
    if previous is not None:
        recorded = previous.detail["snapshot"]
        if (recorded["book_receipt_id"], recorded["book_digest"], recorded["vat_digest"]) != (
            source_receipt_id, source_digest, incoming,
        ):
            raise service.AccountingError("На квартал уже сохранён другой пакет регистра НДС 1С.")
        return _result(previous)
    months = quarter_months(quarter)
    start = date.fromisoformat(months[0] + "-01")
    last = date.fromisoformat(months[-1] + "-01")
    end = last.replace(day=monthrange(last.year, last.month)[1])
    if receipt["cutover"] > start.isoformat() or receipt["through"] < end.isoformat():
        raise service.AccountingError("Загруженная книга 1С не охватывает весь квартал регистра НДС.")
    await onec_ledger_replay.booked_source(session, org_id, source_receipt_id, source_digest)
    if await session.scalar(select(Period.id).where(
        Period.organization_id == org_id, Period.month.in_(months), Period.closed.is_(True),
    ).limit(1)) is not None:
        raise service.AccountingError("Для записи регистра НДС 1С все месяцы квартала должны быть открыты.")
    try:
        snapshot = onec_vat_source.reconcile(
            payload["book"]["source"], vat["registers"], vat["returns"],
            organization_ref=vat["organization_ref"], quarter=quarter, months=months,
        )
    except (KeyError, TypeError, ValueError, InvalidOperation) as error:
        raise service.AccountingError("Регистры НДС 1С не прошли сверку с книгой.") from error
    claims = ((group["recorder_type"], group["recorder"], line)
              for group in snapshot["groups"] for line in group["ledger_lines"])
    await onec_ledger_replay.bind_control_lines(session, org_id, end, source_digest, claims)
    snapshot.update(organization_id=org_id, source_organization_ref=vat["organization_ref"],
                    book_receipt_id=source_receipt_id, book_digest=source_digest, vat_digest=incoming)
    record = Audit(organization_id=org_id, action=ACTION, actor=ACTOR, detail={
        "quarter": quarter, "snapshot": snapshot, "digest": checksum(snapshot),
    })
    session.add(record)
    await session.flush()
    return _result(record)


async def month_coverage(session, org_id, month):
    if not await is_fixture(session):
        return set(), set()
    quarter = f"{month[:4]}-Q{(int(month[5:]) - 1) // 3 + 1}"
    saved = await _saved(session, org_id, quarter)
    if saved is None:
        return set(), set()
    covered_input, covered_output = set(), set()
    for group in saved.detail["snapshot"]["groups"]:
        if group["month"] == month:
            covered = covered_input if group["kind"].startswith("input_") else covered_output
            covered.update(line["line_id"] for line in group["ledger_lines"])
    return covered_input, covered_output


async def quarter_result(session, org_id, quarter, book_receipt_id, book_digest):
    saved = await _saved(session, org_id, quarter)
    if saved is None:
        return None
    snapshot = saved.detail["snapshot"]
    if (snapshot["book_receipt_id"], snapshot["book_digest"]) != (book_receipt_id, book_digest):
        raise service.AccountingError("Регистр НДС и закрываемая книга 1С ссылаются на разные загрузки.")
    return _result(saved)
