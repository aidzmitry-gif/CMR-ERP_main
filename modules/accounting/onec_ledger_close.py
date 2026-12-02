"""Certify a historical quarter using the already booked 1C operations."""

from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select, text

from modules.accounting import (
    onec_ledger_intake,
    onec_ledger_replay,
    opening_import,
    reports,
    service,
)
from modules.accounting.closing_commands import checksum
from modules.accounting.models import Audit, Period
from modules.accounting.onec_ledger_source import CLOSING_CLASSES

ACTION = "onec_ledger_quarter_certified"
ACTOR = onec_ledger_intake.ACTOR


class HistoricalReportPending(service.AccountingError):
    """The report still has controls to complete before saving the closed version."""


async def require_reopening_supported(session, org_id, month):
    protected = await session.scalar(select(Audit.id).where(
        Audit.organization_id == org_id, Audit.action == ACTION, Audit.actor == ACTOR,
        Audit.detail["through_month"].as_string() >= month,
    ).limit(1))
    if protected is not None:
        raise service.AccountingError("Квартал закрыт по данным 1С. Для исправления требуется новая сверка источника.")


def _monthly_checks(ledger, certificate, report, months):
    totals, movements, entries = Counter(), defaultdict(Counter), {}
    accounts = ledger["accountMetaByRef"]
    for row in report["movements"]:
        if not row["source"].startswith(onec_ledger_replay.PREFIX):
            raise service.AccountingError("В квартале есть проводки вне сверенного пакета 1С.")
        original = row.get("storno", row)
        side, amount = original["side"], int(Decimal(original["amount"]) * 100)
        month = row["date"][:7]
        category = "offBalance" if accounts[row["dimensions"]["onec_account"]]["OffBalance"] else "onBalance"
        totals[month, "Dr" if side == "debit" else "Cr", category] += amount
        movements[month][row["account"]] += amount if side == "debit" else -amount
        entries[row["source"]] = row["entry_id"]
    expected = {(month, side, category): cents for month, side, category, cents in ledger["monthDrCr"]
                if month in months}
    if totals != expected:
        raise service.AccountingError("Обороты закрываемого квартала в ERP и в книге 1С расходятся.")

    balances = Counter()
    for row in report["opening_movements"]:
        amount = int(Decimal(row["amount"]) * 100)
        balances[row["account"]] += amount if row["side"] == "debit" else -amount
    operations = defaultdict(list)
    for operation in certificate["sourceOperations"]:
        member = operation["month"]
        if member not in months:
            continue
        source_ids = {onec_ledger_replay.entry_source(
            operation["recorderType"], UUID(operation["recorder"]), row["period"][:10],
        ) for row in operation["lines"]}
        if not source_ids or not source_ids <= entries.keys():
            raise service.AccountingError("В ERP отсутствуют проведённые операции закрытия 1С.")
        operations[member].append({"class": operation["class"], "line_count": len(operation["lines"]),
                                   "entry_ids": sorted(entries[key] for key in source_ids)})
    result = []
    for month in months:
        balances.update(movements[month])
        control = certificate["months"][month]["closingWithAllSourceMovementsCents"]
        if (not control or any(balances[account] != amount for account, amount in control.items())
                or {item["class"] for item in operations[month]} != CLOSING_CLASSES):
            raise service.AccountingError(f"В ERP не подтверждены контрольное сальдо или операции 1С за {month}.")
        result.append({"month": month, "closing_balances_cents": control, "operations": operations[month],
                       "turnover_cents": {f"{side}.{category}": amount
                                          for (period, side, category), amount in totals.items() if period == month}})
    return result


def _result(saved):
    snapshot = saved.detail["snapshot"]
    if (checksum(snapshot) != saved.detail["digest"] or snapshot["organization_id"] != saved.organization_id
            or snapshot["quarter"] != saved.detail["quarter"]):
        raise service.AccountingError("Контрольная сумма сохранённого отчёта не совпадает с протоколом.")
    org_id, quarter = saved.organization_id, snapshot["quarter"]
    return {
        "organization_id": org_id, "quarter": quarter, "receipt_id": saved.id, "digest": saved.detail["digest"],
        "status": "closed", "months": snapshot["months"],
        "report_path": f"/accounting/organizations/{org_id}/quarters/{quarter}/historical-onec-report/{saved.id}",
    }


async def _verified_cutover_result(session, saved):
    result = _result(saved)
    snapshot = saved.detail["snapshot"]
    await onec_ledger_intake.require_cutover_protocol(
        session, saved.organization_id, snapshot["source_receipt_id"], snapshot["source_digest"],
        snapshot["cutover_plan_sha256"],
    )
    return result


