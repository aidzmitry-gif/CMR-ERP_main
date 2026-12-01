"""Ledger transactions. Callers own commit; organization row serializes all writers."""
from __future__ import annotations

import hashlib
import json
import re
from calendar import monthrange
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from sqlalchemy import select, text

from core.domain.reference import Currency
from modules.accounting.models import (
    Account,
    Audit,
    CatalogAdoption,
    Entry,
    FinancialCloseReceipt,
    FinancialReopenItem,
    Inbox,
    LateCostReceipt,
    Line,
    ManualDocument,
    ManualDocumentVoid,
    OpeningImportReceipt,
    Organization,
    Period,
    Policy,
    SourceControl,
)
from modules.accounting.schemas import OPENING_RECORDED_VALUATION, PostingInput

CLOSE_STEPS = (
    "documents", "bank", "settlements", "stock", "costing", "depreciation",
    "fx", "tax", "financial_result", "trial_balance",
)
RETURN_CREDIT_PREFIX = "customer-return-credit:"
FOREIGN_BANK_RULE = "bank-fx-v1"
FOREIGN_PERIOD_EXPENSE_RULE = "period-expense-fx-v1"
FOREIGN_PERIOD_EXPENSE_PREFIX = "supplier-expense-fx:"
FOREIGN_SHIPMENT_RULE_PREFIX = "fx-shipment-v1:"
FOREIGN_SERVICE_SALE_RULE = "customer-service-sale-fx-v1"
FOREIGN_SERVICE_REVERSAL_RULE = "customer-service-reversal-fx-v1"
FOREIGN_SERVICE_RULES = frozenset({FOREIGN_SERVICE_SALE_RULE, FOREIGN_SERVICE_REVERSAL_RULE})
FOREIGN_RETURN_RULE = "fx-return-v1"
FOREIGN_RETURN_RULE_PREFIX = FOREIGN_RETURN_RULE + ":"
FOREIGN_CUSTOMER_ADVANCE_PREFIX = "customer-advance:fx:"
PERIOD_EXPENSE_REVERSAL = "period_expense_reversal"
PERIOD_EXPENSE_REVERSAL_PREFIX = "period-expense-reversal:"
PERIOD_EXPENSE_REVERSAL_RULE = "period-expense-reversal-v1"
PAID_PERIOD_EXPENSE_REVERSAL_RULE = "period-expense-reversal-v2"
PERIOD_EXPENSE_REVERSAL_RULES = {PERIOD_EXPENSE_REVERSAL_RULE, PAID_PERIOD_EXPENSE_REVERSAL_RULE}
POOL_EXPENSE_REVERSAL = "pool_expense_reversal"
POOL_EXPENSE_REVERSAL_PREFIX = "pool-expense-reversal:"
POOL_EXPENSE_REVERSAL_RULE = "pool-expense-reversal-v1"
PAID_POOL_EXPENSE_REVERSAL_RULE = "pool-expense-reversal-v2"
SUPPLIER_CLAIM_PREFIX = "supplier-claim:"
SUPPLIER_CLAIM_ORIGIN = "supplier_claim_origin_id"
PERIOD_EXPENSE_ALLOCATION = "period_expense_allocation"
PERIOD_EXPENSE_ALLOCATION_PREFIX = "period-expense-allocation:"
PERIOD_EXPENSE_ALLOCATION_RULE = "period-expense-allocation-v1"
PERIOD_EXPENSE_CHAIN_RULE = "period-expense-allocation-v2"
_FOREIGN_PERIOD_POSITION = re.compile(r"supplier-expense-fx:([1-9][0-9]*):[1-9][0-9]*")


def is_foreign_supplier_expense_position(dimensions: dict[str, str]) -> bool:
    reference = dimensions.get("settlement_document")
    match = _FOREIGN_PERIOD_POSITION.fullmatch(reference) if isinstance(reference, str) else None
    return match is not None and dimensions.get("supplier_fx_expense_origin_id") == match[1]


def _validate_return_credit_reference(data: PostingInput, *, customer_return: bool, return_credit_payout: bool,
                                      fx_revaluation: bool) -> None:
    credit_lines = [line for line in data.lines
                    if line.dimensions.get("settlement_document", "").startswith(RETURN_CREDIT_PREFIX)]
    valuation = (fx_revaluation and data.operation == "fx_revaluation" and data.rule_version == "fx-revaluation-v4"
                 and all(line.currency == "BYN" and line.original_amount is None for line in credit_lines))
    if credit_lines and not (customer_return or return_credit_payout or valuation):
        raise AccountingError("Возврат покупателю проводится по привязанной строке банковской выписки.")
    if return_credit_payout and (not credit_lines or data.operation != "bank_settlement"
                                 or data.rule_version not in {"bank-byn-v1", FOREIGN_BANK_RULE} or data.correction_of
                                 or data.opening or not data.source.startswith("finance:bank-transaction:")):
        raise AccountingError("Строка выплаты по возврату не подтверждена банковской выпиской.")


def _validate_customer_return_source(data: PostingInput, org_id: int, *, customer_return: bool) -> None:
    prefix = "accounting:shipment-return:"
    reserved = data.source.startswith(prefix)
    if (data.operation == "customer_return" or reserved) and not customer_return:
        raise AccountingError("Customer return postings require the verified dedicated confirmation workflow")
    if customer_return and (
        data.operation != "customer_return"
        or not data.source.startswith(f"{prefix}{org_id}:")
    ):
        raise AccountingError("Invalid dedicated customer return posting source")


class AccountingError(ValueError):
    pass


class MissingPostingAnalytics(AccountingError):
    def __init__(self, account: Account, missing: set[str], available: set[str]):
        self.missing = sorted(missing)
        super().__init__(f"Account {account.code}: missing analytics {self.missing}")
        self.code = account.code
        self.category = account.category
        self.quantity_tracking = account.quantity_tracking
        self.available_dimensions = sorted(available)


class UnsupportedPostingCurrency(AccountingError):
    def __init__(self, account: Account):
        super().__init__(f"Account {account.code} does not support foreign currency")
        self.code = account.code
        self.category = account.category
        self.quantity_tracking = account.quantity_tracking


class ClosingSourceBlocked(AccountingError):
    def __init__(self, detail: str, message: str, *, source_document: dict | None = None,
                 blocking_month: str | None = None):
        super().__init__(detail)
        self.message = message
        self.source_document = source_document
        self.blocking_month = blocking_month


async def reject_correction_receipt_source(session, org_id: int, source: str):
    """A linked correction draft is evidence only until its dedicated workflow exists."""
    prefix = "procurement:receipt:"
    if not source.startswith(prefix):
        return
    receipt_id = source.removeprefix(prefix)
    if (not receipt_id.isascii() or not receipt_id.isdigit() or receipt_id.startswith("0")
            or len(receipt_id) > 10):
        return
    parsed_receipt_id = int(receipt_id)
    if parsed_receipt_id > 2_147_483_647:
        return
    from modules.procurement.receipt_documents import ReceiptDocument

    blocked = await session.scalar(select(ReceiptDocument.id).where(
        ReceiptDocument.id == parsed_receipt_id,
        ReceiptDocument.organization_id == org_id,
        ReceiptDocument.correction_of_receipt_id.is_not(None),
    ))
    if blocked is not None:
        raise AccountingError("Receipt correction draft requires the separately approved correction workflow")


