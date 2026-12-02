"""Review and compose a quarter close from authenticated monthly transfers."""
import re
from calendar import monthrange
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from fastapi.encoders import jsonable_encoder
from sqlalchemy import and_, func, select, text

from modules.accounting import (
    budget_cashflow,
    closing_automation,
    closing_commands,
    closing_controls,
    expense_budget_analysis,
    expenses,
    financial_closing,
    fixed_assets,
    foreign_trade_register,
    fx_revaluation,
    input_vat_register,
    monthly_fx_closing,
    onec_ledger_close,
    output_vat_register,
    reports,
    service,
    trade_settlement_report,
)
from modules.accounting.closing_commands import checksum
from modules.accounting.expense_models import ExpenseArticleAttribution
from modules.accounting.models import (
    Entry,
    FinancialCloseReceipt,
    FinancialQuarterCloseReceipt,
    FinancialReopenItem,
    OpeningImportReceipt,
    Organization,
    Period,
)
from modules.accounting.schemas import FinancialCloseInput, FinancialQuarterCloseInput


class QuarterReceiptIntegrityError(service.AccountingError):
    """The saved protocol or one of its monthly members failed verification."""


def quarter_months(quarter: str) -> tuple[str, ...]:
    match = re.fullmatch(r"([0-9]{4})-Q([1-4])", quarter)
    if match is None or match[1] == "0000":
        raise service.AccountingError("Укажите квартал в формате 2026-Q3.")
    first = 3 * (int(match[2]) - 1) + 1
    return tuple(f"{match[1]}-{month:02}" for month in range(first, first + 3))


