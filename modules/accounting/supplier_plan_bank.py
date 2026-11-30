"""Validate the bank statement for one approved supplier installment."""

import re
from datetime import date
from decimal import Decimal
from uuid import UUID

from pydantic import Field
from sqlalchemy import select, text

from modules.accounting import service, supplier_expense_calendar
from modules.accounting.models import BankImportReceipt, Entry, SourceBinding
from modules.accounting.schemas import Input, PostingInput
from modules.finance.models import BankTransaction


class SupplierPlanReference(Input):
    plan_id: UUID
    approval_revision: int = Field(strict=True, gt=0)


async def schema_ready(session):
    return session.get_bind().dialect.name == "postgresql" and await session.scalar(text("""
        SELECT to_regclass('accounting.uq_supplier_plan_fulfillment') IS NOT NULL
            AND to_regclass('accounting.supplier_plan_fulfillment') IS NOT NULL
            AND (SELECT count(*)=2 FROM pg_trigger WHERE tgenabled IN ('O','A') AND
                ((tgrelid=to_regclass('accounting.bank_import_receipt') AND tgname='supplier_plan_bank_guard') OR
                 (tgrelid=to_regclass('accounting.line') AND tgname='require_supplier_plan_bank_receipt')))
    """))


async def fulfillment(session, org_id, plan_id=None, as_of=None, *, known_before=None, posting_from=None):
    if not await schema_ready(session):
        return {}
    rows = (await session.execute(text("""
        SELECT f.*, r.amount AS cash_amount, r.snapshot #>> '{source_snapshot,currency}' AS cash_currency
        FROM accounting.supplier_plan_fulfillment f JOIN accounting.bank_import_receipt r ON r.entry_id=f.entry_id
        WHERE f.organization_id=:org AND r.organization_id=:org AND (CAST(:plan AS uuid) IS NULL OR f.plan_id=:plan)
          AND (CAST(:on AS date) IS NULL OR f.posting_date<=:on)
          AND (CAST(:first AS date) IS NULL OR f.posting_date>=:first)
          AND (CAST(:known AS timestamptz) IS NULL OR r.created_at<:known)
    """), {"org": org_id, "plan": plan_id, "on": as_of, "known": known_before, "first": posting_from})).mappings().all()
    return {row["plan_id"]: {
        "approval_revision": row["approval_revision"], "entry_id": row["entry_id"],
        "expense_entry_id": row["expense_entry_id"],
        "statement_id": row["source_transaction_id"], "actual_byn": f'{row["actual_byn"]:.2f}',
        "cash_currency": row["cash_currency"], "cash_amount": f'{row["cash_amount"]:.2f}',
        "statement_on": row["operation_date"].isoformat(), "posting_date": row["posting_date"].isoformat(),
    } for row in rows}


async def booked_through(session, org_id, entry_id):
    if not await schema_ready(session):
        return None
    return await session.scalar(text("SELECT accounting.supplier_plan_booked_through(:org,:entry)"),
                                {"org": org_id, "entry": entry_id})


async def registered_supplier_tax_id(session, org_id, entry_id):
    if not await session.scalar(text("""
        SELECT to_regprocedure('accounting.supplier_plan_registered_tax_id(integer,integer)') IS NOT NULL
    """)):
        return None
    return await session.scalar(text("SELECT accounting.supplier_plan_registered_tax_id(:org,:entry)"),
                                {"org": org_id, "entry": entry_id})


