"""Validate and record a verified native 1C source and its cutover protocol."""

import hashlib
import json
import re
from datetime import date

from sqlalchemy import select

from modules.accounting import onec_ledger_source, service
from modules.accounting.closing_commands import checksum
from modules.accounting.financial_closing import canonical
from modules.accounting.models import Audit
from modules.accounting.onec_cost_intake import is_fixture, require_fixture

ACTOR = "system:onec-ledger-rehearsal"
ACTION = "onec_ledger_source_verified"
CUTOVER_BOOKED_ACTION = "onec_ledger_cutover_booked"


def _receipt(row):
    detail = row.detail
    return {
        "receipt_id": row.id,
        "organization_id": row.organization_id,
        "cutover": detail["cutover"],
        "through": detail["through"],
        "digest": detail["digest"],
        "review": detail["review"],
        "posted": False,
    }


def verified_payload(payload, expected_digest, organization_unp):
    serialized = canonical(payload)
    if hashlib.sha256(serialized.encode()).hexdigest() != expected_digest:
        raise service.AccountingError("Не совпадает контрольная сумма пакета книги 1С.")
    payload = json.loads(serialized)
    try:
        book, certificate, opening = (payload[key] for key in ("book", "closing", "opening"))
        scope, source = book["scope"], book["source"]
        if scope["authorizedUNP"] != organization_unp or opening["organizationUNP"] != organization_unp:
            raise service.AccountingError("Книга 1С и начальные остатки должны относиться к выбранному юрлицу.")
        cutover, through = date.fromisoformat(opening["cutover"]), date.fromisoformat(scope["through"])
        if cutover.day != 1 or cutover > through or any(
            not cutover <= date.fromisoformat(row["period"][:10]) <= through for row in source["ledger"]
        ):
            raise service.AccountingError("Строки книги 1С выходят за границы переноса.")
        summary = onec_ledger_source.review(source, certificate, opening=opening)
    except service.AccountingError:
        raise
    except (KeyError, TypeError, ValueError) as error:
        raise service.AccountingError("Пакет книги 1С не прошёл контроль перед переносом.") from error
    return payload, cutover, through, summary


async def _admission_for_period(session, org_id, cutover, through):
    return (await session.scalars(select(Audit).where(
        Audit.organization_id == org_id, Audit.actor == ACTOR, Audit.action == ACTION,
        Audit.detail["cutover"].as_string() == cutover.isoformat(),
        Audit.detail["through"].as_string() == through.isoformat(),
    ))).one_or_none()


async def _record_admission(session, org_id, payload, cutover, through, summary, digest, *, cutover_plan=None):
    detail = {"cutover": cutover.isoformat(), "through": through.isoformat(),
              "digest": digest, "review": summary, "payload": payload}
    if cutover_plan is not None:
        detail["cutover_plan_sha256"] = cutover_plan
    saved = Audit(organization_id=org_id, actor=ACTOR, action=ACTION, detail=detail)
    session.add(saved)
    await session.flush()
    return _receipt(saved)


async def admit(session, org_id, payload, expected_digest):
    await require_fixture(session)
    org = await service.lock_organization(session, org_id)
    payload, cutover, through, summary = verified_payload(payload, expected_digest, org.unp)
    saved = await _admission_for_period(session, org_id, cutover, through)
    if saved is not None:
        if (saved.detail.get("cutover_plan_sha256") is not None or saved.detail["digest"] != expected_digest
                or checksum(saved.detail["payload"]) != expected_digest):
            raise service.AccountingError("На этот период уже принят другой пакет книги 1С.")
        return _receipt(saved)
    return await _record_admission(session, org_id, payload, cutover, through, summary, expected_digest)


async def _read_admission(session, org_id, receipt_id, expected_digest):
    saved = await session.scalar(select(Audit).where(
        Audit.id == receipt_id, Audit.organization_id == org_id, Audit.actor == ACTOR, Audit.action == ACTION,
    ))
    if (saved is None or saved.detail["digest"] != expected_digest
            or checksum(saved.detail["payload"]) != expected_digest):
        raise service.AccountingError("Квитанция книги 1С не совпадает с исходным пакетом.")
    return saved


async def read_source(session, org_id, receipt_id, expected_digest):
    await require_fixture(session)
    saved = await _read_admission(session, org_id, receipt_id, expected_digest)
    if saved.detail.get("cutover_plan_sha256") is not None:
        raise service.AccountingError("Книга принята вне учебного переноса.")
    return _receipt(saved), saved.detail["payload"]


async def require_cutover_protocol(session, org_id, receipt_id, digest, plan):
    if not isinstance(plan, str) or not re.fullmatch(r"[0-9a-f]{64}", plan):
        raise service.AccountingError("Некорректная контрольная сумма плана переноса 1С.")
    protocol = (await session.scalars(select(Audit.id).where(
        Audit.organization_id == org_id, Audit.action == CUTOVER_BOOKED_ACTION,
        Audit.detail["receipt_id"].as_integer() == receipt_id,
        Audit.detail["source_digest"].as_string() == digest,
        Audit.detail["plan_sha256"].as_string() == plan,
    ))).one_or_none()
    if protocol is None:
        raise service.AccountingError("Историческая книга 1С не подтверждена протоколом переноса.")


async def read_booked_source(session, org_id, receipt_id, expected_digest, *, cutover_plan=None):
    """Resolve a posted cutover, or a marked rehearsal when no plan is required."""
    saved = await _read_admission(session, org_id, receipt_id, expected_digest)
    plan = saved.detail.get("cutover_plan_sha256")
    if cutover_plan is not None and cutover_plan != plan:
        raise service.AccountingError("Квитанция книги 1С относится к другому плану переноса.")
    if plan is not None:
        await require_cutover_protocol(session, org_id, receipt_id, expected_digest, plan)
    elif not await is_fixture(session):
        raise service.AccountingError("Историческая книга 1С не подтверждена протоколом переноса.")
    return _receipt(saved), saved.detail["payload"]
