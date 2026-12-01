"""Automatic monthly closing readiness on the authenticated receipt path."""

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