async def prepare(session, org_id, data, source, source_row, mapping, posting):
    reference = data.supplier_payment_plan
    if reference is None and (
        source.get("direction") != "payment" or data.settlement_account.split(".")[0] != "60"
    ):
        return None
    from modules.accounting.bank_import import _canonical

    ready = await schema_ready(session)
    actual_on = date.fromisoformat(source["occurred_on"])
    if reference is None:
        # A 0264 database may already have approvals while the posting guards are unavailable.
        # Keep the ordinary legacy import route for positions with no plan.
        if session.get_bind().dialect.name != "postgresql" or not await session.scalar(
            text("SELECT to_regclass('accounting.supplier_expense_payment_plan') IS NOT NULL")
        ):
            return None
        required = await session.scalar(text("""
            SELECT EXISTS (
                SELECT 1 FROM accounting.supplier_expense_payment_plan p JOIN accounting.line l ON l.entry_id=p.expense_entry_id
                WHERE p.organization_id=:org AND p.revision=1 AND l.side='credit'
                AND l.account_code=:account AND l.category='liability' AND NOT l.cash
                AND (p.recorded_at AT TIME ZONE 'Europe/Minsk')::date<=:on
                AND (l.dimensions::jsonb=CAST(:dims AS jsonb) OR
                    (l.currency='BYN' AND accounting.period_expense_reference(CAST(:dims AS jsonb),l.dimensions::jsonb))))
        """) if not ready else text("""
            SELECT accounting.supplier_plan_requires_approval(:org,:account,CAST(:dims AS jsonb),:on)
        """), {"org": org_id, "account": data.settlement_account, "dims": _canonical(data.settlement_dimensions),
                "on": actual_on})
        if required:
            raise service.AccountingError("Select an approved supplier payment plan for this statement")
        return None
    if not ready:
        raise service.AccountingError("Supplier payment confirmation requires its verified accounting schema")
    approved = (await session.execute(text("""
        SELECT * FROM accounting.supplier_expense_payment_plan
        WHERE organization_id=:org AND plan_id=:plan ORDER BY revision DESC LIMIT 1
    """), {"org": org_id, "plan": reference.plan_id})).mappings().one_or_none()
    if (approved is None or approved["state"] != "approved" or approved["revision"] != reference.approval_revision
            or actual_on < approved["recorded_at"].astimezone(supplier_expense_calendar.MINSK).date()):
        raise service.AccountingError("The supplier payment approval is stale or later than the statement")
    if await fulfillment(session, org_id, reference.plan_id):
        raise service.AccountingError("This supplier payment plan is already fulfilled")

    origin = (await session.execute(text("""
        SELECT l.account_code,l.dimensions FROM accounting.line l
        WHERE l.entry_id=:entry AND l.side='credit' AND l.category='liability' AND NOT l.cash
              AND l.account_code ~ '^60([.]|$)'
    """), {"entry": approved["expense_entry_id"]})).mappings().one()
    cash_amount = Decimal(source["amount"])
    cash_line = next((line for line in posting.lines if line.account == data.bank_account and line.side == "credit"),
                     None) if source.get("direction") == "payment" else None
    supplier_line = next((line for line in posting.lines if line.account == data.settlement_account
                          and line.side == "debit" and line.currency == approved["currency"]
                          and line.dimensions == origin["dimensions"]), None)
    if (cash_line is None or source_row.payment_id is not None or source_row.allocation_id is not None
            or source["payer_name"] is None or data.posting_date < actual_on
            or source["payer_name"].strip().lower() != origin["dimensions"]["counterparty"].strip().lower()
            or data.settlement_account != origin["account_code"] or data.settlement_dimensions != origin["dimensions"]
            or supplier_line is None or (supplier_line.original_amount or supplier_line.amount) != approved["amount"]
            or mapping["mapping_id"] != approved["bank_mapping_id"]):
        raise service.AccountingError("Statement must match the approved supplier, payable, nominal amount and bank account")
    expected_tax_id = await registered_supplier_tax_id(session, org_id, approved["expense_entry_id"])
    if expected_tax_id == "":
        raise service.AccountingError("В зарегистрированной версии акта не подтверждён УНП поставщика.")
    if expected_tax_id is not None and (source["payer_unp"] or "").strip() != expected_tax_id:
        raise service.AccountingError("УНП в выписке не совпадает с УНП поставщика в зарегистрированном акте.")
    if cash_line.amount > approved["limit_byn"]:
        raise service.AccountingError("Statement amount exceeds the approved BYN limit")
    available = await session.scalar(text("""
        SELECT accounting.supplier_plan_cash_minimum(:org,:mapping,:actual,:posting,NULL)
    """), {"org": org_id, "mapping": approved["bank_mapping_id"], "actual": actual_on, "posting": data.posting_date})
    if cash_amount > available:
        raise service.AccountingError("Insufficient available funds on the approved bank account")

    on_dates = {data.posting_date, supplier_expense_calendar.today()}
    through = await booked_through(session, org_id, approved["expense_entry_id"])
    if through is not None:
        on_dates.add(through)
    for on in sorted(on_dates):
        snapshot = await supplier_expense_calendar.calendar(session, org_id, on)
        payable = next((row for row in snapshot["payables"]
                        if row["source"] is not None and row["source"]["entry_id"] == approved["expense_entry_id"]), None)
        if payable is None or Decimal(payable["outstanding"]) < approved["amount"]:
            raise service.AccountingError("Reconcile the open supplier payable before posting")
        bank_tax_ids = {row["bank_source_id"] for row in payable["payments"] if row["bank_source_id"] is not None}
        if bank_tax_ids:
            supplier_tax_ids = (await session.execute(text("""
                SELECT DISTINCT btrim(payer_unp) FROM finance.bank_transaction
                WHERE id=ANY(:sources) AND nullif(btrim(payer_unp),'') IS NOT NULL
            """), {"sources": sorted(bank_tax_ids)})).scalars().all()
            current_tax_id = (source["payer_unp"] or "").strip()
            if current_tax_id and any(tax_id != current_tax_id for tax_id in supplier_tax_ids):
                raise service.AccountingError("Statement counterparty identifier conflicts with earlier supplier payments")

    return {**reference.model_dump(mode="json"), "expense_entry_id": approved["expense_entry_id"],
            "currency": approved["currency"], "nominal": f'{approved["amount"]:.2f}',
            "actual_byn": f"{cash_line.amount:.2f}", "limit_byn": f'{approved["limit_byn"]:.2f}',
            "bank_mapping_id": approved["bank_mapping_id"], "director": approved["actor"]}


