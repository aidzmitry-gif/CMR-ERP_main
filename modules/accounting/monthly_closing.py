"""Automatic monthly closing on the existing authenticated receipt path."""

from sqlalchemy import select

from modules.accounting import (
    closing_automation,
    closing_commands,
    financial_closing,
    monthly_fx_closing,
    service,
)
from modules.accounting.closing_commands import checksum
from modules.accounting.models import FinancialCloseReceipt, FinancialReopenItem, Period
from modules.accounting.schemas import FinancialCloseInput


async def readiness(session, org_id, month, *, procurement=None, sales_source=None):
    await service.lock_organization(session, org_id)
    basis = {"organization_id": org_id, "month": month, "automatic_evidence": True}
    closed = (await session.execute(select(Period.closed_generation).where(
        Period.organization_id == org_id, Period.month == month, Period.closed.is_(True),
    ))).one_or_none()
    if closed is not None:
        await closing_commands.authenticated_entries(session, org_id)
        receipts = (await session.scalars(select(FinancialCloseReceipt).where(
            FinancialCloseReceipt.organization_id == org_id, FinancialCloseReceipt.month == month,
            ~select(FinancialReopenItem.id).where(
                FinancialReopenItem.close_receipt_id == FinancialCloseReceipt.id,
            ).exists(),
        ))).all()
        if len(receipts) == 1 and receipts[0].snapshot["closed_generation"] == closed.closed_generation:
            receipt = receipts[0]
            return {**basis, "status": "closed", "receipt_id": receipt.id, "receipt_digest": receipt.digest}
        return {**basis, "status": "blocked", "blocker": "Месяц закрыт. Сверьте квитанцию переноса финансового результата."}

    try:
        plan = await financial_closing.preview(session, org_id, month)
    except service.AccountingError as exc:
        return {**basis, "status": "blocked", "blocker": str(exc)}
    pending_fx = bool(plan.get("fx_valuation", {}).get("missing"))
    issue = await financial_closing.confirmation_issue(session, org_id, plan, accounting_source_links=True,
                                                       plan_monthly_fx=pending_fx, sales_source=sales_source,
                                                       procurement=procurement,
                                                       include_automation_state=True)
    if issue:
        return {**basis, "status": "blocked", **issue}
    try:
        fx_plans = await monthly_fx_closing.prepare(session, org_id, plan)
    except monthly_fx_closing.MissingQuotes as exc:
        return {**basis, "status": "blocked", **(await monthly_fx_closing.quote_issue(session, exc))}
    except service.AccountingError as exc:
        return {**basis, "status": "blocked", "blocker": str(exc)}
    proof, issue = await closing_automation.review(session, org_id, plan, procurement, {}, month_only=True,
                                                   planned_fx=bool(fx_plans))
    if issue:
        return {**basis, "status": "blocked", **issue}
    if fx_plans:
        proof["fx_plan"] = fx_plans
        proof["checks"]["fx"] = "Запланирована переоценка по сохранённым курсам НБРБ."
    basis.update(status="ready", closing_basis_digest=plan["basis_digest"], policy_id=plan["policy_id"],
                 automatic_checks=proof)
    return {**basis, "basis_digest": checksum(basis)}


async def request_fx_quotes(session, org_id, month, *, procurement=None, sales_source=None):
    current = await readiness(session, org_id, month, procurement=procurement, sales_source=sales_source)
    request = current.get("fx_quote_request")
    if request:
        await monthly_fx_closing.queue_missing_quotes(session, request)
    return {"organization_id": org_id, "month": month}


async def confirm(session, org_id, month, data, actor, event_bus=None, *, procurement=None, sales_source=None):
    await service.lock_organization(session, org_id)
    existing = await session.scalar(select(FinancialCloseReceipt).where(
        FinancialCloseReceipt.organization_id == org_id, FinancialCloseReceipt.request_key == str(data.request_key),
    ))
    if existing is not None:
        if (existing.month != month or existing.actor != actor
                or existing.command.get("automatic_request_digest") != data.expected_basis_digest):
            raise service.AccountingError("Ключ закрытия месяца уже использован с другими условиями.")
        await closing_commands.authenticated_entries(session, org_id)
        return existing

    current = await readiness(session, org_id, month, procurement=procurement, sales_source=sales_source)
    if current["status"] != "ready":
        raise service.AccountingError(current.get("blocker") or "Месяц уже закрыт.")
    if current["basis_digest"] != data.expected_basis_digest:
        raise service.AccountingError("Основание изменилось. Повторите проверку месяца.")

    async with session.begin_nested():
        proof = current["automatic_checks"]
        planned = proof.get("depreciation_plan", ())
        postings = await closing_automation.post_depreciation(session, org_id, planned, actor, event_bus)
        fx_postings = await monthly_fx_closing.post(
            session, org_id, month, proof.get("fx_plan", ()), data.request_key, actor, event_bus,
        )
        plan = await financial_closing.preview(session, org_id, month)
        if planned or fx_postings:
            proof, issue = await closing_automation.review(session, org_id, plan, procurement)
            if issue:
                raise service.AccountingError(issue["blocker"])
        command = FinancialCloseInput(
            request_key=data.request_key, expected_basis_digest=plan["basis_digest"],
            expected_generation=plan["period_generation"], evidence=closing_automation.evidence_from(proof),
            expected_fx_valuation_digest=plan.get("fx_valuation_digest"),
            expected_late_cost_review_digest=proof.get("late_cost_review_digest"),
        )
        return await closing_commands.confirm(
            session, org_id, month, command, actor, event_bus, procurement=procurement,
            automatic_review=current, depreciation_postings=postings,
            fx_postings=fx_postings,
        )
