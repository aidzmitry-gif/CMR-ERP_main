"""Replace a posted period expense and carry its verified payments forward."""

import json
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import select, text

from modules.accounting import (
    late_cost_commands,
    late_cost_receipts,
    period_expense_reversal,
    service,
)
from modules.accounting.closing_commands import actual_posting, checksum
from modules.accounting.models import (
    Entry,
    LateCostReceipt,
    PeriodExpenseCorrection,
    PeriodExpenseReversal,
)
from modules.accounting.period_expense_reversal import ReversalConfirmInput, ReversalInput
from modules.accounting.schemas import Input, LineInput, PostingInput


class CorrectionInput(Input):
    discovered_on: date
    replacement_expense_id: int = Field(gt=0, strict=True)
    reversal: ReversalInput
    replacement: late_cost_receipts.LateCostCommand


class CorrectionConfirmInput(CorrectionInput):
    request_key: UUID
    expected_basis_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


async def schema_ready(session):
    return await period_expense_reversal.schema_ready(session) and await session.scalar(
        text("SELECT to_regprocedure("
             "'accounting.period_expense_claim_plan(integer,integer,jsonb,text,numeric,date,integer)') IS NOT NULL"))


async def by_expense(session, org_id, expense_id):
    return await session.scalar(select(PeriodExpenseCorrection).join(
        LateCostReceipt, LateCostReceipt.entry_id == PeriodExpenseCorrection.original_entry_id).where(
        PeriodExpenseCorrection.organization_id == org_id, LateCostReceipt.expense_id == expense_id))


def _allocation(data, original, chain, replacement):
    if not chain["sources"]:
        return None
    payable = replacement.lines[-1]
    return PostingInput(
        source=f"{service.PERIOD_EXPENSE_ALLOCATION_PREFIX}{original}",
        source_version=1, operation=service.PERIOD_EXPENSE_ALLOCATION, rule_version=service.PERIOD_EXPENSE_CHAIN_RULE,
        document_date=data.discovered_on, operation_date=data.discovered_on, posting_date=data.discovered_on,
        policy_id=data.reversal.policy_id, explanation=data.reversal.reason,
        lines=[LineInput(account=payable.account, amount=chain["transferred_byn"], side="debit", dimensions=payable.dimensions),
               *(LineInput(account=row["account"], amount=row["amount_byn"], side="credit", dimensions=row["dimensions"])
                 for row in chain["sources"])],
    )


async def preview(session, org_id, expense_id, data, procurement):
    await service.lock_organization(session, org_id)
    if data.replacement_expense_id == expense_id:
        raise service.AccountingError("Select a separate replacement primary document")
    if (data.reversal.posting_date != data.discovered_on
            or data.replacement.allocation.posting_date != data.discovered_on
            or data.reversal.policy_id != data.replacement.allocation.policy_id
            or data.discovered_on > datetime.now(ZoneInfo("Europe/Minsk")).date()):
        raise service.AccountingError("Use the actual discovery date and the same accounting policy on both legs")
    reversal_basis, reversal, reversal_digest = await period_expense_reversal.preview(
        session, org_id, expense_id, data.reversal, procurement)
    original = await session.get(Entry, reversal_basis["entry_id"])
    if data.discovered_on.year != original.operation_date.year or data.discovered_on < original.posting_date:
        raise service.AccountingError("Discovery outside the original accounting year requires separate review")
    if await session.scalar(select(PeriodExpenseReversal.entry_id).where(
            PeriodExpenseReversal.original_entry_id == original.id)):
        raise service.AccountingError("The original expense already has a reversal")
    if await session.scalar(select(LateCostReceipt.entry_id).where(
            LateCostReceipt.organization_id == org_id, LateCostReceipt.expense_id == data.replacement_expense_id)):
        raise service.AccountingError("The replacement expense is already posted")
    calculated, replacement = await late_cost_commands.prepare(
        session, org_id, data.replacement_expense_id, data.replacement, procurement)
    document = calculated["history"]["document"]
    if (document.get("expense_scope") != "period" or document["currency"] != "BYN"
            or replacement.operation_date > data.discovered_on or replacement.document_date > data.discovered_on):
        raise service.AccountingError("Replacement must be a BYN period expense supported by the discovery date")
    old_payable = (await actual_posting(session, original)).lines[-1]
    payable = replacement.lines[-1]
    if any(old_payable.dimensions[key] != payable.dimensions[key] for key in ("counterparty", "contract")):
        raise service.AccountingError("Replacement must belong to the same supplier and contract")
    if payable.dimensions["settlement_document"] == data.reversal.document_reference:
        raise service.AccountingError("The correction memo and replacement primary document require distinct references")
    if await session.scalar(text("""
        SELECT EXISTS (
          SELECT 1 FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
          WHERE e.organization_id=:org AND l.account_code ~ '^60([.]|$)'
            AND accounting.period_expense_reference(l.dimensions::jsonb,CAST(:analytics AS jsonb))
        )
    """), {"org": org_id, "analytics": json.dumps(payable.dimensions)}):
        raise service.AccountingError("Replacement reference already has supplier movements or ambiguous legacy entries")
    chain = await session.scalar(text("""
        SELECT accounting.period_expense_claim_plan(:org,:original,CAST(:basis AS jsonb),
                                                    :account,:amount,:discovered,NULL)
    """), {"org": org_id, "original": original.id, "basis": json.dumps(reversal_basis),
           "account": data.reversal.supplier_claim_account, "amount": payable.amount, "discovered": data.discovered_on})
    if "error" in chain:
        raise service.AccountingError(chain["error"])
    allocation = _allocation(data, original.id, chain, replacement)
    if allocation is not None:
        await service.validate_posting(session, org_id, allocation, period_expense_allocation=True)
    basis = {"command": data.model_dump(mode="json"), "original_entry_id": original.id,
             "reversal_digest": reversal_digest, "replacement_basis_digest": calculated["basis_digest"],
             "replacement_digest": service.digest(replacement),
             "allocation_digest": service.digest(allocation) if allocation is not None else None,
             "claim_chain": chain}
    return basis, reversal, replacement, allocation