async def readiness(session, org_id: int, quarter: str, *, automatic_evidence=False, procurement=None,
                    recovered_cost_reviews=None, sales_source=None) -> dict:
    months = quarter_months(quarter)
    await service.lock_organization(session, org_id)
    periods = {row.month: row for row in await session.scalars(select(Period).where(
        Period.organization_id == org_id, Period.month.in_(months),
    ).execution_options(populate_existing=True))}
    closed_months = [row.month for row in periods.values() if row.closed]
    if closed_months:
        try:
            cutover = await onec_ledger_close.active_cutover(session, org_id, quarter, months, periods)
        except service.AccountingError as exc:
            raise QuarterReceiptIntegrityError(str(exc)) from exc
        if cutover is not None:
            basis = {
                "organization_id": org_id, "quarter": quarter, "historical_cutover": cutover,
                "months": [{"month": month, "status": "closed", "blocker": None} for month in months],
            }
            return {**basis, "status": "closed", "basis_digest": checksum(basis)}
    active_closes = {}
    if closed_months:
        await closing_commands.authenticated_entries(session, org_id)
        closes = await session.scalars(select(FinancialCloseReceipt).where(
            FinancialCloseReceipt.organization_id == org_id, FinancialCloseReceipt.month.in_(closed_months),
            ~select(FinancialReopenItem.id).where(
                FinancialReopenItem.close_receipt_id == FinancialCloseReceipt.id,
            ).exists(),
        ))
        for receipt in closes:
            if receipt.month in active_closes:
                raise service.AccountingError("В месяце несколько действующих квитанций закрытия. Нужна сверка.")
            active_closes[receipt.month] = receipt

    rows = []
    prior_depreciation = defaultdict(dict)
    projected_fx = defaultdict(Decimal) if automatic_evidence else None
    projected_fx_scopes = set()
    for month in months:
        period = periods.get(month)
        if period is not None and period.closed:
            receipt = active_closes.get(month)
            if receipt is not None and receipt.snapshot["closed_generation"] == period.closed_generation:
                rows.append({"month": month, "status": "closed", "blocker": None,
                             "receipt_id": receipt.id, "receipt_digest": receipt.digest})
                if "fx_valuation" in receipt.snapshot["preview"]:
                    rows[-1]["fx_valuation"] = receipt.snapshot["preview"]["fx_valuation"]
            else:
                rows.append({"month": month, "status": "blocked",
                             "blocker": "Месяц закрыт. Сверьте квитанцию переноса финансового результата."})
            continue

        try:
            plan = await financial_closing.preview(session, org_id, month, projected_fx=projected_fx,
                                                   projected_fx_scopes=projected_fx_scopes)
        except service.AccountingError as exc:
            rows.append({"month": month, "status": "blocked", "blocker": str(exc)})
            continue
        fx_review = plan.get("fx_valuation", {})
        earlier_blocker = any(row["status"] == "blocked" for row in rows)
        pending_fx = automatic_evidence and bool(fx_review.get("missing"))
        reviewing_fx = pending_fx or bool(projected_fx)
        issue = await financial_closing.confirmation_issue(
            session, org_id, plan, first_reviewed_month=months[0], accounting_source_links=automatic_evidence,
            plan_monthly_fx=reviewing_fx, sales_source=sales_source, procurement=procurement,
            include_automation_state=automatic_evidence and not earlier_blocker,
        )
        proof = None
        fx_plans = []
        if issue is None and "blocker" in fx_review and not pending_fx:
            issue = {"blocker": fx_review["blocker"]}
        if automatic_evidence and issue is None:
            try:
                fx_plans = await monthly_fx_closing.prepare(session, org_id, plan, projected=projected_fx)
            except monthly_fx_closing.MissingQuotes as exc:
                if earlier_blocker:
                    issue = {"blocker": str(exc)}
                else:
                    issue = await monthly_fx_closing.quote_issue(session, exc)
            except service.AccountingError as exc:
                issue = {"blocker": str(exc)}
        if automatic_evidence and issue is None:
            proof, issue = await closing_automation.review(session, org_id, plan, procurement, prior_depreciation,
                                                           planned_fx=reviewing_fx)
        rows.append({"month": month, "status": "blocked" if issue else "ready",
                     **(issue or {"blocker": None}), "policy_id": plan["policy_id"],
                     "period_generation": plan["period_generation"], "basis_digest": plan["basis_digest"]})
        if proof is not None:
            if fx_plans:
                proof["fx_plan"] = fx_plans
                proof["checks"]["fx"] = "Запланирована переоценка по сохранённым курсам НБРБ."
                for package in fx_plans:
                    fx_revaluation.accumulate_adjustments(projected_fx, package["adjustments"])
                    if package["adjustments"]:
                        projected_fx_scopes.add(package["scope"])
            rows[-1]["automatic_checks"] = proof
            for package in proof.get("depreciation_plan", ()):
                prior_depreciation[package["command"]["asset_id"]][month] = Decimal(package["calculation"]["amount"])
        if "fx_valuation" in plan:
            rows[-1]["fx_valuation"] = plan["fx_valuation"]

    statuses = {row["status"] for row in rows}
    basis = {"organization_id": org_id, "quarter": quarter, "months": rows}
    if automatic_evidence:
        basis["automatic_evidence"] = True
    closed_controls = {}
    if statuses == {"closed"}:
        existing = await _active_quarter_receipt(session, org_id, quarter, rows)
        if existing is not None:
            status = "closed"
            basis["quarter_receipt_id"] = existing.id
        elif await _can_finalize_closed_months(session):
            closed_controls, issue = await _finalization_controls(session, org_id, months)
            status = "blocked" if issue else "ready"
            if issue:
                basis.update(issue)
        else:
            status = "blocked"
            basis["blocker"] = "Месяцы закрыты. Для формирования протокола квартала обновите схему бухгалтерии."
    else:
        status = "blocked" if "blocked" in statuses else "ready"
    if status == "ready":
        for row in rows:
            month = row["month"]
            if row["status"] != "closed":
                continue
            recovered, issue = await _review_closed_month(
                session, org_id, active_closes[month], automatic_evidence=automatic_evidence,
                procurement=procurement, controls=closed_controls.get(month),
            )
            if issue:
                status = "blocked"
                basis.update(issue)
                break
            if recovered:
                row["recovered_late_cost_review_digest"] = recovered["digest"]
                if recovered_cost_reviews is not None:
                    recovered_cost_reviews[month] = recovered
    if status == "ready":
        start = date.fromisoformat(months[0] + "-01")
        last = date.fromisoformat(months[-1] + "-01")
        end = last.replace(day=monthrange(last.year, last.month)[1])
        # Each new attribution appends a receipt under the same organization lock.
        # Earlier periods must be closed for this review to be ready.
        attribution_count = await session.scalar(
            select(func.count()).select_from(ExpenseArticleAttribution)
            .join(Entry, Entry.id == ExpenseArticleAttribution.source_entry_id)
            .where(
                ExpenseArticleAttribution.organization_id == org_id,
                ExpenseArticleAttribution.effective_date.between(start, end),
                Entry.operation.notin_(("period_close", "period_reopen")),
            )
        )
        if attribution_count:
            basis["expense_attribution_count"] = attribution_count
        # An accepted import may reuse an opening entry without a ledger generation change.
        opening_imports = (await session.execute(
            select(OpeningImportReceipt.id, OpeningImportReceipt.digest).where(
                OpeningImportReceipt.organization_id == org_id, OpeningImportReceipt.cutover_date <= end,
            ).order_by(OpeningImportReceipt.id)
        )).all()
        if opening_imports:
            basis["opening_import_receipts"] = [
                {"receipt_id": receipt_id, "digest": digest} for receipt_id, digest in opening_imports
            ]
        for budget_basis in ("accrual", "cash", "bdr", "bdds"):
            approval = await expenses.approved_budget(session, org_id, int(quarter[:4]), "BYN", budget_basis)
            if approval is not None:
                basis[f"{budget_basis}_approval"] = expense_budget_analysis.approval_identity(approval)
    return {**basis, "status": status, "basis_digest": checksum(basis)}


