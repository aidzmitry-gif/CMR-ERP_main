"""Admit the verified native 1C source to the isolated rehearsal database."""

import hashlib
import json
from datetime import date

from sqlalchemy import select

from modules.accounting import onec_ledger_source, service
from modules.accounting.closing_commands import checksum
from modules.accounting.financial_closing import canonical
from modules.accounting.models import Audit
from modules.accounting.onec_cost_intake import require_fixture

ACTOR = "system:onec-ledger-rehearsal"
ACTION = "onec_ledger_source_verified"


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


async def admit(session, org_id, payload, expected_digest):
    await require_fixture(session)
    org = await service.lock_organization(session, org_id)
    payload, cutover, through, summary = verified_payload(payload, expected_digest, org.unp)
    query = select(Audit).where(
        Audit.organization_id == org_id, Audit.actor == ACTOR, Audit.action == ACTION,
        Audit.detail["cutover"].as_string() == cutover.isoformat(),
        Audit.detail["through"].as_string() == through.isoformat(),
    )
    saved = (await session.scalars(query)).one_or_none()
    if saved is not None:
        if saved.detail["digest"] != expected_digest or checksum(saved.detail["payload"]) != expected_digest:
            raise service.AccountingError("На этот период уже принят другой пакет книги 1С.")
        return _receipt(saved)
    saved = Audit(organization_id=org_id, actor=ACTOR, action=ACTION, detail={
        "cutover": cutover.isoformat(), "through": through.isoformat(),
        "digest": expected_digest, "review": summary, "payload": payload,
    })
    session.add(saved)
    await session.flush()
    return _receipt(saved)


async def read_source(session, org_id, receipt_id, expected_digest):
    await require_fixture(session)
    saved = await session.scalar(select(Audit).where(
        Audit.id == receipt_id, Audit.organization_id == org_id, Audit.actor == ACTOR, Audit.action == ACTION,
    ))
    if (saved is None or saved.detail["digest"] != expected_digest
            or checksum(saved.detail["payload"]) != expected_digest):
        raise service.AccountingError("Квитанция книги 1С не совпадает с исходным пакетом.")
    return _receipt(saved), saved.detail["payload"]