class SupplierPaymentReturnReference(Input):
    original_entry_id: int = Field(strict=True, gt=0)


def _purpose_references_payment(purpose, reference):
    if not reference:
        return False
    return re.search(rf"(?<![\w./:-]){re.escape(reference)}(?![\w./:-])", purpose or "") is not None


async def return_schema_ready(session):
    return session.get_bind().dialect.name == "postgresql" and await session.scalar(text("""
        SELECT to_regclass('accounting.supplier_plan_payment_return') IS NOT NULL
            AND to_regclass('accounting.uq_supplier_plan_payment_return') IS NOT NULL
            AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgenabled IN ('O','A')
                AND tgrelid=to_regclass('accounting.bank_import_receipt')
                AND tgname='supplier_plan_payment_return_guard')
            AND EXISTS (SELECT 1 FROM pg_trigger WHERE tgenabled IN ('O','A')
                AND tgrelid=to_regclass('accounting.entry')
                AND tgname='require_supplier_payment_return_receipt')
    """))


async def payment_returns(session, org_id, *, as_of=None, known_before=None, posting_from=None):
    if not await return_schema_ready(session):
        return {}
    rows = (await session.execute(text("""
        SELECT entry_id, source_transaction_id, posting_date, operation_date, amount,
            original_entry_id, plan_id, expense_entry_id
        FROM accounting.supplier_plan_payment_return
        WHERE organization_id=:org AND (CAST(:on AS date) IS NULL OR posting_date<=:on)
          AND (CAST(:first AS date) IS NULL OR posting_date>=:first)
          AND (CAST(:known AS timestamptz) IS NULL OR created_at<:known)
    """), {"org": org_id, "on": as_of, "known": known_before, "first": posting_from})).mappings()
    return {row["entry_id"]: {
        "entry_id": row["entry_id"], "statement_id": row["source_transaction_id"],
        "posting_date": row["posting_date"].isoformat(), "statement_on": row["operation_date"].isoformat(),
        "amount": f'{row["amount"]:.2f}', "currency": "BYN", "original_entry_id": row["original_entry_id"],
        "expense_entry_id": row["expense_entry_id"], "plan_id": str(row["plan_id"]),
    } for row in rows}