async def request_fx_quotes(session, org_id, quarter, *, procurement=None, sales_source=None):
    current = await readiness(session, org_id, quarter, automatic_evidence=True,
                              procurement=procurement, sales_source=sales_source)
    first_blocked = next((row for row in current["months"] if row["status"] == "blocked"), None)
    if first_blocked and (request := first_blocked.get("fx_quote_request")):
        await monthly_fx_closing.queue_missing_quotes(session, request)
    return {"organization_id": org_id, "quarter": quarter}


async def _review_closed_month(session, org_id, receipt, *, automatic_evidence, procurement, controls=None):
    from modules.accounting.late_cost_receipts import review_for_close

    month = receipt.month
    recovered = None
    try:
        if automatic_evidence:
            await monthly_fx_closing.verify_recorded(session, org_id, month)
        if controls is None:
            controls = await closing_controls.snapshot(session, org_id, month)
        issues = controls["review_items"]
        provisional = next((item for item in issues if item["code"] == "inventory_late_cost_provisional"), None)
        if provisional:
            if ("late_cost_review" in receipt.snapshot
                    or "expected_late_cost_review_digest" in receipt.command
                    or "automatic_late_cost_review_digest" in receipt.command):
                raise service.AccountingError(f"Квитанция сверки себестоимости за {month} не подтверждена.")
            recovered = await review_for_close(session, org_id, month, procurement)
            if len(recovered["entries"]) != provisional["count"]:
                raise service.AccountingError(f"Сверка себестоимости за {month} не покрывает все проведённые расходы.")
            issues = [item for item in issues if item is not provisional]
    except service.ClosingSourceBlocked as exc:
        return None, {"blocker": exc.message, "blocking_month": month,
                      **({"source_document": exc.source_document} if exc.source_document else {})}
    except service.AccountingError as exc:
        return None, {"blocker": str(exc), "blocking_month": month}
    if not automatic_evidence:
        return recovered, None
    first = date.fromisoformat(month + "-01")
    last = first.replace(day=monthrange(first.year, first.month)[1])
    issue = closing_automation.review_issue([{**item, "months": [month]} for item in issues], org_id, first, last)
    return recovered, {**issue, "blocking_month": month} if issue else None


async def _finalization_controls(session, org_id, months):
    by_month = {}
    for month in months:
        try:
            _, by_month[month] = await service.validate_close_sources(session, org_id, month, first_reviewed_month=months[0])
        except service.ClosingSourceBlocked as exc:
            return {}, {"blocker": exc.message,
                        **({"source_document": exc.source_document} if exc.source_document else {}),
                        **({"blocking_month": exc.blocking_month} if exc.blocking_month else {})}
        except service.AccountingError as exc:
            return {}, {"blocker": str(exc)}
    return by_month, None


def receipt_digest(receipt):
    return checksum({"organization_id": receipt.organization_id, "quarter": receipt.quarter,
                     "request_key": receipt.request_key, "actor": receipt.actor,
                     "command": receipt.command, "snapshot": receipt.snapshot})


def result(receipt):
    return {"organization_id": receipt.organization_id, "quarter": receipt.quarter,
            "receipt_id": receipt.id, "request_key": receipt.request_key, "digest": receipt.digest,
            "actor": receipt.actor, "created_at": receipt.created_at,
            "months": receipt.snapshot["months"], "report": receipt.snapshot["report"]}