async def lock_organization(session, organization_id):
    statement = select(Organization).where(Organization.id == organization_id)
    if session.info.get("accounting_read_only_snapshot"):
        # A repeatable-read, database-enforced read-only transaction cannot use
        # FOR UPDATE.  Its stable snapshot replaces the writer lock only for
        # this explicit pilot verification context.
        dialect = session.bind.dialect.name
        if dialect == "postgresql":
            read_only = await session.scalar(text("SHOW transaction_read_only"))
            isolation = await session.scalar(text("SHOW transaction_isolation"))
            if read_only != "on" or isolation != "repeatable read":
                raise AccountingError("Read-only accounting snapshot requires repeatable read")
        elif dialect == "sqlite":
            if await session.scalar(text("PRAGMA query_only")) != 1:
                raise AccountingError("Read-only accounting snapshot requires query_only")
        else:
            raise AccountingError("Unsupported read-only accounting snapshot database")
    else:
        statement = statement.with_for_update()
    org = await session.scalar(statement.execution_options(populate_existing=True))
    if org is None:
        raise AccountingError("Organization not found")
    return org


def audit(session, org_id, actor, action, detail):
    session.add(Audit(organization_id=org_id, actor=actor, action=action, detail=detail))


async def period_for(session, org_id, month):
    # Called only under the organization lock.
    row = await session.scalar(select(Period).where(
        Period.organization_id == org_id, Period.month == month
    ).execution_options(populate_existing=True))
    if row is None:
        row = Period(organization_id=org_id, month=month, generation=0, closed=False)
        session.add(row)
        await session.flush()
    return row


async def require_open_posting_period(session, org_id, posting_date):
    # Backdated movement must preserve both this period and any later signed close.
    closed = await session.scalar(select(Period.id).where(
        Period.organization_id == org_id, Period.month >= posting_date.strftime("%Y-%m"), Period.closed.is_(True)
    ).limit(1))
    if closed:
        raise AccountingError("Reopen this and all later closed periods before posting")


async def accounts_on(session, org_id, on):
    rows = (await session.scalars(select(Account).where(
        Account.organization_id == org_id, Account.valid_from <= on
    ).order_by(Account.valid_from, Account.id))).all()
    return {row.code: row for row in rows}