def preview_output(basis, reversal, replacement, allocation):
    amount = allocation.lines[0].amount if allocation is not None else Decimal(0)
    chain = basis.get("claim_chain")
    if chain is not None:
        claim_remaining = chain["remaining_byn"]
    else:
        claim = next((line.amount for line in reversal.lines if service.SUPPLIER_CLAIM_ORIGIN in line.dimensions), Decimal(0))
        claim_remaining = f"{claim - amount:.2f}"
    return {"basis_digest": checksum(basis), "original_entry_id": basis["original_entry_id"],
            "reversal": reversal.model_dump(mode="json"), "replacement": replacement.model_dump(mode="json"),
            "allocation": allocation.model_dump(mode="json") if allocation is not None else None,
            "transferred_byn": f"{amount:.2f}", "supplier_claim_byn": claim_remaining,
            **({"payment_sources": chain["sources"]} if chain is not None else {}),
            "payable_byn": f"{replacement.lines[-1].amount - amount:.2f}", "posted": False}


async def result(session, saved, procurement):
    await session.execute(text("SELECT accounting.verify_period_expense_correction(:original)"),
                          {"original": saved.original_entry_id})
    reversal_receipt = await session.get(PeriodExpenseReversal, saved.reversal_entry_id)
    reversal = await period_expense_reversal.result(session, reversal_receipt)
    replacement = await late_cost_receipts.verify_receipt(session, saved.organization_id,
                                                          saved.replacement_entry_id, procurement)
    allocation = None
    if saved.allocation_entry_id is not None:
        allocation = await actual_posting(session, await session.get(Entry, saved.allocation_entry_id))
    return {**preview_output(saved.basis, PostingInput.model_validate(reversal["posting"]), replacement, allocation),
            "expense_id": reversal["expense_id"], "principal": reversal["principal"],
            "request_key": saved.request_key, "reversal_entry_id": saved.reversal_entry_id,
            "replacement_entry_id": saved.replacement_entry_id, "allocation_entry_id": saved.allocation_entry_id,
            "replacement_expense_id": saved.basis["command"]["replacement_expense_id"], "posted": True}


async def confirm(session, org_id, expense_id, data, actor, procurement, event_bus):
    await service.lock_organization(session, org_id)
    command = CorrectionInput.model_validate(data.model_dump(include=set(CorrectionInput.model_fields)))
    saved = await session.scalar(select(PeriodExpenseCorrection).where(
        PeriodExpenseCorrection.organization_id == org_id, PeriodExpenseCorrection.request_key == str(data.request_key)))
    if saved is not None:
        receipt = await result(session, saved, procurement)
        if (receipt["expense_id"] != expense_id or receipt["principal"] != actor
                or saved.basis["command"] != command.model_dump(mode="json")
                or saved.basis_digest != data.expected_basis_digest):
            raise service.AccountingError("Expense correction request conflicts with the saved receipt")
        return receipt
    basis, _, _, allocation = await preview(session, org_id, expense_id, command, procurement)
    if checksum(basis) != data.expected_basis_digest:
        raise service.AccountingError("Expense correction basis changed; preview again")
    reversal = await period_expense_reversal.confirm(session, org_id, expense_id, ReversalConfirmInput(
        **command.reversal.model_dump(), request_key=data.request_key,
        expected_basis_digest=basis["reversal_digest"]), actor, procurement, event_bus)
    replacement = await late_cost_commands.confirm(session, org_id, command.replacement_expense_id, command.replacement,
        data.request_key, basis["replacement_basis_digest"], basis["replacement_digest"],
        actor, procurement, event_bus)
    allocation_id = None
    if allocation is not None:
        entry = await service.post(session, org_id, allocation, actor, event_bus, period_expense_allocation=True)
        allocation_id = entry.id
    saved = PeriodExpenseCorrection(original_entry_id=basis["original_entry_id"], reversal_entry_id=reversal["entry_id"],
        replacement_entry_id=replacement.entry_id, allocation_entry_id=allocation_id, organization_id=org_id,
        request_key=str(data.request_key), basis=basis, basis_digest=data.expected_basis_digest)
    session.add(saved)
    await session.flush()
    return await result(session, saved, procurement)