async def _quarter_receipts(session, org_id, quarter):
    if session.get_bind().dialect.name == "postgresql" and not await session.scalar(text(
        "SELECT to_regclass('accounting.financial_quarter_close_receipt') IS NOT NULL",
    )):
        return []
    return (await session.scalars(select(FinancialQuarterCloseReceipt).where(
        FinancialQuarterCloseReceipt.organization_id == org_id,
        FinancialQuarterCloseReceipt.quarter == quarter,
    ).order_by(FinancialQuarterCloseReceipt.id.desc()))).all()


def _checked_members(receipt):
    if receipt.digest != receipt_digest(receipt):
        raise QuarterReceiptIntegrityError("Нарушена целостность протокола закрытия квартала.")
    recorded = receipt.snapshot["months"]
    members = {item["month"]: (item["receipt_id"], item["receipt_digest"]) for item in recorded}
    if len(recorded) != len(members) or set(members) != set(quarter_months(receipt.quarter)):
        raise QuarterReceiptIntegrityError("Месячные квитанции не соответствуют кварталу.")
    return members


async def _load_monthly_receipts(session, org_id, member_ids):
    if not member_ids:
        return {}
    return {row.id: row for row in await session.scalars(select(FinancialCloseReceipt).where(
        FinancialCloseReceipt.organization_id == org_id,
        FinancialCloseReceipt.id.in_(member_ids),
    ))}


def _verify_monthly_members(monthly_receipts, members):
    for month, (receipt_id, digest) in members.items():
        row = monthly_receipts.get(receipt_id)
        if (row is None or row.month != month or row.digest != digest
                or row.digest != closing_commands.receipt_checksum(row)):
            raise QuarterReceiptIntegrityError("Нарушена целостность месячной квитанции в протоколе квартала.")


def monthly_depreciation_origin(receipt, monthly):
    if (receipt is None or receipt.organization_id != monthly.organization_id
            or receipt.request_key != monthly.command["quarter_request_key"]
            or _checked_members(receipt).get(monthly.month) != (monthly.id, monthly.digest)):
        raise service.AccountingError("Месячная квитанция не соответствует протоколу закрытия квартала.")
    path = f"/accounting/organizations/{monthly.organization_id}/entries"
    return {"id": receipt.id, "quarter": receipt.quarter, "digest": receipt.digest,
            "depreciation_postings": [
                {**posting, "detail_path": f"{path}/{posting['entry_id']}"}
                for posting in receipt.snapshot.get("depreciation_postings", ())
                if posting["month"] == monthly.month
            ]}


async def receipt_is_active(session, receipt):
    expected = _checked_members(receipt)
    # Check the original receipts even if a newer close or a reopening is present.
    reopened = select(FinancialReopenItem.id).where(
        FinancialReopenItem.close_receipt_id == FinancialCloseReceipt.id,
    ).exists()
    rows = (await session.execute(select(FinancialCloseReceipt, Period.closed, Period.closed_generation, reopened).outerjoin(
        Period, and_(Period.organization_id == FinancialCloseReceipt.organization_id,
                     Period.month == FinancialCloseReceipt.month),
    ).where(
        FinancialCloseReceipt.organization_id == receipt.organization_id,
        FinancialCloseReceipt.id.in_([member_id for member_id, _ in expected.values()]),
    ))).all()
    _verify_monthly_members({row.id: row for row, _, _, _ in rows}, expected)
    return all(closed and not was_reopened and row.snapshot["closed_generation"] == generation
               for row, closed, generation, was_reopened in rows)


async def receipt_by_request(session, org_id: int, quarter: str, request_key: str, actor: str) -> dict | None:
    quarter_months(quarter)
    receipt = await session.scalar(select(FinancialQuarterCloseReceipt).where(
        FinancialQuarterCloseReceipt.organization_id == org_id,
        FinancialQuarterCloseReceipt.quarter == quarter,
        FinancialQuarterCloseReceipt.request_key == request_key,
        FinancialQuarterCloseReceipt.actor == actor,
    ))
    if receipt is None:
        return None
    active = await receipt_is_active(session, receipt)
    return {**result(receipt), "active": active}


async def _active_quarter_receipt(session, org_id, quarter, rows):
    current = {row["month"]: (row["receipt_id"], row["receipt_digest"]) for row in rows}
    for receipt in await _quarter_receipts(session, org_id, quarter):
        if _checked_members(receipt) == current:
            return receipt
    return None