async def active_cutover(session, org_id, quarter, months, periods):
    """Find a reviewed cutover whose three closed generations are still current."""
    saved = (await session.scalars(select(Audit).where(
        Audit.organization_id == org_id, Audit.action == ACTION, Audit.actor == ACTOR,
        Audit.detail["quarter"].as_string() == quarter,
        Audit.detail["snapshot"]["cutover_plan_sha256"].as_string().is_not(None),
    ))).one_or_none()
    if saved is None:
        return None
    result = await _verified_cutover_result(session, saved)
    checks = result["months"]
    if (tuple(row["month"] for row in checks) != months or any(
        (period := periods.get(row["month"])) is None
        or not period.closed or period.closed_generation != row["closed_generation"]
        or period.generation != row["closed_generation"]
        for row in checks
    )):
        raise service.AccountingError("Сохранённый протокол 1С расходится с состоянием месяцев.")
    return {"receipt_id": result["receipt_id"], "digest": result["digest"]}


async def saved_report(session, org_id, quarter, receipt_id):
    from modules.accounting.onec_cost_intake import is_fixture

    saved = await session.scalar(select(Audit).where(
        Audit.organization_id == org_id, Audit.id == receipt_id, Audit.action == ACTION, Audit.actor == ACTOR,
        Audit.detail["quarter"].as_string() == quarter,
    ))
    if saved is not None:
        snapshot = saved.detail["snapshot"]
        plan = snapshot.get("cutover_plan_sha256")
        if plan is None and not await is_fixture(session):
            return None
        result = await _verified_cutover_result(session, saved) if plan is not None else _result(saved)
        return {**result, "report": snapshot["report"]}
    return None


async def saved_report_sources(session, org_id, quarter, receipt_id, digest, kind, group):
    from modules.accounting.onec_vat_rehearsal import saved_groups

    report = await saved_report(session, org_id, quarter, receipt_id)
    if report is None:
        return None
    if report["digest"] != digest:
        raise service.AccountingError("Изменилась контрольная сумма сохранённого отчёта.")
    snapshot = report["report"]
    if kind == "cashflow":
        cashflow = snapshot.get("historical_cashflow")
        if cashflow is None:
            return None
        claims = ((row["activity"], row["recorder_type"], row["recorder"], row) for row in cashflow["details"])
    else:
        vat = snapshot.get("historical_vat")
        if vat is None:
            return None
        groups = await saved_groups(session, org_id, quarter, vat["receipt_id"], vat["digest"])
        claims = ((item["kind"], item["recorder_type"], item["recorder"], row)
                  for item in groups for row in item["ledger_lines"])
    fields = ("entry_id", "line_id", "date", "direction", "cents")
    return [{**{field: row[field] for field in fields}, "group": category,
             "recorder_type": recorder_type, "recorder": recorder,
             "posting_source": onec_ledger_replay.entry_source(recorder_type, UUID(recorder), row["date"])}
            for category, recorder_type, recorder, row in claims if group is None or group == category]