def digest(data):
    return hashlib.sha256(json.dumps(data.model_dump(mode="json"), ensure_ascii=False,
                                     sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _snapshot_digest(snapshot: dict) -> str:
    return hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def catalog_adoption_result(row: CatalogAdoption) -> dict:
    snapshot = dict(row.snapshot)
    if _snapshot_digest(snapshot) != row.digest:
        raise AccountingError("Catalog adoption integrity requires reconciliation")
    return {
        "catalog_adoption_id": row.id,
        "organization_id": row.organization_id,
        "effective_from": row.effective_from.isoformat(),
        "evidence": row.evidence,
        "catalog_version": row.catalog_version,
        "catalog_source": row.catalog_source,
        "catalog_review_state": row.catalog_review_state,
        "current_normative_verified": row.current_normative_verified,
        "request_key": row.request_key,
        "digest": row.digest,
        "actor": row.actor,
    }


async def create_catalog_adoption(session, org_id, data, actor: str) -> dict:
    """Append a receipt whose catalogue provenance is captured server-side."""
    replay = await catalog_adoption_replay(session, org_id, data)
    if replay is not None:
        return replay
    request_digest = digest(data)
    occupied = await session.scalar(select(CatalogAdoption.id).where(
        CatalogAdoption.organization_id == org_id,
        CatalogAdoption.effective_from == data.effective_from,
    ))
    if occupied is not None:
        raise AccountingError("Catalog adoption already exists for this effective date")

    from modules.accounting.catalog import catalogue

    catalog = catalogue()
    snapshot = {
        "organization_id": org_id,
        "effective_from": data.effective_from.isoformat(),
        "evidence": data.evidence,
        "catalog_version": catalog["version"],
        "catalog_source": catalog["source"],
        "catalog_review_state": catalog["normative_review"],
        "current_normative_verified": catalog["current_normative_verified"],
        "chart_codes_verified": catalog["chart_codes_verified"],
    }
    row = CatalogAdoption(
        organization_id=org_id,
        effective_from=data.effective_from,
        evidence=data.evidence,
        catalog_version=catalog["version"],
        catalog_source=catalog["source"],
        catalog_review_state=catalog["normative_review"],
        current_normative_verified=catalog["current_normative_verified"],
        request_key=str(data.request_key),
        request_digest=request_digest,
        digest=_snapshot_digest(snapshot),
        snapshot=snapshot,
        actor=actor,
    )
    session.add(row)
    await session.flush()
    return catalog_adoption_result(row)


async def catalog_adoption_replay(session, org_id, data) -> dict | None:
    """Return a matching immutable receipt before any prospective-date gate."""
    await lock_organization(session, org_id)
    request_digest = digest(data)
    existing = await session.scalar(select(CatalogAdoption).where(
        CatalogAdoption.organization_id == org_id,
        CatalogAdoption.request_key == str(data.request_key),
    ))
    if existing is None:
        return None
    if existing.request_digest != request_digest:
        raise AccountingError("Catalog adoption request was reused with different content")
    return catalog_adoption_result(existing)


async def catalog_adoption_on(session, org_id, on):
    return await session.scalar(select(CatalogAdoption).where(
        CatalogAdoption.organization_id == org_id,
        CatalogAdoption.effective_from <= on,
    ).order_by(CatalogAdoption.effective_from.desc(), CatalogAdoption.id.desc()).limit(1))


def _validate_period_expense_reversal(data, *, period_expense_reversal=False):
    claimed = (data.operation == PERIOD_EXPENSE_REVERSAL or data.source.startswith(PERIOD_EXPENSE_REVERSAL_PREFIX)
               or data.rule_version in PERIOD_EXPENSE_REVERSAL_RULES)
    if claimed != period_expense_reversal or (claimed and (
        data.operation != PERIOD_EXPENSE_REVERSAL or data.rule_version not in PERIOD_EXPENSE_REVERSAL_RULES
        or not data.correction_of or data.opening
        or data.source != f"{PERIOD_EXPENSE_REVERSAL_PREFIX}{data.correction_of}"
    )):
        raise AccountingError("Period expense reversal requires its dedicated reviewed confirmation")


def _validate_supplier_claim(data, *, period_expense_reversal=False, supplier_claim_refund=False,
                             period_expense_allocation=False, pool_expense_reversal=False):
    allocation_rules = {PERIOD_EXPENSE_ALLOCATION_RULE, PERIOD_EXPENSE_CHAIN_RULE}
    allocation = (data.operation == PERIOD_EXPENSE_ALLOCATION or data.rule_version in allocation_rules
                  or data.source.startswith(PERIOD_EXPENSE_ALLOCATION_PREFIX))
    if allocation != period_expense_allocation or (allocation and (
        data.operation != PERIOD_EXPENSE_ALLOCATION or data.rule_version not in allocation_rules
        or data.opening or data.correction_of
    )):
        raise AccountingError("Supplier payment allocation requires a reviewed expense correction")
    claim_lines = [line for line in data.lines if SUPPLIER_CLAIM_ORIGIN in line.dimensions]
    if not claim_lines and not supplier_claim_refund and not allocation:
        return
    if allocation:
        target = data.lines[0]
        if (target.side != "debit" or target.account.split(".")[0] != "60" or target in claim_lines
                or not claim_lines or len(data.lines) != len(claim_lines) + 1
                or not data.source.startswith(PERIOD_EXPENSE_ALLOCATION_PREFIX)):
            raise AccountingError("Supplier payment allocation requires one payable and verified claim credits")
        if all(line.side == "credit" and line.account.split(".")[:2] == ["76", "3"]
            and line.dimensions.get("settlement_document") == SUPPLIER_CLAIM_PREFIX + line.dimensions[SUPPLIER_CLAIM_ORIGIN]
            for line in claim_lines):
            return
        raise AccountingError("Supplier payment allocation requires verified claim credits")
    if len(claim_lines) == 1:
        line = claim_lines[0]
        valid_identity = (line.account.split(".")[:2] == ["76", "3"]
            and line.dimensions.get("settlement_document") == SUPPLIER_CLAIM_PREFIX + line.dimensions[SUPPLIER_CLAIM_ORIGIN])
        reversal = (period_expense_reversal and data.rule_version == PAID_PERIOD_EXPENSE_REVERSAL_RULE
                    or pool_expense_reversal and data.rule_version == PAID_POOL_EXPENSE_REVERSAL_RULE)
        if (valid_identity and reversal and line.side == "debit"
                and line.dimensions[SUPPLIER_CLAIM_ORIGIN] == str(data.correction_of)):
            return
        if (valid_identity and supplier_claim_refund and data.operation == "bank_settlement" and data.rule_version == "bank-byn-v1"
                and data.source.startswith("finance:bank-transaction:") and line.side == "credit"):
            return
    raise AccountingError("Supplier claims require an approved expense reversal, correction or incoming bank import")


async def validate_posting(session, org_id, data: PostingInput, *, inventory_purchase=False, inventory_issue=False, inventory_sale=False,
                           financial_transfer=False, late_cost=False, production_overhead=False, production_correction=False,
                           production_output_transfer=False, production_output_correction=False, production_labor_import=False,
                           payroll_accrual_import=False,
                           payroll_statutory_import=False,
                           fixed_asset_depreciation=False, repair_accounting=False, customer_return=False,
                           fx_revaluation=False, settlement_offset=False, stock_opening=False, return_credit_payout=False,
                           fx_bank_settlement=False, foreign_shipment=False, period_expense_reversal=False,
                           supplier_claim_refund=False, period_expense_allocation=False, pool_expense_reversal=False,
                           customer_service_sale=False, customer_service_reversal=False, foreign_service_sale=False,
                           late_cost_account_roles: Literal["standard", "material"] | None = None,
                           onec_sale_import=False, historical_opening=False):
    from modules.accounting.onec_ledger_replay import OPERATION, PREFIX, RULE, guard_native_expense

    if data.operation == OPERATION or data.source.strip().casefold().startswith(PREFIX) or data.rule_version.startswith(RULE):
        raise AccountingError("Историческая проводка 1С требует подтверждённого исходного пакета.")
    if late_cost:
        await guard_native_expense(session, org_id, data.source)
    _validate_onec_sale_posting(data, onec_sale_import)
    validate_service_reversal(data, customer_service_reversal)
    foreign_service_reversal = customer_service_reversal and data.rule_version == FOREIGN_SERVICE_REVERSAL_RULE
    service_rule = FOREIGN_SERVICE_SALE_RULE if foreign_service_sale else "customer-service-sale-v1"
    service_origin = (data.operation == "customer_service_sale" or data.rule_version in {
        "customer-service-sale-v1", FOREIGN_SERVICE_SALE_RULE,
    }
                      or data.source.strip().casefold().startswith("sales:service-performance:"))
    if (foreign_service_sale and not customer_service_sale) or service_origin != customer_service_sale or (service_origin and (
        data.operation != "customer_service_sale" or data.rule_version != service_rule
        or not data.source.startswith("sales:service-performance:") or data.opening or data.correction_of
        or data.source_version != 1
    )):
        raise AccountingError("Реализация услуги требует подтверждённого акта")
    pool_rules = {POOL_EXPENSE_REVERSAL_RULE, PAID_POOL_EXPENSE_REVERSAL_RULE}
    pool_claimed = (data.operation == POOL_EXPENSE_REVERSAL or data.rule_version in pool_rules
                    or data.source.startswith(POOL_EXPENSE_REVERSAL_PREFIX))
    if pool_claimed != pool_expense_reversal or (pool_claimed and (
            data.operation != POOL_EXPENSE_REVERSAL or data.rule_version not in pool_rules
            or data.correction_of is None or data.source != f"{POOL_EXPENSE_REVERSAL_PREFIX}{data.correction_of}"
            or data.opening or data.source_version != 1)):
        raise AccountingError("Сторно допрасходов требует отдельной операции с подтверждённым основанием.")
    if (not (late_cost or period_expense_reversal or pool_expense_reversal or financial_transfer)
            and any("expense_source_line" in line.dimensions for line in data.lines)):
        raise AccountingError("Expense source lines require their confirmed supplier primary document")
    _validate_period_expense_reversal(data, period_expense_reversal=period_expense_reversal)
    _validate_supplier_claim(data, period_expense_reversal=period_expense_reversal, supplier_claim_refund=supplier_claim_refund,
                             period_expense_allocation=period_expense_allocation, pool_expense_reversal=pool_expense_reversal)
    await reject_correction_receipt_source(session, org_id, data.source)
    _validate_customer_return_source(data, org_id, customer_return=customer_return)
    _validate_return_credit_reference(data, customer_return=customer_return, return_credit_payout=return_credit_payout,
                                      fx_revaluation=fx_revaluation)
    if (data.rule_version == FOREIGN_BANK_RULE) != fx_bank_settlement or (
        fx_bank_settlement and (data.operation != "bank_settlement" or data.opening or data.correction_of
                                or not data.source.startswith("finance:bank-transaction:"))
    ):
        raise AccountingError("Foreign bank settlement requires its dedicated reviewed confirmation")
    if ((data.rule_version == FOREIGN_PERIOD_EXPENSE_RULE and not late_cost)
            or (not (data.rule_version == FOREIGN_PERIOD_EXPENSE_RULE or fx_bank_settlement or fx_revaluation)
                and any(is_foreign_supplier_expense_position(line.dimensions)
                        for line in data.lines))):
        raise AccountingError("Foreign supplier expense positions require their dedicated reviewed confirmation")
    if not (fx_bank_settlement or foreign_shipment or foreign_service_sale or foreign_service_reversal) and any(
        line.dimensions.get("settlement_document", "").startswith(FOREIGN_CUSTOMER_ADVANCE_PREFIX)
        for line in data.lines
    ):
        raise AccountingError("Foreign customer advance requires its dedicated reviewed confirmation")
    if (data.operation == "stock_opening" or data.source.startswith("stock-opening:")) and not stock_opening:
        raise AccountingError("Stock opening requires its dedicated preview and confirmation")
    if stock_opening and (data.operation != "stock_opening" or not data.opening or data.correction_of):
        raise AccountingError("Invalid internal stock opening")
    if data.operation == "inventory_purchase" and not inventory_purchase:
        raise AccountingError("Inventory purchases require a saved Procurement primary receipt")
    if inventory_purchase and (data.operation != "inventory_purchase" or data.opening):
        raise AccountingError("Invalid internal inventory purchase")
    if data.operation == 'production_output_cost_correction' and not production_output_correction:
        raise AccountingError('Output cost correction requires dedicated reviewed confirmation')
    if production_output_correction and (data.operation != 'production_output_cost_correction' or data.opening or not data.correction_of):
        raise AccountingError('Invalid internal output cost correction')
    if data.operation == 'production_overhead_correction' and not production_correction:
        raise AccountingError('Production correction requires its dedicated reviewed confirmation')
    if production_correction and (data.operation != 'production_overhead_correction' or data.opening or not data.correction_of):
        raise AccountingError('Invalid internal production correction')
    if data.operation == 'production_output_transfer' and not production_output_transfer:
        raise AccountingError('Production output transfer requires its dedicated reviewed confirmation')
    if production_output_transfer and (data.operation != 'production_output_transfer' or data.opening or data.correction_of):
        raise AccountingError('Invalid internal production output transfer')
    if data.operation == 'production_labor_import' and not production_labor_import:
        raise AccountingError('Production labor imports require their dedicated reviewed confirmation')
    if production_labor_import and (data.operation != 'production_labor_import' or data.opening or data.correction_of):
        raise AccountingError('Invalid internal production labor import')
    if data.operation == 'payroll_accrual_import' and not payroll_accrual_import:
        raise AccountingError('Payroll accrual imports require their dedicated reviewed confirmation')
    if payroll_accrual_import and (data.operation != 'payroll_accrual_import' or data.opening or data.correction_of):
        raise AccountingError('Invalid internal payroll accrual import')
    if data.operation == 'payroll_statutory_import' and not payroll_statutory_import:
        raise AccountingError('Statutory payroll imports require their dedicated reviewed confirmation')
    if payroll_statutory_import and (data.operation != 'payroll_statutory_import' or data.opening or data.correction_of):
        raise AccountingError('Invalid internal statutory payroll import')
    if data.operation == 'fixed_asset_depreciation' and not fixed_asset_depreciation:
        raise AccountingError('Fixed-asset depreciation requires its dedicated reviewed confirmation')
    if fixed_asset_depreciation and (data.operation != 'fixed_asset_depreciation' or data.opening or data.correction_of):
        raise AccountingError('Invalid internal fixed-asset depreciation')
    if data.operation == 'repair_service' and not repair_accounting:
        raise AccountingError('Repair service postings require their dedicated reviewed confirmation')
    if repair_accounting and (data.operation != 'repair_service' or data.opening or data.correction_of):
        raise AccountingError('Invalid internal repair service operation')
    if data.operation == "fx_revaluation" and not fx_revaluation:
        raise AccountingError("FX revaluation requires its dedicated reviewed confirmation")
    if fx_revaluation and (data.operation != "fx_revaluation" or data.opening):
        raise AccountingError("Invalid internal FX revaluation operation")
    if data.operation == "settlement_offset" and not settlement_offset:
        raise AccountingError("Settlement offsets require their dedicated reviewed confirmation")
    if settlement_offset and (data.operation != "settlement_offset" or data.opening or data.correction_of):
        raise AccountingError("Invalid internal settlement offset operation")
    if data.operation == 'production_overhead' and not production_overhead:
        raise AccountingError('Production overhead requires its dedicated reviewed confirmation')
    if production_overhead and (data.operation != 'production_overhead' or data.opening or data.correction_of):
        raise AccountingError('Invalid internal production overhead operation')
    if data.operation == "inventory_late_cost" and not late_cost:
        raise AccountingError("Late costs require the dedicated cost-layer confirmation rule")
    if late_cost and (data.operation != "inventory_late_cost" or data.opening or data.correction_of):
        raise AccountingError("Invalid internal late-cost operation")
    fx_shipment_rule = data.rule_version.startswith(FOREIGN_SHIPMENT_RULE_PREFIX)
    if fx_shipment_rule != foreign_shipment or (foreign_shipment and (
        data.operation != "inventory_sale" or not inventory_sale or data.opening or data.correction_of
        or not data.source.startswith(f"wms:physical-shipment:{org_id}:")
    )):
        raise AccountingError("Foreign shipment requires its dedicated original-act confirmation")
    if data.operation == "inventory_sale" and not inventory_sale:
        raise AccountingError("Inventory sales require the dedicated cost-confirmation rule")
    if data.operation == "inventory_issue" and not inventory_issue:
        raise AccountingError("Inventory issues require the dedicated cost-confirmation rule")
    if data.operation in {"period_close", "period_reopen"} and not financial_transfer:
        raise AccountingError("Financial-result transfer requires the dedicated closing or reopening command; period_close is reserved")
    if financial_transfer and (data.operation not in {"period_close", "period_reopen"} or data.opening):
        raise AccountingError("Invalid internal financial transfer")
    await require_open_posting_period(session, org_id, data.posting_date)
    policy = await session.scalar(select(Policy).where(
        Policy.organization_id == org_id, Policy.effective_from <= data.posting_date
    ).order_by(Policy.effective_from.desc()).limit(1))
    reversing = financial_transfer and data.operation == "period_reopen"
    if reversing:
        policy = await session.get(Policy, data.policy_id)
    if policy is None or policy.id != data.policy_id or policy.organization_id != org_id:
        raise AccountingError("An effective approved organization policy is required")
    if data.operation_date > data.posting_date or data.document_date > data.posting_date:
        raise AccountingError("Posting cannot precede the document or economic operation")
    previous = await session.scalar(select(Entry).where(
        Entry.organization_id == org_id, Entry.source == data.source,
        Entry.operation == data.operation,
    ).order_by(Entry.source_version.desc()).limit(1))
    if previous and (data.source_version <= previous.source_version
                     or data.correction_of != previous.id):
        raise AccountingError("A later source version must explicitly correct its latest entry")
    if data.correction_of:
        original = await session.get(Entry, data.correction_of)
        if not original or original.organization_id != org_id:
            raise AccountingError("Correction must reference an entry in this organization")
        if ((original.operation == "onec_sale_import") != (onec_sale_import and data.operation == "onec_sale_reversal")
                or original.operation == "onec_sale_reversal"):
            raise AccountingError("Для исправления реализации 1С требуется отдельная сверка источника.")
        if original.operation == "customer_return":
            raise AccountingError("Customer return postings cannot use generic correction; use a dedicated reviewed reversal")
        if ((original.operation == "customer_service_sale") != customer_service_reversal
                or original.operation == "customer_service_reversal"
                or (customer_service_reversal
                    and (original.rule_version == FOREIGN_SERVICE_SALE_RULE) != foreign_service_reversal)):
            raise AccountingError("Для исправления реализации услуги требуется исправление акта")
        if original.operation in {PERIOD_EXPENSE_REVERSAL, POOL_EXPENSE_REVERSAL}:
            raise AccountingError("An expense reversal cannot be changed by a generic correction")
        if original.operation == "inventory_late_cost":
            if pool_expense_reversal and original.rule_version != "late-cost-pool-v3":
                raise AccountingError("Для сторно нужен проведённый смешанный акт расходов.")
            period_expense = await session.scalar(select(LateCostReceipt.entry_id).where(
                LateCostReceipt.entry_id == original.id,
                LateCostReceipt.organization_id == org_id,
                LateCostReceipt.calculation["history"]["document"]["expense_scope"].as_string() == "period",
            ))
            if (period_expense is not None) != period_expense_reversal:
                raise AccountingError("Period expense requires a dedicated reversal of its documented cost allocations")
        elif period_expense_reversal or pool_expense_reversal:
            raise AccountingError("Period expense reversal requires an original period expense")
        if original.operation == "bank_settlement":
            if original.rule_version == FOREIGN_BANK_RULE:
                raise AccountingError("Foreign bank settlement corrections require reconciliation of the original statement")
            from modules.accounting.models import BankImportReceipt
            from modules.accounting.return_credit_bank import check_bank_correction

            await check_bank_correction(session, org_id, original.id)
            settled = await session.scalar(select(BankImportReceipt.entry_id).where(
                BankImportReceipt.entry_id == original.id, BankImportReceipt.organization_id == org_id,
                (BankImportReceipt.command["supplier_payment_plan"]["plan_id"].as_string().is_not(None)
                 | BankImportReceipt.command["supplier_payment_return"]["original_entry_id"].as_integer().is_not(None)),
            ))
            if settled is not None:
                raise AccountingError("An executed supplier payment plan needs statement reconciliation before correction")
        if original.operation in {'production_overhead', 'production_overhead_correction'} and not production_correction:
            raise AccountingError('Production overhead corrections require a dedicated allocation correction workflow')
        if original.posting_date > data.posting_date:
            raise AccountingError("Correction cannot precede its original")
        if original.operation in {"period_close", "period_reopen"} and not reversing:
            raise AccountingError("Technical financial transfers require the dedicated reopening command")
        if reversing and (original.operation != "period_close" or original.policy_id != data.policy_id):
            raise AccountingError("Financial reopening requires its original closing entry and policy")
    elif reversing:
        raise AccountingError("Financial reopening requires its original entry")
    if data.opening:
        accepted_import = await session.scalar(select(OpeningImportReceipt.id).where(
            OpeningImportReceipt.organization_id == org_id,
        ).limit(1))
        if accepted_import is not None:
            raise AccountingError("Opening balances are frozen after the accepted import")
        existing = await session.scalar(select(Entry.id).where(
            Entry.organization_id == org_id, Entry.opening.is_(False)
        ).limit(1))
        if existing or data.posting_date.day != 1 or data.correction_of:
            raise AccountingError("Opening balances must precede operations on the first of a month")
        other_date = await session.scalar(select(Entry.id).where(
            Entry.organization_id == org_id, Entry.opening.is_(True),
            Entry.posting_date != data.posting_date,
        ).limit(1))
        if other_date:
            raise AccountingError("Opening balances must share one cutover date")
    else:
        later_opening = await session.scalar(select(Entry.id).where(
            Entry.organization_id == org_id, Entry.opening.is_(True),
            Entry.posting_date > data.posting_date,
        ).limit(1))
        if later_opening:
            raise AccountingError("Posting predates imported opening balances")
    accounts = await accounts_on(session, org_id, data.posting_date)
    if reversing or customer_service_reversal:
        original_lines = (await session.scalars(select(Line).where(Line.entry_id == data.correction_of))).all()
        accounts = {line.account_code: await session.get(Account, line.account_id) for line in original_lines}
    if late_cost and late_cost_account_roles is not None:
        from modules.accounting.late_cost_commands import validate_account_roles

        # Preserve the account identity for retry before generic line validation.
        validate_account_roles(data, accounts, material=late_cost_account_roles == "material")
    total = Decimal("0")
    has_on_balance = False
    foreign = {line.currency for line in data.lines if line.currency != "BYN"}
    if foreign:
        known = set((await session.scalars(select(Currency.code).where(
            Currency.code.in_(foreign), Currency.is_active.is_(True),
        ))).all())
        if foreign - known:
            raise AccountingError(f"Unknown or inactive currency: {sorted(foreign - known)}")
    categories = {accounts[line.account].category for line in data.lines if line.account in accounts}
    if not financial_transfer and not data.opening and "equity" in categories and categories & {"income", "expense"}:
        raise AccountingError("Financial-result transfer between profit/loss and equity requires the dedicated closing command")
    for line in data.lines:
        account = accounts.get(line.account)
        if account is None:
            raise AccountingError(f"Account {line.account} is not effective for this organization")
        missing = set(account.required_dimensions) - line.dimensions.keys()
        if missing:
            available = set(line.dimensions)
            for related in data.lines:
                if related.account == line.account:
                    available.intersection_update(related.dimensions)
            raise MissingPostingAnalytics(account, missing, available)
        if line.currency != "BYN" and not account.currency_tracking:
            raise UnsupportedPostingCurrency(account)
        if line.rate_source == OPENING_RECORDED_VALUATION and not (historical_opening and data.opening):
            raise AccountingError("Recorded currency valuations require a verified opening import v2")
        # V1/V2 late-cost receipts remain debit-only.  V3 pool projection can
        # carry a signed cent redistribution between authenticated inventory
        # origins, so it may need a credit value-only line on owned inventory.
        cost_only = (late_cost and account.quantity_tracking and line.quantity is None
                     and (line.side == "debit" or data.rule_version == "late-cost-pool-v3"))
        cost_only |= pool_expense_reversal and account.quantity_tracking and line.quantity is None
        if cost_only and (account.category != "asset" or account.cash or line.currency != "BYN"
                          or line.account.split(".")[0] not in {"10", "41"}):
            raise AccountingError("Late cost requires owned BYN inventory")
        if production_output_correction and account.quantity_tracking and line.quantity is None:
            if account.category != "asset" or account.cash or line.currency != "BYN":
                raise AccountingError("Output cost correction requires owned BYN inventory")
            cost_only = True
        imported_opening = historical_opening and data.opening and account.quantity_tracking
        owned_inventory = account.category == "asset" and line.account.split(".")[0] in {"10", "41"}
        imported_inventory = (
            imported_opening and owned_inventory and not account.cash and line.currency == "BYN"
            and {"sku", "warehouse"} <= line.dimensions.keys()
        )
        cost_only |= (
            imported_opening and (imported_inventory or not owned_inventory)
            and line.amount > 0 and line.quantity is None
        )
        if not cost_only and account.quantity_tracking != (line.quantity is not None):
            raise AccountingError(f"Account {line.account}: quantity tracking mismatch")
        cash_valuation = account.cash and fx_revaluation
        if cash_valuation and (
            data.rule_version != "fx-cash-revaluation-v1" or account.category != "asset"
            or not account.currency_tracking or account.quantity_tracking
            or line.currency != "BYN" or line.original_amount is not None or line.cash_activity is not None
        ):
            raise AccountingError("Cash FX adjustment requires a reviewed BYN valuation line without cash activity")
        if account.cash and not data.opening and not cash_valuation and not line.cash_activity:
            raise AccountingError("Cash movement needs a cash-flow activity")
        if not account.cash and line.cash_activity:
            raise AccountingError("Only cash accounts may carry cash-flow activities")
        if account.category != "off_balance":
            has_on_balance = True
            return_nominal = (customer_return and data.rule_version.startswith(FOREIGN_RETURN_RULE_PREFIX)
                              and line.side == "credit" and not account.cash
                              and account.category in {"asset", "liability"})
            advance_nominal = (fx_bank_settlement and line.side == "credit" and not account.cash
                               and account.category == "liability"
                               and line.dimensions.get("settlement_document", "").startswith(FOREIGN_CUSTOMER_ADVANCE_PREFIX))
            zero_foreign_leg = ((foreign_shipment or foreign_service_sale or foreign_service_reversal
                                 or return_nominal or advance_nominal)
                                and line.currency != "BYN"
                                and line.original_amount is not None and line.original_amount > 0)
            if line.amount == 0 and not zero_foreign_leg and not (imported_inventory and line.quantity is not None):
                raise AccountingError("On-balance amounts must be positive")
            total += line.amount if line.side == "debit" else -line.amount
    if has_on_balance and total != 0:
        raise AccountingError("Debits and credits do not balance")
    if not (fx_bank_settlement or foreign_shipment or foreign_service_sale or foreign_service_reversal) and any(
        line.side == "debit" and line.dimensions.get("settlement_document", "").startswith("sales:document:")
        for line in data.lines
    ):
        from modules.accounting.return_credit_bank import check_original_invoice_refund

        await check_original_invoice_refund(session, org_id, data, accounts)
    return accounts, policy


async def preview_posting(session, org_id, data: PostingInput, *, inventory_purchase=False, return_credit_payout=False,
                          supplier_claim_refund=False, historical_opening=False):
    """An identical retry remains previewable even after posting/period close."""
    _validate_period_expense_reversal(data)
    _validate_supplier_claim(data, supplier_claim_refund=supplier_claim_refund)
    _validate_customer_return_source(data, org_id, customer_return=False)
    await reject_correction_receipt_source(session, org_id, data.source)
    existing = await session.scalar(select(Entry).where(
        Entry.organization_id == org_id, Entry.source == data.source,
        Entry.source_version == data.source_version, Entry.operation == data.operation,
    ))
    if existing is not None:
        if existing.digest != digest(data):
            raise AccountingError("Idempotency key reused with different content")
        return await accounts_on(session, org_id, data.posting_date), await session.get(Policy, existing.policy_id)
    return await validate_posting(session, org_id, data, inventory_purchase=inventory_purchase,
                                  return_credit_payout=return_credit_payout, supplier_claim_refund=supplier_claim_refund,
                                  historical_opening=historical_opening)


def validate_service_reversal(data, authorized):
    prefix = "sales:service-performance-reversal:"
    rules = {"customer-service-reversal-v1", FOREIGN_SERVICE_REVERSAL_RULE}
    claimed = (data.operation == "customer_service_reversal" or data.rule_version in rules
               or data.source.strip().casefold().startswith(prefix))
    if claimed != authorized or (claimed and (
            data.operation != "customer_service_reversal" or data.rule_version not in rules
            or not data.source.startswith(prefix) or not data.correction_of or data.opening
            or data.source_version != 1)):
        raise AccountingError("Сторно услуги требует отдельной операции по исходному акту")


def _validate_onec_sale_posting(data, verified):
    rules = {"onec_sale_import": "onec-sale-v1:", "onec_sale_reversal": "onec-sale-reversal-v1:"}
    is_onec = (data.operation in rules or data.source.casefold().startswith("1c:sale-cost:")
               or data.rule_version.startswith(tuple(rules.values())))
    if is_onec != verified or (verified and (
        data.operation not in rules or not data.source.startswith("1c:sale-cost:")
        or not data.rule_version.startswith(rules[data.operation]) or data.opening
        or bool(data.correction_of) != (data.operation == "onec_sale_reversal")
    )):
        raise AccountingError("Проведение реализации 1С требует сверенного окончательного расчёта.")


async def post(session, org_id, data: PostingInput, actor, event_bus=None, *, inventory_purchase=False, inventory_issue=False, inventory_sale=False,
               financial_transfer=False, late_cost=False, production_overhead=False, production_correction=False,
               production_output_transfer=False, production_output_correction=False, production_labor_import=False,
               payroll_accrual_import=False,
               payroll_statutory_import=False,
               fixed_asset_depreciation=False, repair_accounting=False, customer_return=False,
               fx_revaluation=False, settlement_offset=False, stock_opening=False, return_credit_payout=False,
               fx_bank_settlement=False, foreign_shipment=False, period_expense_reversal=False,
               supplier_claim_refund=False, period_expense_allocation=False, pool_expense_reversal=False,
               customer_service_sale=False, customer_service_reversal=False, foreign_service_sale=False,
               onec_sale_import=False, historical_opening=False):
    _validate_onec_sale_posting(data, onec_sale_import)
    validate_service_reversal(data, customer_service_reversal)
    _validate_period_expense_reversal(data, period_expense_reversal=period_expense_reversal)
    _validate_supplier_claim(data, period_expense_reversal=period_expense_reversal, supplier_claim_refund=supplier_claim_refund,
                             period_expense_allocation=period_expense_allocation, pool_expense_reversal=pool_expense_reversal)
    _validate_customer_return_source(data, org_id, customer_return=customer_return)
    org = await lock_organization(session, org_id)
    if data.source.casefold().startswith("1c:sale:"):
        from modules.accounting.onec_sale_cost import reject_legacy_post

        await reject_legacy_post(session, org_id, data.source)
    await reject_correction_receipt_source(session, org_id, data.source)
    existing = await session.scalar(select(Entry).where(
        Entry.organization_id == org_id, Entry.source == data.source,
        Entry.source_version == data.source_version, Entry.operation == data.operation,
    ))
    checksum = digest(data)
    if existing:
        if existing.digest != checksum:
            raise AccountingError("Idempotency key reused with different content")
        return existing
    accounts, _ = await validate_posting(session, org_id, data, inventory_purchase=inventory_purchase, inventory_issue=inventory_issue,
                                        inventory_sale=inventory_sale, financial_transfer=financial_transfer, late_cost=late_cost,
                                        production_overhead=production_overhead, production_correction=production_correction,
                                        production_output_transfer=production_output_transfer,
                                        production_output_correction=production_output_correction,
                                        production_labor_import=production_labor_import,
                                        payroll_accrual_import=payroll_accrual_import,
                                        payroll_statutory_import=payroll_statutory_import,
                                        fixed_asset_depreciation=fixed_asset_depreciation,
                                        repair_accounting=repair_accounting, customer_return=customer_return,
                                        fx_revaluation=fx_revaluation,
                                        settlement_offset=settlement_offset, stock_opening=stock_opening,
                                        return_credit_payout=return_credit_payout, fx_bank_settlement=fx_bank_settlement,
                                        foreign_shipment=foreign_shipment, period_expense_reversal=period_expense_reversal,
                                        supplier_claim_refund=supplier_claim_refund, period_expense_allocation=period_expense_allocation,
                                        pool_expense_reversal=pool_expense_reversal, customer_service_sale=customer_service_sale,
                                        customer_service_reversal=customer_service_reversal,
                                        foreign_service_sale=foreign_service_sale, onec_sale_import=onec_sale_import,
                                        historical_opening=historical_opening)
    period = await period_for(session, org_id, data.posting_date.strftime("%Y-%m"))
    entry = Entry(**data.model_dump(exclude={"lines"}), organization_id=org_id,
                  digest=checksum, actor=actor)
    session.add(entry)
    await session.flush()
    for item in data.lines:
        account = accounts[item.account]
        session.add(Line(
            **item.model_dump(exclude={"account"}), entry_id=entry.id, account_id=account.id,
            account_code=account.code, account_title=account.title,
            category=account.category, cash=account.cash,
        ))
    affected = (await session.scalars(select(Period).where(
        Period.organization_id == org_id, Period.month >= period.month,
    ).execution_options(populate_existing=True))).all()
    for affected_period in affected:
        affected_period.generation += 1
        affected_period.evidence = {}
    org.generation += 1
    audit(session, org_id, actor, "posted", {"entry_id": entry.id, "digest": checksum})
    if event_bus is not None:
        event_bus.emit(session, "accounting.entry.posted", {
            "organization_id": org_id, "entry_id": entry.id, "digest": checksum,
            "source": data.source, "source_version": data.source_version,
        })
    await session.flush()
    return entry


async def validate_close_period(session, org_id, month, data):
    await lock_organization(session, org_id)
    period = await period_for(session, org_id, month)
    if period.closed:
        raise AccountingError("Period already closed")
    if period.generation != data.expected_generation:
        raise AccountingError("Data changed after review; repeat closing checks")
    if set(data.evidence) != set(CLOSE_STEPS) or any(
        not isinstance(v, str) or not v.strip() or len(v) > 1000 for v in data.evidence.values()
    ):
        raise AccountingError(f"Evidence required for every closing step: {CLOSE_STEPS}")
    applicable, controls = await validate_close_sources(session, org_id, month)
    return period, applicable, controls


def _physical_shipment_blocker(org_id, source_key, month, version):
    return ClosingSourceBlocked(
        "Unposted primary documents prevent closing",
        f"Не проведена отгрузка за {month}. Откройте её, чтобы проверить причину.",
        source_document={"kind": "physical_shipment", "source_key": source_key, "version": version,
                         "month": month,
                         "detail_path": f"/accounting/organizations/{org_id}/shipments/{source_key}/source-valuation"},
    )


async def validate_close_sources(session, org_id, month, *, first_reviewed_month=None, plan_monthly_fx=False,
                                 historical_onec=False):
    """Return the applicable policies and validated month controls under the organization lock."""
    from modules.accounting.onec_ledger_replay import OPERATION

    period_start = date.fromisoformat(month + "-01")
    period_end = period_start.replace(day=monthrange(period_start.year, period_start.month)[1])
    if not historical_onec:
        first_replayed = await session.scalar(select(Entry.posting_date).where(
            Entry.organization_id == org_id, Entry.operation == OPERATION,
            Entry.posting_date <= period_end,
        ).order_by(Entry.posting_date).limit(1))
        if first_replayed is not None:
            raise ClosingSourceBlocked(
                "Imported closing operations require source certification",
                "ERP должна сверить уже выполненные операции закрытия 1С. Повторный расчёт остановлен.",
                blocking_month=first_replayed.strftime("%Y-%m"),
            )
    pending = (await session.execute(select(Inbox.id, Inbox.event_key, Inbox.month).where(
        Inbox.organization_id == org_id, Inbox.month <= month, Inbox.entry_id.is_(None),
    ).order_by(Inbox.month, Inbox.id).limit(1))).one_or_none()
    if pending is not None:
        raise ClosingSourceBlocked(
            "Unposted source documents prevent closing",
            f"В очереди «Не проведено» осталась запись № {pending.id} за {pending.month}.",
            source_document={
                "kind": "accounting_inbox", "id": pending.id, "event_key": pending.event_key,
                "month": pending.month,
                "detail_path": f"/accounting/organizations/{org_id}/inbox?inbox_id={pending.id}",
            },
            blocking_month=pending.month,
        )
    primary = (await session.execute(select(SourceControl.source, SourceControl.version, SourceControl.month).where(
        SourceControl.organization_id == org_id, SourceControl.month <= month,
        SourceControl.entry_id.is_(None),
    ).order_by(SourceControl.month, SourceControl.id).limit(1))).one_or_none()
    if primary is not None:
        from modules.accounting.onec_sale_cost import PREFIX, Correction, observed_sale

        if primary.source.startswith(PREFIX):
            sale = await observed_sale(session, org_id, primary.source)
            if sale is None:
                raise AccountingError("У реализации 1С отсутствует исходный документ для сверки.")
            document_kind = "Исправление реализации" if isinstance(sale, Correction) else "Реализация"
            raise ClosingSourceBlocked(
                "Pending 1C sale costing prevents closing",
                f"{document_kind} 1С № {sale.number} за {primary.month}: себестоимость ещё не подтверждена. "
                "Валовая прибыль и маржа пока не определены.",
                source_document={"kind": "onec_sale_cost", "source_key": primary.source, "month": primary.month,
                                 "version": primary.version, "number": sale.number, "document_kind": document_kind},
                blocking_month=primary.month,
            )
        prefix, _, number = primary.source.rpartition(":")
        if (prefix in {"procurement:additional-expense", "procurement:receipt"}
                and 0 < len(number) <= 10 and number.isascii() and number.isdecimal()
                and number[0] != "0" and int(number) <= 2_147_483_647):
            if prefix == "procurement:receipt":
                raise ClosingSourceBlocked("Unposted primary documents prevent closing",
                    f"Не проведено поступление № {number} за {primary.month}.",
                    source_document={"kind": "procurement_receipt", "id": int(number), "version": primary.version,
                                     "month": primary.month,
                                     "detail_path": (
                                         f"/accounting/organizations/{org_id}/receipts/{number}/source"
                                         f"?expected_version={primary.version}"
                                     )})
            raise ClosingSourceBlocked("Unposted primary documents prevent closing",
                f"Не проведён дополнительный расход № {number} за {primary.month}.",
                source_document={"kind": "additional_expense", "id": int(number), "version": primary.version,
                                 "month": primary.month,
                                 "detail_path": f"/procurement/organizations/{org_id}/additional-expenses/{number}"})
        shipment_prefix = f"wms:physical-shipment:{org_id}:"
        if primary.source.startswith(shipment_prefix):
            source_key = primary.source.removeprefix(shipment_prefix)
            try:
                canonical_key = str(UUID(source_key))
            except ValueError:
                canonical_key = None
            if source_key == canonical_key:
                raise _physical_shipment_blocker(org_id, source_key, primary.month, primary.version)
        raise ClosingSourceBlocked("Unposted primary documents prevent closing",
                                   "Проведите первичные документы в разделе «Не проведено».")
    period_start = date.fromisoformat(month + "-01")
    month_end = date(period_start.year, period_start.month,
                     monthrange(period_start.year, period_start.month)[1])
    manual_draft = (await session.execute(select(
        ManualDocument.id, ManualDocument.version, ManualDocument.posting_date,
    ).where(
        ManualDocument.organization_id == org_id,
        ManualDocument.posting_date <= month_end,
        ManualDocument.entry_id.is_(None),
        ~select(ManualDocumentVoid.id).where(ManualDocumentVoid.document_id == ManualDocument.id).exists(),
    ).order_by(ManualDocument.posting_date, ManualDocument.id).limit(1))).one_or_none()
    if manual_draft is not None:
        number = f"БС-{manual_draft.id}"
        raise ClosingSourceBlocked(
            "Unposted manual accounting documents prevent closing",
            f"Проведите или аннулируйте бухгалтерскую справку {number}.",
            source_document={
                "kind": "manual_document", "id": manual_draft.id, "version": manual_draft.version,
                "number": number, "month": manual_draft.posting_date.strftime("%Y-%m"),
                "detail_path": (f"/accounting/organizations/{org_id}/manual-documents/{manual_draft.id}"
                                f"?expected_version={manual_draft.version}"),
            },
        )
    from modules.accounting.production_cost_posting import validate_overhead_for_close
    from modules.accounting.production_output_transfer import validate_output_transfers_for_close

    await validate_overhead_for_close(session, org_id, month)
    await validate_output_transfers_for_close(session, org_id, month)
    from modules.accounting.closing_controls import first_unregistered_physical_shipment
    from modules.accounting.closing_controls import snapshot as closing_snapshot

    unregistered = await first_unregistered_physical_shipment(session, org_id, month_end)
    if unregistered is not None:
        raise _physical_shipment_blocker(org_id, unregistered.source_key,
                                         unregistered.operation_date.isoformat()[:7], 1)

    # A posting without its immutable source-bound calculation receipt is an
    # unprocessed source document, not merely a provisional cost.  Keep
    # provisional-but-receipted production visible in reports, while refusing
    # to close a month whose package cannot be reconstructed.
    controls = await closing_snapshot(session, org_id, month)
    bank_blocker = next((item for item in controls["blockers"] if item["code"] == "unposted_bank_imports"), None)
    if bank_blocker:
        raise ClosingSourceBlocked(
            "Unposted imported bank transactions prevent closing",
            f"Загруженные банковские строки без проводки к закрытию {month}: {bank_blocker['count']}.",
            source_document={
                "kind": "bank_import", "month": month, "count": bank_blocker["count"],
                "detail_path": (
                    f"/accounting/organizations/{org_id}/bank-import/candidates"
                    f"?pending_through={month_end.isoformat()}"
                ),
            },
        )
    payout_blocker = next((item for item in controls["blockers"] if item["code"] == "unpaid_approved_returns"), None)
    if payout_blocker:
        raise ClosingSourceBlocked(
            "Approved customer payouts are still unpaid", payout_blocker["message"],
            source_document=payout_blocker["source_document"],
        )
    fx_blocker = next((item for item in controls["blockers"] if item["code"] == "fx_valuation_required"), None)
    # Historical close has already matched the imported FX operations to the verified 1C book.
    if fx_blocker and not (plan_monthly_fx or historical_onec):
        raise ClosingSourceBlocked("Current month-end FX valuation is required", fx_blocker["message"])
    payroll = controls["payroll"]
    receipt_gaps = [item for item in controls["review_items"] if item["code"] in {
        "production_cost_receipt_gap", "inventory_late_cost_receipt_gap",
        "payroll_accrual_receipt_gap", "payroll_statutory_receipt_gap",
    }]
    if receipt_gaps:
        raise AccountingError("Unverified accounting receipts prevent closing: "
                              + "; ".join(item["message"] for item in receipt_gaps))
    if payroll["source_missing"]:
        raise AccountingError("Known payroll source is missing")
    if payroll["coverage_incomplete"]:
        raise AccountingError("Known payroll binding coverage is incomplete")
    if payroll["statutory_source_missing"]:
        raise AccountingError("Payroll deductions and contributions source is missing")
    if payroll["statutory_source_conflict"]:
        raise AccountingError("Payroll statutory zero statement conflicts with imported amounts")
    if payroll["statutory_coverage_incomplete"]:
        raise AccountingError("Payroll statutory source does not cover all mapped gross accruals")
    if payroll["population_review_required"]:
        from modules.accounting.payroll_population import verify_for_close

        await verify_for_close(session, org_id, month)
    if payroll["zero_activity_file_ids"] and not payroll["source_conflict"]:
        from modules.accounting.payroll_evidence_files import file_for

        for file_id in payroll["zero_activity_file_ids"]:
            await file_for(session, org_id, file_id, kind="payroll_zero_activity", month=month)
    if payroll["individual_zero_file_ids"]:
        from modules.accounting.payroll_evidence_files import file_for

        for file_id in payroll["individual_zero_file_ids"]:
            await file_for(session, org_id, file_id, kind="payroll_zero_individual", month=month)
    if payroll["statutory_zero_file_ids"]:
        from modules.accounting.payroll_evidence_files import file_for

        for file_id in payroll["statutory_zero_file_ids"]:
            await file_for(session, org_id, file_id, kind="payroll_statutory_zero", month=month)
    if payroll["statutory_person_zero_file_ids"]:
        from modules.accounting.payroll_evidence_files import file_for

        for file_id in payroll["statutory_person_zero_file_ids"]:
            await file_for(session, org_id, file_id, kind="payroll_stat_zero_person", month=month)
    earlier_open = await session.scalar(select(Period.month).where(
        Period.organization_id == org_id,
        Period.month < (first_reviewed_month or month), Period.closed.is_(False),
    ).order_by(Period.month).limit(1))
    if earlier_open:
        raise ClosingSourceBlocked("Close earlier periods first", f"Сначала закройте месяц {earlier_open}.",
                                   blocking_month=earlier_open)
    first = date.fromisoformat(month + "-01")
    last = first.replace(day=monthrange(first.year, first.month)[1])
    policies = (await session.scalars(select(Policy).where(
        Policy.organization_id == org_id,
        Policy.effective_from <= last,
    ).order_by(Policy.effective_from.desc()))).all()
    at_start = next((policy for policy in policies if policy.effective_from <= first), None)
    applicable = [policy for policy in policies if policy.effective_from > first]
    if at_start is not None:
        applicable.append(at_start)
    if at_start is None or any(not policy.normative_verified for policy in applicable):
        raise AccountingError("Normative basis must be verified before final closing")
    return applicable, controls


async def close_period(session, org_id, month, data, actor, *, financial_transfer=False):
    period, policies, _ = await validate_close_period(session, org_id, month, data)
    if not financial_transfer and any(policy.financial_closing is not None for policy in policies):
        raise AccountingError("Configured financial transfers require dedicated closing confirmation")
    period.closed = True
    # Preserve the reviewed operand for the SQL equality check on manual close.
    # Financial transfers have their own receipt-bound generation arithmetic.
    period.closed_generation = period.generation if financial_transfer else data.expected_generation
    period.evidence = data.evidence
    audit(session, org_id, actor, "period_closed", {
        "month": month, "generation": period.generation, "evidence": data.evidence,
    })
    await session.flush()
    return period


async def reopen_period(session, org_id, month, reason, actor):
    from modules.accounting.reopening_checks import reopening_checks

    async with reopening_checks(session):
        return await _reopen_period(session, org_id, month, reason, actor)


async def _reopen_period(session, org_id, month, reason, actor):
    await lock_organization(session, org_id)
    from modules.accounting.onec_ledger_close import require_reopening_supported

    await require_reopening_supported(session, org_id, month)
    active = await session.scalar(select(FinancialCloseReceipt.id).outerjoin(FinancialReopenItem,
        FinancialReopenItem.close_receipt_id == FinancialCloseReceipt.id).where(
        FinancialCloseReceipt.organization_id == org_id, FinancialCloseReceipt.month >= month,
        FinancialReopenItem.id.is_(None)).limit(1))
    if active is not None:
        raise AccountingError("Technical financial transfers require the dedicated reopening command")
    periods = (await session.scalars(select(Period).where(
        Period.organization_id == org_id, Period.month >= month
    ))).all()
    for period in periods:
        period.closed = False
        period.closed_generation = None
        period.evidence = {}
    audit(session, org_id, actor, "periods_reopened", {
        "from_month": month, "reason": reason, "months": [p.month for p in periods],
    })


async def receive(session, org_id, event_key, month, payload):
    """Durable review queue, never autonomous posting on the accounting pilot."""
    await lock_organization(session, org_id)
    current = await session.scalar(select(Inbox).where(
        Inbox.organization_id == org_id, Inbox.event_key == event_key,
    ))
    if current:
        if current.payload != payload or current.month != month:
            raise AccountingError("Source event identity conflict")
        return current
    row = Inbox(organization_id=org_id, event_key=event_key, month=month, payload=payload)
    try:
        data = PostingInput.model_validate(payload)
        if data.posting_date.strftime("%Y-%m") != month:
            raise AccountingError("Source month and posting date disagree")
        await validate_posting(session, org_id, data)
    except ValueError as exc:
        row.error = str(exc)[:1000]
    session.add(row)
    # A source arriving for a closed month invalidates finality until reviewed.
    await session.flush()
    return row


async def confirm_inbox(session, org_id, inbox_id, actor, event_bus=None):
    await lock_organization(session, org_id)
    row = await session.scalar(select(Inbox).where(
        Inbox.id == inbox_id, Inbox.organization_id == org_id,
    ))
    if row is None:
        raise AccountingError("Source document not found")
    data = PostingInput.model_validate(row.payload)
    if data.posting_date.strftime("%Y-%m") != row.month:
        raise AccountingError("Source month and posting date disagree")
    entry = await post(session, org_id, data, actor, event_bus)
    row.entry_id = entry.id
    row.error = None
    return entry