async def _can_finalize_closed_months(session):
    if session.get_bind().dialect.name != "postgresql":
        return False
    return bool(await session.scalar(text("""
        SELECT to_regprocedure('accounting.validate_quarter_finalization(integer)') IS NOT NULL
          AND to_regprocedure('accounting.validate_quarter_posting_packet(integer)') IS NOT NULL
          AND EXISTS(SELECT 1 FROM pg_trigger
             WHERE tgrelid=to_regclass('accounting.financial_quarter_close_receipt')
               AND tgname='a_capture_period_basis' AND tgenabled IN ('O','A'))
          AND EXISTS(SELECT 1 FROM pg_trigger
             WHERE tgrelid=to_regclass('accounting.financial_quarter_close_receipt')
               AND tgname='verify_quarter_close_receipt' AND tgdeferrable AND tgenabled IN ('O','A'))
    """)))


async def history(session, org_id: int, quarter: str) -> dict:
    quarter_months(quarter)
    await service.lock_organization(session, org_id)
    receipts = [(receipt, _checked_members(receipt)) for receipt in await _quarter_receipts(session, org_id, quarter)]
    member_ids = {receipt_id for _, members in receipts for receipt_id, _ in members.values()}
    monthly_receipts = await _load_monthly_receipts(session, org_id, member_ids)
    for _, members in receipts:
        _verify_monthly_members(monthly_receipts, members)
    review = await readiness(session, org_id, quarter)
    history_rows = []
    for receipt, _ in receipts:
        history_rows.append({**result(receipt), "active": receipt.id == review.get("quarter_receipt_id")})
    return {"organization_id": org_id, "quarter": quarter, "status": review["status"], "receipts": history_rows}


async def _expense_plan_fact(session, org_id: int, months: tuple[str, ...], review: dict) -> dict:
    year = int(months[0][:4])
    books = {}
    for basis in ("accrual", "cash"):
        approval = await expenses.approved_budget(session, org_id, year, "BYN", basis)
        if expense_budget_analysis.approval_identity(approval) != review.get(f"{basis}_approval"):
            raise service.AccountingError("Версия плана расходов изменилась. Повторите проверку квартала.")
        books[basis] = {
            "approved_budget": approval,
            "months": {
                month: await expenses.actuals(
                    session, org_id, year, int(month[5:]), basis,
                    include_sources=True, include_unmatched_sources=True,
                )
                for month in months
            },
        }
    return books


def _check_bdr_months(bdr, months, report):
    totals = defaultdict(Decimal)
    for movement in report["pnl_movements"]:
        category = movement["category"]
        positive_side = "credit" if category == "income" else "debit"
        amount = Decimal(movement["amount"])
        totals[movement["date"][:7], category] += amount if movement["side"] == positive_side else -amount
    for month in months:
        analysis = bdr["months"][month]
        income = totals[month, "income"]
        expense = totals[month, "expense"]
        if analysis["income"]["actual"] != reports.money(income):
            raise service.AccountingError(f"Доходы БДР за {month} не совпадают с ОПиУ.")
        if analysis["income"]["expense_actual"] != reports.money(expense):
            raise service.AccountingError(f"Расходы БДР за {month} не совпадают с ОПиУ.")
        if analysis["financial_result"]["actual"] != reports.money(income - expense):
            raise service.AccountingError(f"Финансовый результат БДР за {month} не совпадает с ОПиУ.")


async def _saved_fx_revaluations(session, org_id, members):
    monthly_receipts = await _load_monthly_receipts(session, org_id, {receipt_id for receipt_id, _ in members.values()})
    _verify_monthly_members(monthly_receipts, members)
    revaluations = {}
    for month, (receipt_id, _) in members.items():
        row = monthly_receipts[receipt_id]
        valuation = row.snapshot["preview"].get("fx_valuation", {})
        if valuation.get("receipts"):
            revaluations[month] = {
                **valuation,
                "monthly_receipt_id": row.id,
                "monthly_receipt_digest": row.digest,
            }
    return revaluations