async def link_cash_movements(session, org_id, movements, *, first, last, known_before):
    """Attach the original act to planned payments and their returns."""
    bank_movements = [row for row in movements if row["operation"] == "bank_settlement"]
    if not bank_movements:
        return
    payments = await fulfillment(session, org_id, as_of=last, known_before=known_before, posting_from=first)
    returns = await payment_returns(session, org_id, as_of=last, known_before=known_before, posting_from=first)
    links = {row["entry_id"]: {**row, "plan_id": str(plan_id)} for plan_id, row in payments.items()}
    links.update(returns)
    expense_ids = {links[row["entry_id"]]["expense_entry_id"]
                   for row in bank_movements if row["entry_id"] in links}
    if not expense_ids:
        return

    query = select(Entry.id, Entry.source, Entry.source_version).where(
        Entry.organization_id == org_id, Entry.id.in_(expense_ids), Entry.operation == "inventory_late_cost",
    )
    if known_before is not None:
        query = query.where(Entry.created_at < known_before)
    sources = {}
    for entry_id, source, version in await session.execute(query):
        identity = supplier_expense_calendar.EXPENSE_SOURCE.fullmatch(source)
        if identity:
            sources[entry_id] = {"entry_id": entry_id, "expense_id": int(identity[1]), "source_version": version}

    for movement in bank_movements:
        link = links.get(movement["entry_id"])
        if link is None:
            continue
        movement["supplier_plan_id"] = link["plan_id"]
        movement["supplier_expense_source"] = sources.get(link["expense_entry_id"])
        if "original_entry_id" in link:
            movement["supplier_original_payment_entry_id"] = link["original_entry_id"]


async def require_return_reference(session, org_id, source_id):
    if await return_schema_ready(session) and await session.scalar(text("""
        SELECT accounting.requires_supplier_payment_return(:org,:source)
    """), {"org": org_id, "source": source_id}):
        raise service.AccountingError("A matched supplier bank return requires its original payment reference")


