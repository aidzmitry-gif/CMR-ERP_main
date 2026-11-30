"""Deliver trusted fixture exports through the existing outbox and background loop."""
import re
from datetime import datetime, timedelta

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import aliased

from modules.accounting import cost_review_schedule, onec_sale_cost, service
from modules.accounting.models import Audit, Organization

EVENT = "accounting.onec_cost_export_received"
SOURCE = "onec_cost_export_received"
APPLIED = "onec_cost_export_applied"
REJECTED = "onec_cost_export_rejected"
ACTOR = "system:onec-cost-intake"


async def is_fixture(session):
    if session.get_bind().dialect.name != "postgresql":
        return False
    database, marker, address = (await session.execute(text("""
        SELECT current_database(), shobj_description(oid, 'pg_database'), host(inet_server_addr())
        FROM pg_database WHERE datname = current_database()
    """))).one()
    return bool(re.fullmatch(r"acc_test_[0-9a-f]{32}", database)
                and marker == f"crm-acc-fixture:{database}" and address == "127.0.0.1")


async def require_fixture(session):
    if not await is_fixture(session):
        raise service.AccountingError("A marked loopback ERP fixture database is required.")


async def stage(session, org_id, package):
    await require_fixture(session)
    await service.lock_organization(session, org_id)
    digest = service.digest(package)
    saved = await session.scalar(select(Audit).where(
        Audit.organization_id == org_id, Audit.actor == ACTOR, Audit.action == SOURCE,
        Audit.detail["digest"].as_string() == digest,
    ))
    if saved is None:
        # An admitted sale must block closing even before its notification is delivered.
        for sale in [*package.observations, *package.correction_observations]:
            await onec_sale_cost.observe(session, org_id, sale, ACTOR)
        received_at = await session.scalar(select(func.clock_timestamp()))
        saved = Audit(organization_id=org_id, actor=ACTOR, action=SOURCE, created_at=received_at,
                      detail={"digest": digest, "package": package.model_dump(mode="json")})
        session.add(saved)
        await session.flush()
    return {"organization_id": org_id, "source_id": saved.id, "digest": digest}


async def deliver(session, event_bus, org_id, source_id, digest, *, night=None):
    source = await session.scalar(select(Audit).where(
        Audit.id == source_id, Audit.organization_id == org_id,
        Audit.actor == ACTOR, Audit.action == SOURCE, Audit.detail["digest"].as_string() == digest,
    ))
    if source is None:
        return
    await service.lock_organization(session, org_id)
    previous = select(Audit.id).where(
        Audit.organization_id == org_id, Audit.actor == ACTOR,
        Audit.detail["source_id"].as_integer() == source_id,
    )
    terminal = Audit.action == APPLIED
    if night is not None:
        terminal = or_(terminal, (Audit.action == REJECTED) & (Audit.detail["night"].as_string() == night))
    if await session.scalar(previous.where(terminal).limit(1)) is not None:
        return

    audit = {"source_id": source_id, "digest": digest, "night": night}
    try:
        async with session.begin_nested():
            package = onec_sale_cost.Export.model_validate(source.detail.get("package"))
            if service.digest(package) != digest:
                raise service.AccountingError("Контрольная сумма выгрузки 1С не совпадает.")
            entries = await onec_sale_cost.apply_export(session, org_id, package, ACTOR, event_bus)
            service.audit(session, org_id, ACTOR, APPLIED, {**audit, "entry_ids": entries})
    except (service.AccountingError, ValidationError, HTTPException) as error:
        if isinstance(error, HTTPException):
            if error.status_code != 409:
                raise
            reason = error.detail
        else:
            reason = str(error) if isinstance(error, service.AccountingError) else "Некорректная выгрузка 1С."
        service.audit(session, org_id, ACTOR, REJECTED, {**audit, "reason": reason})


async def on_ready(payload, ctx):
    org_id, source_id, digest = (payload.get(key) for key in ("organization_id", "source_id", "digest"))
    if type(org_id) is not int or org_id < 1 or type(source_id) is not int or source_id < 1:
        return
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return
    await require_fixture(ctx.session)
    await deliver(ctx.session, ctx.services.event_bus, org_id, source_id, digest)


async def tick(session, services, *, scheduled_time):
    await require_fixture(session)
    now = cost_review_schedule._now()
    due = datetime.combine(now.date(), scheduled_time, cost_review_schedule.MINSK)
    if now < due:
        due -= timedelta(days=1)
    night = due.date().isoformat()
    result = aliased(Audit)
    outcomes = select(result.id).where(
        result.organization_id == Audit.organization_id, result.actor == ACTOR,
        result.detail["source_id"].as_integer() == Audit.id,
    )
    processed = outcomes.where(
        or_(result.action == APPLIED,
            (result.action == REJECTED) & (result.detail["night"].as_string() == night)),
    ).exists()
    candidate = (select(Audit.organization_id, Audit.id, Audit.detail["digest"].as_string())
                 .join(Organization, Organization.id == Audit.organization_id)
                 .where(Audit.actor == ACTOR, Audit.action == SOURCE, Audit.created_at <= due, ~processed)
                 .order_by(outcomes.where(result.action == REJECTED).exists(), Audit.id)
                 .limit(1).with_for_update(of=Organization, skip_locked=True))
    source = (await session.execute(candidate)).one_or_none()
    if source is not None:
        await deliver(session, services.event_bus, *source, night=night)