async def _saved_trade_settlements(session, org_id, start, end, ledger_report):
    from modules.sales.invoice_issuance import InvoiceIssuanceReceipt, verified_receipt_values
    from modules.sales.models import DealDocument

    settlements = await trade_settlement_report.report(session, org_id, start, end, ledger_report=ledger_report)
    invoice_rows = defaultdict(list)
    for row in settlements["rows"]:
        reference = re.fullmatch(r"sales:document:([1-9][0-9]{0,9})", row["document"] or "")
        if reference and row["classification"] == "receivable":
            invoice_rows[int(reference[1])].append(row)
    if invoice_rows:
        originals = await session.execute(
            select(DealDocument, InvoiceIssuanceReceipt)
            .join(InvoiceIssuanceReceipt, InvoiceIssuanceReceipt.document_id == DealDocument.id)
            .where(InvoiceIssuanceReceipt.organization_id == org_id, DealDocument.kind == "invoice",
                   DealDocument.id.in_(invoice_rows))
        )
        for document, receipt in originals:
            try:
                verified_receipt_values(document, org_id, receipt)
                number = document.snapshot_json["number"]
                document_date = date.fromisoformat(document.snapshot_json["document_date"])
                buyer = document.snapshot_json["buyer"]
                buyer_id = str(buyer["counterparty_id"])
                buyer_name = buyer["name"]
                buyer_unp = buyer.get("unp")
            except (ValueError, TypeError, KeyError, InvalidOperation):
                continue
            if (not isinstance(number, str) or not number.strip() or document_date > end
                    or not isinstance(buyer_name, str) or not buyer_name.strip()):
                continue
            matched = []
            for row in invoice_rows[document.id]:
                dimensions = [movement["dimensions"] for movement in row["movements"]]
                if row["counterparty"] != buyer_name.strip() or any(
                    facts.get("counterparty_id") not in (None, "", buyer_id)
                    or (buyer_unp and facts.get("counterparty_unp") not in (None, "", buyer_unp))
                    for facts in dimensions
                ):
                    continue
                if any(movement["operation"] in {"inventory_sale", "customer_service_sale"}
                       and movement["side"] == "debit" and facts.get("counterparty_id") == buyer_id
                       and (not buyer_unp or facts.get("counterparty_unp") == buyer_unp)
                       for movement, facts in zip(row["movements"], dimensions, strict=True)):
                    matched.append(row)
            if len(matched) == 1:
                matched[0].update(document_number=number, document_date=document_date.isoformat())
    return jsonable_encoder(settlements)


async def saved_report(session, org_id: int, quarter: str, receipt_id: int) -> dict | None:
    quarter_months(quarter)
    receipt = await session.scalar(select(FinancialQuarterCloseReceipt).where(
        FinancialQuarterCloseReceipt.id == receipt_id,
        FinancialQuarterCloseReceipt.organization_id == org_id,
        FinancialQuarterCloseReceipt.quarter == quarter,
    ))
    if receipt is None:
        return None
    members = _checked_members(receipt)
    details = receipt.snapshot.get("report_details")
    if details is None:
        raise service.AccountingError("В этом протоколе сохранены только итоговые суммы.")
    revaluations = await _saved_fx_revaluations(session, org_id, members)
    return {
        "organization_id": org_id, "quarter": quarter, "receipt_id": receipt.id, "digest": receipt.digest,
        "report": {"organization_id": org_id, **receipt.snapshot["report"], **details},
        **({"fx_revaluation": revaluations} if revaluations else {}),
        **{key: receipt.snapshot[key] for key in (
            "organization_name",
            "input_vat", "output_vat", "late_cost_reviews", "expense_plan_fact", "bdr_plan_fact", "bdds_plan_fact",
            "depreciation_postings",
            "depreciation_register", "foreign_trade_register", "trade_settlements")
           if key in receipt.snapshot},
        **({"automatic_checks": {
            row["month"]: receipt.snapshot.get("confirmed_checks", {}).get(row["month"], row["automatic_checks"])
            for row in receipt.snapshot["review"]["months"]
            if "automatic_checks" in row
        }} if receipt.command.get("automatic_evidence") else {}),
    }