async def preview_return(session, org_id, data, source, source_row):
    original_id = data.supplier_payment_return.original_entry_id
    if not await schema_ready(session):
        raise service.AccountingError("Supplier payment return requires a verified supplier payment journal")
    original = await session.scalar(select(BankImportReceipt).where(
        BankImportReceipt.organization_id == org_id, BankImportReceipt.entry_id == original_id,
    ))
    if original is None or "supplier_payment_plan" not in original.command:
        raise service.AccountingError("Select the original fulfilled supplier payment in this organization")

    if await return_schema_ready(session) and await session.scalar(text("""
        SELECT EXISTS (SELECT 1 FROM accounting.supplier_plan_payment_return
            WHERE organization_id=:org AND original_entry_id=:original)
    """), {"org": org_id, "original": original_id}):
        raise service.AccountingError("This supplier payment has already been returned")
    plan_id = UUID(original.command["supplier_payment_plan"]["plan_id"])
    completed = (await fulfillment(session, org_id, plan_id)).get(plan_id)
    entry = await session.get(Entry, original_id)
    if (completed is None or completed["entry_id"] != original_id or entry is None
            or entry.digest != original.digest or service.digest(PostingInput.model_validate(original.posting)) != entry.digest):
        raise service.AccountingError("Original supplier payment no longer matches its verified journal")
    belongs = await session.scalar(select(SourceBinding.ownership).where(
        SourceBinding.organization_id == org_id, SourceBinding.source_type == "finance_bank_transaction",
        SourceBinding.source_id == original.source_transaction_id,
    ))
    previous = await session.get(BankTransaction, original.source_transaction_id)
    if (belongs != "own" or previous is None or previous.direction != "payment" or previous.currency != "BYN"
            or previous.amount != original.amount or previous.ext_id != original.source_ext_id
            or previous.occurred_on != original.operation_date or entry.rule_version != "bank-byn-v1"):
        raise service.AccountingError("Select a verified BYN supplier payment from the owned bank journal")

    if (source.get("direction") != "receipt" or source["transaction_id"] == original.source_transaction_id
            or source_row.payment_id is not None or source_row.allocation_id is not None
            or Decimal(source["amount"]) != original.amount
            or (source["source_provider"], source["account_code"]) !=
               (previous.source_provider, previous.account_code)
            or original.bank_account != data.bank_account or data.cash_activity != original.command["cash_activity"]
            or original.command["bank_dimensions"] != data.bank_dimensions
            or original.settlement_account != data.settlement_account
            or original.command["settlement_dimensions"] != data.settlement_dimensions
            or original.operation_date > date.fromisoformat(source["occurred_on"])
            or original.posting_date > data.posting_date):
        raise service.AccountingError("A supplier return must match the paid amount, accounts and bank date")
    reference = previous.source_external_id
    purpose = source.get("purpose")
    if (not previous.payer_unp or source.get("payer_unp") != previous.payer_unp
            or (source.get("payer_name") or "").strip().lower() != (previous.payer_name or "").strip().lower()
            or not _purpose_references_payment(purpose, reference)):
        raise service.AccountingError("The incoming statement must identify the same supplier and reference the original payment")
    other_references = await session.scalars(select(BankTransaction.source_external_id)
        .join(BankImportReceipt, BankImportReceipt.source_transaction_id == BankTransaction.id)
        .where(BankImportReceipt.organization_id == org_id, BankImportReceipt.entry_id != original_id,
               BankImportReceipt.command["supplier_payment_plan"]["plan_id"].as_string().is_not(None),
               BankTransaction.source_provider == previous.source_provider, BankTransaction.account_code == previous.account_code,
               BankTransaction.currency == previous.currency, BankTransaction.payer_unp == previous.payer_unp,
               BankTransaction.amount == previous.amount))
    if any(_purpose_references_payment(purpose, other) for other in other_references):
        raise service.AccountingError("The incoming statement references more than one fulfilled supplier payment")

    if await session.scalar(select(Entry.id).where(
        Entry.organization_id == org_id, Entry.correction_of == completed["expense_entry_id"],
        Entry.operation.in_((service.PERIOD_EXPENSE_REVERSAL, service.POOL_EXPENSE_REVERSAL)),
    ).limit(1)) is not None:
        raise service.AccountingError("Reconcile the supplier claim for the reversed expense before recording a return")
    calendar = await supplier_expense_calendar.calendar(
        session, org_id, data.posting_date, include_settled=True,
    )
    payable = next((row for row in calendar["payables"]
                    if row["source"] and row["source"]["entry_id"] == completed["expense_entry_id"]), None)
    if payable is None or not any(
        payment["entry_id"] == original_id and payment["evidence_status"] == "statement_recorded"
        for payment in payable["payments"]
    ):
        raise service.AccountingError("Reconcile the original expense and any supplier claim before returning this payment")

    open_before = Decimal(payable["outstanding"])
    return {
        "original_entry_id": original_id, "original_statement_id": original.source_transaction_id,
        "statement_reference": reference, "plan_id": str(plan_id),
        "approval_revision": completed["approval_revision"], "expense_entry_id": completed["expense_entry_id"],
        "currency": "BYN", "amount": f"{original.amount:.2f}",
        "payable_before": f"{abs(open_before):.2f}", "payable_after": f"{open_before + original.amount:.2f}",
        "cash_inflow": f"{original.amount:.2f}",
    }