async def finalize(session, org_id, quarter, receipt_id, digest, *, historical_cash=None, historical_trial=None,
                   cutover_plan=None):
    from modules.accounting.onec_cash_rehearsal import verified_report
    from modules.accounting.onec_financial_rehearsal import verified_reports
    from modules.accounting.onec_vat_rehearsal import quarter_result
    from modules.accounting.quarter_closing import quarter_months

    await service.lock_organization(session, org_id)
    if cutover_plan is None:
        receipt, payload = await onec_ledger_intake.read_source(session, org_id, receipt_id, digest)
    else:
        receipt, payload = await onec_ledger_intake.read_booked_source(
            session, org_id, receipt_id, digest, cutover_plan=cutover_plan,
        )
        if historical_cash is None or historical_trial is None:
            raise service.AccountingError("Закрытие переноса требует сверки ДДС и контрольной ОСВ 1С.")
    cash_digest = checksum(historical_cash) if historical_cash is not None else None
    trial_digest = checksum(historical_trial) if historical_trial is not None else None
    previous = (await session.scalars(select(Audit).where(
        Audit.organization_id == org_id, Audit.action == ACTION, Audit.actor == ACTOR,
        Audit.detail["quarter"].as_string() == quarter,
    ))).one_or_none()
    if previous is not None:
        prior = previous.detail["snapshot"]
        if (prior["source_receipt_id"], prior["source_digest"], prior.get("cutover_plan_sha256")) != (
            receipt_id, digest, cutover_plan,
        ):
            raise service.AccountingError("Квартал уже закрыт по другому пакету 1С.")
        if cash_digest is not None and prior.get("historical_cash_digest") != cash_digest:
            raise service.AccountingError("Сохранённый отчёт относится к другому пакету движения денег 1С.")
        if trial_digest is not None and prior.get("historical_trial_digest") != trial_digest:
            raise service.AccountingError("Сохранённые отчёты относятся к другой контрольной ОСВ 1С.")
        return _result(previous)
    months = quarter_months(quarter)
    start, last = (date.fromisoformat(month + "-01") for month in (months[0], months[-1]))
    end = last.replace(day=monthrange(last.year, last.month)[1])
    certificate = payload["closing"]
    if receipt["cutover"] != start.isoformat() or receipt["through"] < end.isoformat() or not set(months) <= certificate["months"].keys():
        raise service.AccountingError("Исходный пакет 1С не покрывает весь квартал и дату начальных остатков.")
    booked = await onec_ledger_replay.booked_source(session, org_id, receipt_id, digest)
    opening = await opening_import.read_receipt(session, org_id, booked["result"]["opening_receipt_id"])
    if opening is None or opening["source_digest"] != checksum(payload["opening"]):
        raise service.AccountingError("Начальные остатки не подтверждены квитанцией ERP по исходному пакету.")
    historical_vat = await quarter_result(
        session, org_id, quarter, receipt_id, digest, cutover_plan=cutover_plan,
    )
    if cutover_plan is not None and historical_vat is None:
        raise service.AccountingError("Закрытие переноса требует сверки регистра НДС 1С.")
    before = await reports.report(session, org_id, start, end)
    checks = _monthly_checks(payload["book"]["source"], certificate, before, months)
    if before["pending_documents"] or len(before["opening_movements"]) != opening["control_totals"]["line_count"]:
        raise service.AccountingError("До закрытия нужно сверить начальные остатки и провести оставшиеся документы.")
    cashflow = None
    if historical_cash is not None:
        cashflow = await verified_report(session, org_id, months, end, digest, payload, historical_cash, opening, before)
    financial = None
    if historical_trial is not None:
        financial = await verified_reports(
            session, org_id, months, end, digest, payload, historical_trial, opening, before,
        )
    periods = {row.month: row for row in await session.scalars(select(Period).where(
        Period.organization_id == org_id, Period.month.in_(months),
    ))}
    if periods.keys() != set(months) or any(row.closed for row in periods.values()):
        raise service.AccountingError("Для подтверждения книги 1С все три месяца должны быть открыты.")
    for checked in checks:
        month = checked["month"]
        await service.validate_close_sources(session, org_id, month, historical_onec=True)
        period = periods[month]
        period.closed = True
        period.closed_generation = period.generation
        evidence = f"1С · сверка книги {digest} и принятых операций за {month}"
        period.evidence = {step: evidence for step in service.CLOSE_STEPS}
        checked["closed_generation"] = period.closed_generation
        await session.flush()
    after = await reports.report(session, org_id, start, end)
    balance_keys = ("trial_balance", "balance", "balance_movements")
    if any(after[key] != before[key] for key in balance_keys):
        raise service.AccountingError("После подтверждения закрытия изменились ОСВ или баланс бухгалтерской книги.")
    if after["status"] != "closed_periods":
        remaining = ", ".join(f"{item['code']} ({item['count']})" for item in after["review_items"])
        raise HistoricalReportPending(
            f"ОСВ остаётся предварительной. Открытые проверки — {remaining or 'нет'}, "
            f"непроведённых документов — {after['pending_documents']}."
        )
    snapshot = {"organization_id": org_id, "quarter": quarter, "source_receipt_id": receipt_id, "source_digest": digest,
                "opening_receipt_id": opening["receipt_id"], "months": checks,
                "report": {key: after[key] for key in (
                    "from", "to", "status", "pending_documents", "statutory_certified", *balance_keys,
                )}}
    if cutover_plan is not None:
        snapshot["cutover_plan_sha256"] = cutover_plan
        snapshot["closed_by"] = await session.scalar(text("select current_user"))
    if historical_vat is not None:
        snapshot["report"]["historical_vat"] = historical_vat
    if cashflow is not None:
        snapshot["historical_cash_digest"] = cash_digest
        snapshot["report"]["historical_cashflow"] = cashflow
    if financial is not None:
        pnl, accounts, balances = financial
        snapshot["historical_trial_digest"] = trial_digest
        snapshot["report"]["historical_pnl"] = pnl
        snapshot["report"]["historical_account_reconciliation"] = accounts
        snapshot["report"]["historical_balance_reconciliation"] = balances
    saved = Audit(organization_id=org_id, action=ACTION, actor=ACTOR, detail={
        "quarter": quarter, "through_month": months[-1], "snapshot": snapshot, "digest": checksum(snapshot),
    })
    session.add(saved)
    await session.flush()
    return _result(saved)