async def confirm(session, org_id: int, quarter: str, data: FinancialQuarterCloseInput,
                  actor: str, event_bus=None, *, procurement=None, sales_source=None) -> FinancialQuarterCloseReceipt:
    """The caller owns the root commit. PostgreSQL also requires quarter-aware guards."""
    months = quarter_months(quarter)
    await service.lock_organization(session, org_id)
    command = data.model_dump(mode="json")
    existing = await session.scalar(select(FinancialQuarterCloseReceipt).where(
        FinancialQuarterCloseReceipt.organization_id == org_id,
        FinancialQuarterCloseReceipt.request_key == command["request_key"],
    ))
    if existing is not None:
        original = existing.command
        if original.get("automatic_evidence"):
            original = {key: value for key, value in original.items() if key != "month_evidence"}
        if existing.quarter != quarter or original != command or existing.actor != actor:
            raise service.AccountingError("Ключ закрытия квартала уже использован с другими условиями.")
        if existing.digest != receipt_digest(existing):
            raise service.AccountingError("Нарушена целостность протокола закрытия квартала.")
        await closing_commands.authenticated_entries(session, org_id)
        return existing

    recovered_cost_reviews = {}
    review = await readiness(session, org_id, quarter, automatic_evidence=data.automatic_evidence,
                             procurement=procurement, recovered_cost_reviews=recovered_cost_reviews,
                             sales_source=sales_source)
    if review["basis_digest"] != data.expected_basis_digest:
        raise service.AccountingError("Основание изменилось. Повторите проверку квартала.")
    if review["status"] != "ready":
        raise service.AccountingError("Квартал уже закрыт или есть препятствия. Повторите проверку квартала.")
    ready_months = {item["month"] for item in review["months"] if item["status"] == "ready"}
    evidence = {} if data.automatic_evidence else data.month_evidence
    if data.automatic_evidence:
        command["month_evidence"] = evidence
    elif evidence is None or set(evidence) != ready_months:
        raise service.AccountingError("Укажите результаты проверок для каждого открытого месяца квартала.")
    if not data.late_cost_review_digests.keys() <= ready_months:
        raise service.AccountingError("Подтверждение сверки себестоимости относится к открытому месяцу квартала.")

    members = []
    depreciation_postings = []
    confirmed_checks = {}
    recompute_evidence = False
    async with session.begin_nested():
        for item in review["months"]:
            month = item["month"]
            if item["status"] == "closed":
                members.append({"month": month, "receipt_id": item["receipt_id"],
                                "receipt_digest": item["receipt_digest"], "previously_closed": True})
                continue
            checks = item.get("automatic_checks")
            fx_postings = []
            if checks is not None:
                depreciation_postings.extend(await closing_automation.post_depreciation(
                    session, org_id, checks.get("depreciation_plan", ()), actor, event_bus,
                ))
                fx_postings = await monthly_fx_closing.post(
                    session, org_id, month, checks.get("fx_plan", ()), data.request_key, actor, event_bus,
                    projected=True,
                )
                recompute_evidence |= "depreciation_plan" in checks or bool(fx_postings)
            # Earlier transfers in this transaction can advance the book and period generations.
            plan = await financial_closing.preview(session, org_id, month)
            late_cost_digest = data.late_cost_review_digests.get(month)
            if checks is not None:
                if recompute_evidence:
                    checks, issue = await closing_automation.review(session, org_id, plan, procurement)
                    if issue:
                        raise service.AccountingError(issue["blocker"])
                    confirmed_checks[month] = checks
                late_cost_digest = checks.get("late_cost_review_digest")
                evidence[month] = closing_automation.evidence_from(checks)
            month_data = FinancialCloseInput(request_key=uuid4(), expected_basis_digest=plan["basis_digest"],
                expected_generation=plan["period_generation"], evidence=evidence[month],
                expected_fx_valuation_digest=plan.get("fx_valuation_digest"),
                expected_late_cost_review_digest=late_cost_digest)
            member = await closing_commands.confirm(
                session, org_id, month, month_data, actor, event_bus, quarter_request_key=data.request_key,
                procurement=procurement, fx_postings=fx_postings,
            )
            members.append({"month": month, "receipt_id": member.id,
                            "receipt_digest": member.digest, "previously_closed": False})

        start, last = (date.fromisoformat(month + "-01") for month in (months[0], months[-1]))
        end = last.replace(day=monthrange(last.year, last.month)[1])
        if recovered_cost_reviews:
            report = await reports.report(session, org_id, start, end,
                                          verified_closed_cost_months=recovered_cost_reviews.keys())
        else:
            report = await reports.report(session, org_id, start, end)
        summary_keys = ("from", "to", "status", "pending_documents", "review_items", "balance", "pnl", "cashflow")
        if "exchange_rate_effect" in report["cashflow_ledger"]:
            summary_keys += ("cashflow_ledger",)
        detail_keys = (
            "trial_balance", "movements", "opening_movements", "balance_movements",
            "pnl_movements", "cash_movements", "cash_opening_adjustment_movements",
            "cash_valuation_movements", "cashflow_ledger",
            "statutory_certified",
        )
        if "onec_sales" in report:
            detail_keys += ("onec_sales",)
        organization_name = await session.scalar(select(Organization.name).where(Organization.id == org_id))
        snapshot = {
            "review": review, "months": members,
            "organization_name": organization_name,
            "report": {key: report[key] for key in summary_keys},
            "report_details": {key: report[key] for key in detail_keys if key not in summary_keys},
            "trade_settlements": await _saved_trade_settlements(session, org_id, start, end, report),
            "input_vat": jsonable_encoder(await input_vat_register.register_rows(session, org_id, start, end)),
            "output_vat": await output_vat_register.worksheet(session, org_id, start, end),
            "foreign_trade_register": jsonable_encoder(
                await foreign_trade_register.register_rows(session, org_id, start, end)
            ),
            "depreciation_register": jsonable_encoder(
                await fixed_assets.quarter_depreciation_register(session, org_id, months)
            ),
        }
        if depreciation_postings:
            snapshot["depreciation_postings"] = depreciation_postings
        if confirmed_checks:
            snapshot["confirmed_checks"] = confirmed_checks
        late_cost_reviews = {}
        for item in members:
            monthly = await session.get(FinancialCloseReceipt, item["receipt_id"])
            recovered = recovered_cost_reviews.get(monthly.month)
            cost_review = recovered or monthly.snapshot.get("late_cost_review")
            if cost_review:
                late_cost_reviews[monthly.month] = {
                    "receipt_id": monthly.id, "receipt_digest": monthly.digest,
                    "reviewed_by": actor if recovered else monthly.actor,
                    "costing_evidence": (
                        "Поздние расходы проверены по сохранённым документам при закрытии квартала."
                        if recovered else monthly.command["evidence"]["costing"]
                    ),
                    **({"review_stage": "quarter"} if recovered else {}),
                    **cost_review,
                }
        if late_cost_reviews:
            snapshot["late_cost_reviews"] = late_cost_reviews
        if data.include_expense_plan_fact:
            try:
                snapshot["expense_plan_fact"] = await _expense_plan_fact(session, org_id, months, review)
            except expenses.Conflict as exc:
                raise service.AccountingError(str(exc)) from exc
        if approval := review.get("bdr_approval"):
            bdr = await expense_budget_analysis.quarter_analysis(
                session, org_id, quarter, months, "bdr", approval["budget_revision"], as_of=end,
            )
            if (bdr is None or bdr["approval"] != approval or not bdr["closed"]
                or bdr["income"]["actual"] != report["pnl"]["income"]
                or bdr["financial_result"]["actual"] != report["pnl"]["profit"]):
                raise service.AccountingError("Квартальный БДР не совпадает с утверждённым планом или ОПиУ.")
            _check_bdr_months(bdr, months, report)
            snapshot["bdr_plan_fact"] = bdr
        if approval := review.get("bdds_approval"):
            cash_budget = await expense_budget_analysis.quarter_analysis(
                session, org_id, quarter, months, "bdds", approval["budget_revision"], as_of=end, closing=True,
            )
            if (cash_budget is None or cash_budget["approval"] != approval or not cash_budget["closed"]
                or not budget_cashflow.matches_report(cash_budget["cashflow"], report)):
                raise service.AccountingError("Квартальный БДДС не совпадает с утверждённым планом или движением денег.")
            if month := budget_cashflow.first_mismatched_month(cash_budget["rows"], months, report):
                raise service.AccountingError(f"Движение денег БДДС за {month} не совпадает с проводками.")
            snapshot["bdds_plan_fact"] = cash_budget
        receipt = FinancialQuarterCloseReceipt(organization_id=org_id, quarter=quarter,
            request_key=command["request_key"], command=command, snapshot=snapshot, actor=actor, digest="")
        receipt.digest = receipt_digest(receipt)
        session.add(receipt)
        await session.flush()
        service.audit(session, org_id, actor, "financial_quarter_closed",
                      {"quarter": quarter, "receipt_id": receipt.id, "digest": receipt.digest})
        await session.flush()
    return receipt
