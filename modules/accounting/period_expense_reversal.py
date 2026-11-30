"""Review and reverse a BYN period expense against its posting and settlements."""

from datetime import date
from decimal import Decimal
from itertools import batched
from typing import Literal
from uuid import UUID, uuid5

from pydantic import Field, model_validator
from sqlalchemy import select, text

from modules.accounting import input_vat_register, late_cost_receipts, service
from modules.accounting.closing_commands import actual_posting, checksum
from modules.accounting.models import Entry, Line, PeriodExpenseReversal
from modules.accounting.schemas import Code, Input, PostingInput


class VatEvidence(Input):
    eschf_status: Literal["provided", "not_required"]
    eschf_identifier: str | None = Field(default=None, min_length=1, max_length=200)
    right_basis: str = Field(min_length=10, max_length=2000)
    evidence: str = Field(min_length=10, max_length=2000)

    @model_validator(mode="after")
    def validate_identifier(self):
        if (self.eschf_status == "provided") != (self.eschf_identifier is not None):
            raise ValueError("Provide the correction ЭСЧФ identifier when the document is supplied")
        return self


class ReversalInput(Input):
    posting_date: date
    policy_id: int = Field(gt=0, strict=True)
    document_reference: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=10, max_length=1000)
    vat: VatEvidence | None = None
    supplier_claim_account: Code | None = Field(default=None, exclude_if=lambda value: value is None)


class ReversalConfirmInput(ReversalInput):
    request_key: UUID
    expected_basis_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


async def schema_ready(session):
    if session.get_bind().dialect.name != "postgresql":
        return False
    return await session.scalar(text("SELECT to_regclass('accounting.period_expense_reversal') IS NOT NULL"))


async def expense_origin_lines(session, org_id, entry_ids):
    """Read the debit lines mirrored by the verified reversal credits."""
    if not entry_ids or not await schema_ready(session):
        return {}
    originals = {}
    for batch in batched(entry_ids, 400):
        receipts = (await session.execute(
            select(PeriodExpenseReversal.entry_id, PeriodExpenseReversal.original_entry_id,
                   text("accounting.verify_period_expense_reversal(accounting.period_expense_reversal.entry_id)"))
            .where(PeriodExpenseReversal.organization_id == org_id, PeriodExpenseReversal.entry_id.in_(batch))
        )).all()
        if not receipts:
            continue
        related = {entry_id for reversal, original, _ in receipts for entry_id in (reversal, original)}
        lines = {}
        for line in (await session.scalars(
            select(Line).where(Line.entry_id.in_(related)).order_by(Line.id)
        )).all():
            lines.setdefault((line.entry_id, line.side), []).append(line)
        for reversal, original, _ in receipts:
            # The database verifies the order of every mirrored line, including VAT.
            for debit, credit in zip(lines[(original, "debit")], lines[(reversal, "credit")], strict=True):
                if debit.category == "expense":
                    originals[credit.id] = debit
    return originals


async def preview(session, org_id, expense_id, data, procurement):
    await service.lock_organization(session, org_id)
    basis = await session.scalar(text("SELECT accounting.period_expense_reversal_basis(:org,:expense,NULL)"),
                                 {"org": org_id, "expense": expense_id})
    if error := basis.get("error"):
        raise service.AccountingError(error)
    if data.document_reference == basis["invoice_reference"]:
        raise service.AccountingError("Use a separate reference for the reversal document")
    if bool(data.vat) != bool(basis["vat"]):
        raise service.AccountingError("Supply correction evidence for exactly the original input VAT lines")
    from modules.accounting import supplier_plan_bank

    returns = await supplier_plan_bank.payment_returns(session, org_id)
    if any(row["expense_entry_id"] == basis["entry_id"] and row["posting_date"] > data.posting_date.isoformat()
           for row in returns.values()):
        raise service.AccountingError("Reversal cannot precede the verified supplier payment return")
    paid = basis.get("paid_byn")
    if paid:
        if data.supplier_claim_account is None or data.supplier_claim_account.split(".")[:2] != ["76", "3"]:
            raise service.AccountingError("Select an effective supplier claim account 76.3")
        if data.posting_date < date.fromisoformat(basis["last_payment_on"]):
            raise service.AccountingError("Reversal cannot precede the verified supplier payments")
    elif data.supplier_claim_account is not None:
        raise service.AccountingError("Unpaid expense reversal has no supplier claim")
    original = await late_cost_receipts.verify_receipt(session, org_id, basis["entry_id"], procurement)
    body = original.model_dump(mode="json")
    body.update(source=f"{service.PERIOD_EXPENSE_REVERSAL_PREFIX}{basis['entry_id']}", source_version=1,
        operation=service.PERIOD_EXPENSE_REVERSAL,
        rule_version=service.PAID_PERIOD_EXPENSE_REVERSAL_RULE if paid else service.PERIOD_EXPENSE_REVERSAL_RULE,
        correction_of=basis["entry_id"], policy_id=data.policy_id, explanation=data.reason,
        document_date=data.posting_date, operation_date=data.posting_date, posting_date=data.posting_date)
    lines = [{**line, "side": "credit"} for line in body["lines"] if line["side"] == "debit"]
    payable = next(line for line in body["lines"] if line["side"] == "credit")
    unpaid = basis.get("open_byn", basis["payable_byn"])
    if Decimal(unpaid) > 0:
        lines.append({**payable, "side": "debit", "amount": unpaid})
    if paid:
        claim_dimensions = {key: payable["dimensions"][key] for key in ("counterparty", "contract")}
        claim_dimensions.update(settlement_document=f"{service.SUPPLIER_CLAIM_PREFIX}{basis['entry_id']}",
                                supplier_claim_origin_id=str(basis["entry_id"]))
        lines.append({"account": data.supplier_claim_account, "side": "debit", "amount": paid,
                      "dimensions": claim_dimensions})
    body["lines"] = lines
    posting = PostingInput.model_validate(body)
    accounts, _ = await service.validate_posting(session, org_id, posting, period_expense_reversal=True)
    if paid:
        claim = accounts[data.supplier_claim_account]
        if claim.category != "asset" or claim.cash or claim.currency_tracking or claim.quantity_tracking:
            raise service.AccountingError("Supplier claim must use a BYN asset account without cash or stock")
    digest = checksum({"command": data.model_dump(mode="json"), "basis": basis, "posting": service.digest(posting)})
    return basis, posting, digest


