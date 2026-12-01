"""Explicit bridge from an imported finance bank row to the accounting ledger.

The finance module owns bank polling and keeps the raw transaction.  Accounting
does not auto-post that row: a user supplies the book accounts, policy and
cash-flow activity, reviews the exact source snapshot, then confirms one
immutable ``bank_settlement`` package.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import Field, field_validator, model_validator
from sqlalchemy import and_, func, or_, select, text

from modules.accounting import bank_account_mapping, service, supplier_plan_bank
from modules.accounting.documents import BankDocument, preview_bank
from modules.accounting.models import BankImportReceipt, Entry, SourceBinding
from modules.accounting.schemas import Code, FxRateInput, Input, Money, PostingInput
from modules.finance.models import BankTransaction


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _uuid(value: str) -> str:
    try:
        if str(UUID(value)) != value:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ValueError("Use a canonical request UUID") from exc
    return value


class BankImportInput(Input):
    request_key: str = Field(min_length=36, max_length=36)
    source_transaction_id: int = Field(gt=0, strict=True)
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    policy_id: int = Field(gt=0, strict=True)
    bank_account: Code
    settlement_account: Code
    bank_dimensions: dict[str, str] = Field(default_factory=dict)
    settlement_dimensions: dict[str, str] = Field(default_factory=dict)
    posting_date: date
    cash_activity: Literal["operating", "investing", "financing"]
    explanation: str = Field(min_length=1, max_length=700)
    rate: FxRateInput | None = Field(default=None, exclude_if=lambda value: value is None)
    settlement_amount: Money | None = Field(default=None, gt=0, exclude_if=lambda value: value is None)
    advance_invoice_id: int | None = Field(default=None, gt=0, strict=True, exclude_if=lambda value: value is None)
    excess_advance_invoice_id: int | None = Field(default=None, gt=0, strict=True, exclude_if=lambda value: value is None)
    advance_payout_request_id: int | None = Field(default=None, gt=0, strict=True, exclude_if=lambda value: value is None)

    supplier_payment_plan: supplier_plan_bank.SupplierPlanReference | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    supplier_payment_return: supplier_plan_bank.SupplierPaymentReturnReference | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def validate_advance(self):
        if self.supplier_payment_return is not None and (
            self.supplier_payment_plan is not None or self.rate is not None or self.advance_invoice_id is not None
            or self.settlement_account.split(".")[0] != "60"
            or service.SUPPLIER_CLAIM_ORIGIN in self.settlement_dimensions
        ):
            raise ValueError("A supplier payment return requires its own BYN bank confirmation")
        if self.advance_invoice_id is not None and self.rate is None:
            raise ValueError("Select a documented foreign rate for a customer advance")
        if self.excess_advance_invoice_id is not None and (
            self.rate is None or self.rate.currency not in {"USD", "EUR"} or self.cash_activity != "operating"
            or any(option is not None for option in (self.advance_invoice_id, self.settlement_amount,
                                                     self.supplier_payment_plan, self.supplier_payment_return))
        ):
            raise ValueError("A split advance requires its own incoming USD/EUR operating settlement")
        if self.advance_payout_request_id is not None and (
            self.rate is None or self.rate.currency not in {"USD", "EUR"} or self.cash_activity != "operating"
            or any(option is not None for option in (self.advance_invoice_id, self.excess_advance_invoice_id,
                self.settlement_amount, self.supplier_payment_plan, self.supplier_payment_return))
            or not self.settlement_dimensions.get("settlement_document", "").startswith(service.FOREIGN_CUSTOMER_ADVANCE_PREFIX)
        ):
            raise ValueError("An advance payout requires an approved advance and its own operating USD/EUR payment")
        if self.settlement_amount is not None and (
            self.rate is None or self.rate.currency not in {"USD", "EUR"} or self.advance_invoice_id is not None
            or not service.is_foreign_supplier_expense_position(self.settlement_dimensions)
        ):
            raise ValueError("BYN payments require an explicit USD/EUR amount and a verified supplier expense position")
        return self

    @field_validator("request_key")
    @classmethod
    def canonical_request_key(cls, value):
        return _uuid(value)


class BankImportConfirmInput(BankImportInput):
    basis_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def source_snapshot(row: BankTransaction, *, allow_invalid=False) -> dict:
    try:
        if row.amount is None or isinstance(row.amount, bool):
            raise ValueError
        amount = Decimal(row.amount)
        if not amount.is_finite():
            raise ValueError
    except (InvalidOperation, TypeError, ValueError) as exc:
        if not allow_invalid:
            raise service.AccountingError("Imported bank transaction has an invalid monetary amount") from exc
        amount = None
    snapshot = {
        "transaction_id": row.id,
        "ext_id": row.ext_id,
        "occurred_on": row.occurred_on.isoformat() if row.occurred_on else None,
        "amount": format(amount, ".2f") if amount is not None else None,
        "currency": row.currency,
        "payer_unp": row.payer_unp,
        "payer_name": row.payer_name,
        "purpose": row.purpose,
        "account_code": row.account_code,
        "match_status": row.match_status,
    }
    # Legacy snapshots retain their original shape/digest and saved receipts.
    if row.source_provider is not None:
        snapshot.update(direction=row.direction, source_provider=row.source_provider,
                        source_external_id=row.source_external_id,
                        source_kind=row.source_kind, source_reference=row.source_reference)
    return snapshot


async def _source(session, org_id: int, source_transaction_id: int, *, foreign=False) -> tuple[BankTransaction, dict, str]:
    binding = await session.scalar(select(SourceBinding).where(
        SourceBinding.organization_id == org_id,
        SourceBinding.source_type == "finance_bank_transaction",
        SourceBinding.source_id == source_transaction_id,
    ).with_for_update())
    if binding is None or binding.ownership != "own":
        raise service.AccountingError(
            "Imported bank transaction has no explicit legal-entity binding; map it before posting"
        )
    row = await session.scalar(select(BankTransaction).where(
        BankTransaction.id == source_transaction_id,
    ).with_for_update().execution_options(populate_existing=True))
    if row is None:
        raise service.AccountingError("Imported bank transaction was not found")
    snapshot = source_snapshot(row)
    if row.occurred_on is None or Decimal(row.amount) <= 0:
        raise service.AccountingError("Imported bank transaction has no positive dated amount")
    if foreign and row.currency not in {"USD", "EUR"}:
        raise service.AccountingError("Foreign bank posting requires a USD or EUR full-statement source")
    if not foreign and row.currency != "BYN":
        raise service.AccountingError("Only BYN imported bank transactions are supported by this rule")
    return row, snapshot, _digest(snapshot)


def _command_body(data: BankImportInput) -> dict:
    # Confirmation carries two review digests.  They are evidence of the
    # preview, not part of the business command; excluding them keeps the
    # command and basis digests stable between preview and confirm.
    return data.model_dump(mode="json", exclude={"basis_digest", "digest"})


def _posting(data: BankImportInput, snapshot: dict) -> BankDocument:
    return BankDocument(
        source=f"finance:bank-transaction:{snapshot['transaction_id']}",
        source_version=1,
        statement_reference=snapshot["ext_id"],
        document_date=date.fromisoformat(snapshot["occurred_on"]),
        operation_date=date.fromisoformat(snapshot["occurred_on"]),
        posting_date=data.posting_date,
        policy_id=data.policy_id,
        direction=snapshot.get("direction", "receipt"),
        bank_account=data.bank_account,
        settlement_account=data.settlement_account,
        amount=snapshot["amount"],
        # The statement identity belongs to the imported source.  Preserve
        # optional caller dimensions, but never let a request replace the
        # source-bound reference used by the ledger and its SQL guard.
        bank_dimensions={
            **data.bank_dimensions,
            "bank_transaction_id": str(snapshot["transaction_id"]),
            "bank_statement": snapshot["ext_id"],
        },
        settlement_dimensions=data.settlement_dimensions,
        cash_activity=data.cash_activity,
        explanation=data.explanation,
    )


async def _mapping(session, org_id: int, row: BankTransaction, data: BankImportInput) -> dict:
    if not row.source_provider or not row.account_code or not row.currency or row.occurred_on is None:
        raise service.AccountingError("Imported bank transaction lacks registry mapping identity")
    try:
        mapping = await bank_account_mapping.resolve_fingerprint(
            session, org_id, provider=row.source_provider, external_account=row.account_code,
            currency=row.currency, on=row.occurred_on,
        )
    except HTTPException as exc:
        if exc.status_code in {409, 422}:
            raise service.AccountingError(f"Imported bank mapping is unavailable: {exc.detail}") from exc
        raise
    if data.bank_account != mapping["bank_account"] or data.bank_dimensions != mapping["dimensions"]:
        raise service.AccountingError("Manual bank account and dimensions must exactly match the registry mapping")
    return mapping


async def _supplier_claim_refund(session, org_id, data, source):
    if source.get("direction") != "receipt" or data.rate is not None or source["currency"] != "BYN":
        raise service.AccountingError("Supplier refund requires an incoming BYN bank statement")
    if session.get_bind().dialect.name != "postgresql" or not await session.scalar(text("""
        SELECT to_regprocedure('accounting.supplier_claim_refund_issue(integer,text,jsonb,numeric,date,integer,integer)')
            IS NOT NULL
    """)):
        raise service.AccountingError("Supplier refunds require the supplier claim accounting schema")
    issue = await session.scalar(text("""
        SELECT accounting.supplier_claim_refund_issue(:org,:code,CAST(:analytics AS jsonb),:amount,:on,:bank,NULL)
    """), {"org": org_id, "code": data.settlement_account, "analytics": _canonical(data.settlement_dimensions),
            "amount": Decimal(source["amount"]), "on": data.posting_date, "bank": source["transaction_id"]})
    if issue:
        raise service.AccountingError(issue)


async def prepare(session, org_id: int, data: BankImportInput) -> dict:
    await service.lock_organization(session, org_id)
    row, source, actual_digest = await _source(session, org_id, data.source_transaction_id,
        foreign=data.rate is not None and data.settlement_amount is None)
    if actual_digest != data.source_digest:
        raise service.AccountingError("Imported bank source changed; refresh the source snapshot")
    existing = await session.scalar(select(BankImportReceipt).where(
        BankImportReceipt.organization_id == org_id,
        BankImportReceipt.source_transaction_id == data.source_transaction_id,
    ).with_for_update())
    command_digest = _digest(_command_body(data))
    if existing is not None:
        if existing.request_key != data.request_key or existing.command_digest != command_digest:
            raise service.AccountingError("Imported bank source is already bound to another accounting command")
        entry = await session.get(Entry, existing.entry_id)
        if entry is None or entry.digest != existing.digest:
            raise service.AccountingError("Imported bank receipt has no matching ledger entry")
        return {**existing.snapshot, "receipt_id": existing.entry_id, "posted": True,
                "confirmation_available": False}
    if data.supplier_payment_return is None and source.get("direction") == "receipt":
        await supplier_plan_bank.require_return_reference(session, org_id, data.source_transaction_id)
    payout = None
    foreign = None
    supplier_refund = service.SUPPLIER_CLAIM_ORIGIN in data.settlement_dimensions
    if supplier_refund:
        await _supplier_claim_refund(session, org_id, data, source)
    if data.rate is not None:
        from modules.accounting import fx_bank_posting

        if data.settlement_dimensions.get("settlement_document", "").startswith(service.RETURN_CREDIT_PREFIX):
            from modules.accounting import return_credit_bank

            payout = await return_credit_bank.prepare_foreign(session, org_id, data, source)
        if data.settlement_amount is not None and (row.payment_id is not None or row.allocation_id is not None):
            raise service.AccountingError("BYN supplier payment requires an unallocated statement")
        if data.settlement_amount is not None and (
            session.get_bind().dialect.name != "postgresql" or not await session.scalar(text("""
                SELECT to_regprocedure(
                    'accounting.require_new_byn_supplier_payment(accounting.entry,accounting.bank_import_receipt,finance.bank_transaction)'
                ) IS NOT NULL
            """))
        ):
            raise service.AccountingError("BYN supplier payment requires the verified currency settlement schema")
        byn_mapping = await _mapping(session, org_id, row, data) if data.settlement_amount is not None else None
        posted, accounts, policy, foreign = await fx_bank_posting.build(
            session, org_id, data, return_credit_payout=payout is not None,
            byn_source=source if byn_mapping is not None else None, byn_mapping=byn_mapping,
        )
        mapping = foreign["bank_mapping"]
        if payout is not None:
            carrying = Decimal(foreign["allocated_book_amount"])
            documentary = posted.lines[0].amount
            payout.update(carrying_byn=format(carrying, ".2f"), documentary_byn=format(documentary, ".2f"),
                          exchange_result_byn=format(carrying - documentary, ".2f"))
    else:
        mapping = await _mapping(session, org_id, row, data)
        posting = _posting(data, source)
        if posting.settlement_dimensions.get("settlement_document", "").startswith(service.RETURN_CREDIT_PREFIX):
            from modules.accounting import return_credit_bank, return_payout_approval

            payout = await return_credit_bank.prepare(session, org_id, posting, source)
            payout["approval"] = await return_payout_approval.prepare_bank_payment(session, org_id, payout)
        posted, accounts, policy = await preview_bank(session, org_id, posting,
            return_credit_payout=payout is not None, supplier_claim_refund=supplier_refund)
    supplier_plan = await supplier_plan_bank.prepare(session, org_id, data, source, row, mapping, posted)
    supplier_return = (await supplier_plan_bank.preview_return(session, org_id, data, source, row)
                       if data.supplier_payment_return is not None else None)
    can_confirm = policy.normative_verified and (
        supplier_return is None or await supplier_plan_bank.return_schema_ready(session)
    )
    if data.excess_advance_invoice_id is not None:
        can_confirm = can_confirm and await fx_bank_posting.excess_advance_schema_ready(session)
    if data.advance_payout_request_id is not None:
        from modules.accounting.return_payout_approval import advance_payment_schema_ready

        can_confirm = can_confirm and await advance_payment_schema_ready(session)
    if payout is not None and foreign is not None:
        can_confirm = can_confirm and session.get_bind().dialect.name == "postgresql" and await session.scalar(text("""
            SELECT to_regprocedure('accounting.verify_foreign_return_payout(accounting.bank_import_receipt)') IS NOT NULL
                AND (SELECT count(*) FROM pg_trigger WHERE tgrelid='accounting.bank_import_receipt'::regclass
                    AND tgenabled IN ('O','A') AND tgname IN ('require_return_payout_approval',
                        'verify_return_payout_commit', 'guard_bank_import_receipt')) = 3
                AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid='accounting.entry'::regclass
                    AND tgenabled IN ('O','A') AND tgname='require_foreign_bank_posting_receipt')
        """))
    plan = {
        "organization_id": org_id,
        "source": posted.source,
        "source_transaction_id": data.source_transaction_id,
        "source_snapshot": source,
        "source_digest": actual_digest,
        "mapping": mapping,
        **({"return_payout": payout} if payout is not None else {}),
        **({"supplier_payment_plan": supplier_plan} if supplier_plan is not None else {}),
        **({"supplier_payment_return": supplier_return} if supplier_return is not None else {}),
        **({"foreign_settlement": foreign} if foreign is not None else {}),
        "command_digest": command_digest,
        "posting": posted.model_dump(mode="json"),
        "digest": service.digest(posted),
        "normative_verified": policy.normative_verified,
        "confirmation_available": bool(can_confirm),
        "lines": [{**line.model_dump(mode="json"), "title": accounts[line.account].title}
                  for line in posted.lines],
        "posted": False,
        "statutory_certified": False,
    }
    return {**plan, "basis_digest": _basis_digest(plan, _command_body(data))}


def _basis_digest(plan, command):
    basis = {"source": plan["source_snapshot"], "source_digest": plan["source_digest"],
             "mapping": plan["mapping"], "command": command, "posting": plan["posting"]}
    for name in ("return_payout", "foreign_settlement", "supplier_payment_plan", "supplier_payment_return"):
        if name in plan:
            basis[name] = plan[name]
    return _digest(basis)


async def confirm(session, org_id: int, data: BankImportConfirmInput, actor, event_bus=None):
    if data.supplier_payment_return is not None and not await supplier_plan_bank.return_schema_ready(session):
        raise service.AccountingError("Supplier payment returns cannot post until their accounting guard is available")
    await service.lock_organization(session, org_id)
    existing = await session.scalar(select(BankImportReceipt).where(
        BankImportReceipt.organization_id == org_id,
        BankImportReceipt.source_transaction_id == data.source_transaction_id,
    ).with_for_update())
    if existing is not None:
        command_digest = _digest(_command_body(data))
        if existing.request_key != data.request_key or existing.command_digest != command_digest:
            raise service.AccountingError("Imported bank source is already bound to another accounting command")
        if data.basis_digest != existing.basis_digest or data.digest != existing.digest:
            raise service.AccountingError("Imported bank confirmation digest differs from the saved package")
        entry = await session.get(Entry, existing.entry_id)
        if entry is None or entry.digest != existing.digest:
            raise service.AccountingError("Imported bank receipt has no matching ledger entry")
        return existing
    # A lost-response retry must be idempotent even if the finance matcher has
    # since updated mutable queue metadata (for example match_status).  Only a
    # new package needs the current source snapshot below.
    plan = await prepare(session, org_id, data)
    if "supplier_payment_return" in plan and not plan["confirmation_available"]:
        raise service.AccountingError("Supplier payment returns require the verified accounting policy")
    if data.excess_advance_invoice_id is not None and not plan["confirmation_available"]:
        raise service.AccountingError("Для проведения валютной переплаты требуется защита банковских проводок.")
    if data.advance_payout_request_id is not None and not plan["confirmation_available"]:
        raise service.AccountingError("Для возврата валютного аванса требуется защита банковских проводок.")
    if "return_payout" in plan and "foreign_settlement" in plan and not plan["confirmation_available"]:
        raise service.AccountingError("Для проведения валютной выплаты по выписке требуется защита банковских проводок.")
    existing = await session.scalar(select(BankImportReceipt).where(
        BankImportReceipt.organization_id == org_id,
        BankImportReceipt.source_transaction_id == data.source_transaction_id,
    ).with_for_update())
    if existing is not None:
        if existing.request_key != data.request_key or existing.command_digest != plan["command_digest"]:
            raise service.AccountingError("Imported bank source is already bound to another accounting command")
        if data.basis_digest != existing.basis_digest or data.digest != existing.digest:
            raise service.AccountingError("Imported bank confirmation digest differs from the saved package")
        entry = await session.get(Entry, existing.entry_id)
        if entry is None or entry.digest != existing.digest:
            raise service.AccountingError("Imported bank receipt has no matching ledger entry")
        return existing
    if plan["basis_digest"] != data.basis_digest or plan["digest"] != data.digest:
        raise service.AccountingError("Imported bank calculation changed; preview it again")
    # The preview exposes the canonical ledger posting, not the source
    # document.  Revalidate that immutable package directly so the digest
    # confirmed by the user is exactly the one that will be persisted.
    posting = PostingInput.model_validate(plan["posting"])
    entry = await service.post(session, org_id, posting, actor, event_bus,
                               return_credit_payout="return_payout" in plan,
                               fx_bank_settlement="foreign_settlement" in plan,
                               supplier_claim_refund=service.SUPPLIER_CLAIM_ORIGIN in data.settlement_dimensions)
    snapshot = {**plan, "posting": posting.model_dump(mode="json"), "posted": True,
                "receipt_id": entry.id}
    row = BankImportReceipt(
        entry_id=entry.id,
        organization_id=org_id,
        source_transaction_id=data.source_transaction_id,
        source_ext_id=plan["source_snapshot"]["ext_id"],
        source_digest=plan["source_digest"],
        source=plan["source"],
        request_key=data.request_key,
        bank_account=data.bank_account,
        settlement_account=data.settlement_account,
        amount=Decimal(plan["source_snapshot"]["amount"]),
        document_date=posting.document_date,
        operation_date=posting.operation_date,
        posting_date=posting.posting_date,
        command=_command_body(data),
        command_digest=plan["command_digest"],
        basis_digest=plan["basis_digest"],
        snapshot=snapshot,
        posting=posting.model_dump(mode="json"),
        digest=plan["digest"],
        actor=actor,
    )
    session.add(row)
    await session.flush()
    if "return_payout" in plan:
        from modules.accounting.return_payout_approval import finish_bank_payment

        await finish_bank_payment(session, org_id, plan["return_payout"], entry.id)
    elif "advance_payout" in (plan.get("foreign_settlement") or {}):
        from modules.accounting.return_payout_approval import finish_bank_payment

        await finish_bank_payment(session, org_id, plan["foreign_settlement"]["advance_payout"], entry.id)
    return row


async def list_imports(session, org_id: int):
    return (await session.scalars(select(BankImportReceipt).where(
        BankImportReceipt.organization_id == org_id,
    ).order_by(BankImportReceipt.entry_id.desc()))).all()


async def entry_statement(session, entry: Entry) -> dict | None:
    if entry.operation != "bank_settlement":
        return None
    receipt = BankImportReceipt
    bank = receipt.snapshot["source_snapshot"]
    row = (await session.execute(select(
        receipt.source_transaction_id, receipt.source_ext_id, receipt.operation_date, receipt.amount,
        bank["direction"].as_string(), bank["currency"].as_string(), bank["source_external_id"].as_string(),
        receipt.snapshot["mapping"],
    ).where(
        receipt.entry_id == entry.id, receipt.organization_id == entry.organization_id,
        receipt.source == entry.source, receipt.digest == entry.digest,
    ))).one_or_none()
    if row is None:
        return None
    source_id, reference, occurred_on, amount, direction, currency, external_reference, mapping = row
    result = {
        "bank_source_id": source_id, "reference": reference, "external_reference": external_reference,
        "occurred_on": occurred_on.isoformat(), "direction": direction, "amount": format(amount, ".2f"),
        "currency": currency,
    }
    if isinstance(mapping, dict):
        mapping_id, version = mapping.get("mapping_id"), mapping.get("version")
        if type(mapping_id) is int and mapping_id > 0 and type(version) is int and version > 0:
            result.update(bank_mapping_id=mapping_id, bank_mapping_version=version)
    return result


def _pending_through(through: date):
    return and_(
        SourceBinding.ownership == "own",
        BankImportReceipt.entry_id.is_(None),
        or_(BankTransaction.occurred_on <= through, BankTransaction.occurred_on.is_(None)),
    )


async def list_candidates(session, org_id: int, *, include_unbound=False, pending_through: date | None = None):
    """Return source-bound queue facts needed by the accountant workspace.

    Finance owns the raw bank rows and has no legal-entity default.  The
    candidate response therefore exposes the source snapshot and its digest,
    while making the explicit binding decision visible to the UI.  No row is
    posted by this read operation.
    """
    from modules.accounting.byn_invoice_bank_receipt import SYSTEM_ACTOR as BYN_ACTOR
    from modules.accounting.byn_invoice_bank_receipt import _source_key as byn_source_key
    from modules.accounting.fx_receipt_auto_post import ACTOR
    from modules.accounting.models import Audit
    from modules.sales.invoice_settlements import InvoiceSettlement

    scope = SourceBinding.organization_id == org_id
    if pending_through is not None:
        scope = and_(scope, _pending_through(pending_through))
    elif include_unbound:
        scope = or_(scope, SourceBinding.id.is_(None))
    rows = await session.execute(
        select(BankTransaction, SourceBinding.ownership, BankImportReceipt.entry_id, BankImportReceipt.actor)
        .select_from(BankTransaction)
        .outerjoin(SourceBinding, (SourceBinding.source_type == "finance_bank_transaction")
                   & (SourceBinding.source_id == BankTransaction.id))
        .outerjoin(BankImportReceipt, (BankImportReceipt.source_transaction_id == BankTransaction.id)
                   & (BankImportReceipt.organization_id == org_id))
        .where(scope)
        .order_by(BankTransaction.id.desc())
        .execution_options(populate_existing=True)
    )
    rows = rows.all()
    posted_byn = {entry_id: (row.id, row.amount) for row, ownership, entry_id, _ in rows
                  if ownership == "own" and entry_id is not None and row.currency == "BYN" and row.direction == "receipt"}
    byn_allocated = {}
    if posted_byn:
        settlements = (await session.execute(select(
            InvoiceSettlement.bank_entry_id, InvoiceSettlement.actor, InvoiceSettlement.source_key,
            InvoiceSettlement.amount, InvoiceSettlement.direction,
            func.count().over(partition_by=InvoiceSettlement.bank_entry_id),
        ).where(
            InvoiceSettlement.organization_id == org_id,
            InvoiceSettlement.bank_entry_id.in_(posted_byn),
        ))).all()
        for entry, actor, source_key, amount, direction, count in settlements:
            source_id, source_amount = posted_byn[entry]
            if count == 1 and direction == "receipt" and amount == source_amount:
                automatic = actor == BYN_ACTOR and source_key == byn_source_key(source_id)
                byn_allocated[entry] = "automatic" if automatic else "allocated"
    pending_fx = [row.id for row, ownership, entry_id, _ in rows
                  if ownership == "own" and entry_id is None and row.direction == "receipt"
                  and row.currency in {"USD", "EUR"}]
    reviews = {}
    if pending_fx:
        audits = (await session.scalars(select(Audit).where(
            Audit.organization_id == org_id, Audit.action == "fx_receipt_auto_result",
            Audit.detail["status"].as_string() == "review",
            Audit.detail["source_transaction_id"].as_integer().in_(pending_fx),
        ).order_by(Audit.id.desc()))).all()
        for audit in audits:
            reviews.setdefault(audit.detail["source_transaction_id"], audit.detail)
    result = []
    for row, ownership, entry_id, receipt_actor in rows:
        snapshot = source_snapshot(row, allow_invalid=True)
        digest = _digest(snapshot) if snapshot["amount"] is not None else None
        review = reviews.get(row.id) if entry_id is None else None
        result.append({
            "source_snapshot": snapshot,
            "source_digest": digest,
            "source_error": "invalid_monetary_amount" if snapshot["amount"] is None else None,
            "binding_status": "unbound" if ownership is None else "own" if ownership == "own" else "other",
            "imported": entry_id is not None,
            "entry_id": entry_id,
            **({"byn_allocation": byn_allocated[entry_id]} if entry_id in byn_allocated else {}),
            **({"posted_automatically": True} if receipt_actor == ACTOR else {}),
            **({"review_reason": review["reason"]} if review and review["source_digest"] == digest else {}),
        })
    return result


async def pending_count(session, org_id: int, through: date) -> int:
    """Owned bank sources affecting the report cutoff, including undated rows."""
    return await session.scalar(select(func.count(BankTransaction.id)).join(
        SourceBinding, (SourceBinding.source_id == BankTransaction.id)
        & (SourceBinding.source_type == "finance_bank_transaction")
        & (SourceBinding.organization_id == org_id),
    ).outerjoin(BankImportReceipt,
        (BankImportReceipt.source_transaction_id == BankTransaction.id)
        & (BankImportReceipt.organization_id == org_id),
    ).where(_pending_through(through))) or 0