async def result(session, saved):
    await session.execute(text("SELECT accounting.verify_period_expense_reversal(:entry)"), {"entry": saved.entry_id})
    entry = await session.get(Entry, saved.entry_id)
    posting = await actual_posting(session, entry)
    digest = service.digest(posting)
    if (digest != entry.digest or
            checksum({"command": saved.command, "basis": saved.basis, "posting": digest}) != saved.basis_digest):
        raise service.AccountingError("Expense reversal receipt and ledger digest disagree")
    return {"expense_id": saved.basis["expense_id"], "original_entry_id": saved.original_entry_id,
            "entry_id": saved.entry_id, "principal": entry.actor, "request_key": saved.request_key,
            "basis_digest": saved.basis_digest, "basis": saved.basis, "command": saved.command,
            "posting": posting.model_dump(mode="json"), "vat_links": saved.vat_links, "posted": True}


async def _register_input_vat(session, org_id, basis, entry, data, actor):
    if not basis["vat"]:
        return []
    originals = (await session.scalars(select(Line.id).where(
        Line.entry_id == basis["entry_id"], Line.side == "debit")
                                      .order_by(Line.id))).all()
    reversal_lines = (await session.scalars(select(Line.id).where(
        Line.entry_id == entry.id, Line.side == "credit")
                                            .order_by(Line.id))).all()
    mirrored = dict(zip(originals, reversal_lines, strict=True))
    links = []
    for origin in basis["vat"]:
        original_line_id = origin["original_line_id"]
        command = input_vat_register.InputVatRegisterInput(
            request_key=uuid5(data.request_key, f"vat:{original_line_id}"), entry_id=entry.id,
            line_id=mirrored[original_line_id], expected_entry_digest=entry.digest,
            tax_period=data.posting_date.strftime("%Y-%m"), invoice_reference=data.document_reference,
            deduction_status="not_eligible", **data.vat.model_dump(),
        )
        plan = await input_vat_register.prepare_register(session, org_id, command)
        persisted = await input_vat_register.confirm_register(session, org_id,
            input_vat_register.InputVatRegisterConfirmInput(**command.model_dump(), digest=plan["digest"]), actor)
        links.append({"original_register_id": origin["original_register_id"], "reversal_register_id": persisted.id})
    return links


async def confirm(session, org_id, expense_id, data, actor, procurement, event_bus):
    await service.lock_organization(session, org_id)
    request_key = str(data.request_key)
    command = ReversalInput.model_validate(data.model_dump(include=set(ReversalInput.model_fields)))
    command_snapshot = command.model_dump(mode="json")
    saved = await session.scalar(select(PeriodExpenseReversal).where(
        PeriodExpenseReversal.organization_id == org_id, PeriodExpenseReversal.request_key == request_key))
    if saved is not None:
        response = await result(session, saved)
        if (response["expense_id"] != expense_id or response["principal"] != actor
                or saved.command != command_snapshot or saved.basis_digest != data.expected_basis_digest):
            raise service.AccountingError("Expense reversal request conflicts with the saved receipt")
        return response
    basis, posting, digest = await preview(session, org_id, expense_id, command, procurement)
    if digest != data.expected_basis_digest:
        raise service.AccountingError("Expense reversal basis changed; preview again")
    entry = await service.post(session, org_id, posting, actor, event_bus, period_expense_reversal=True)
    links = await _register_input_vat(session, org_id, basis, entry, data, actor)
    saved = PeriodExpenseReversal(entry_id=entry.id, original_entry_id=basis["entry_id"],
        organization_id=org_id, request_key=request_key, command=command_snapshot, basis=basis,
        basis_digest=digest, vat_links=links)
    session.add(saved)
    await session.flush()
    return await result(session, saved)
