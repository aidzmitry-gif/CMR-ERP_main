"""Strict, versioned inputs; all money crosses the boundary as decimal strings."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from core.services.gs1 import is_gln


def exact(value):
    if isinstance(value, (float, bool)) or value is None:
        raise ValueError("Use an exact decimal string, never float/null")
    try:
        result = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Invalid decimal") from exc
    if not result.is_finite():
        raise ValueError("Amount must be finite")
    return result


Money = Annotated[Decimal, BeforeValidator(exact), Field(ge=0, max_digits=20, decimal_places=2)]
StatutoryRate = Annotated[Decimal, BeforeValidator(exact), Field(ge=0, max_digits=24, decimal_places=12)]
Quantity = Annotated[Decimal, BeforeValidator(exact), Field(gt=0, max_digits=24, decimal_places=6)]
ACCOUNT_CODE_PATTERN = r"^[0-9]+(?:\.[0-9]+)*$"
Code = Annotated[str, Field(min_length=1, max_length=32, pattern=ACCOUNT_CODE_PATTERN)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class OrganizationInput(Input):
    name: str = Field(min_length=1, max_length=200)
    unp: str = Field(pattern=r"^\d{9}$")


class SellerProfileInput(Input):
    source_key: str = Field(min_length=1, max_length=160)
    expected_revision: int = Field(ge=0, strict=True)
    expected_installation_revision: int | None = Field(default=None, gt=0, strict=True)
    effective_from: date
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    address: str = Field(min_length=1, max_length=1000)
    postal_same_as_legal: bool | None = Field(default=None, strict=True)
    postal_address: str | None = Field(default=None, max_length=1000, strict=True)
    account: str = Field(min_length=1, max_length=100)
    bank: str = Field(min_length=1, max_length=500)
    bik: str = Field(min_length=1, max_length=100)
    director: str = Field(min_length=1, max_length=300)
    phone: str = Field(default="", max_length=100)
    email: str = Field(default="", max_length=200)
    full_legal_name: str | None = Field(default=None, min_length=1, max_length=250, strict=True)
    short_legal_name: str | None = Field(default=None, min_length=1, max_length=150, strict=True)
    head_position: str | None = Field(default=None, max_length=100, strict=True)
    authority_basis: str | None = Field(default=None, max_length=250, strict=True)
    account_purpose: str | None = Field(default=None, max_length=100, strict=True)
    edi_gln: str | None = Field(default=None, strict=True)
    evidence: str = Field(min_length=1, max_length=2000)
    confirmed: bool = Field(strict=True)

    @field_validator("edi_gln")
    @classmethod
    def valid_edi_gln(cls, value):
        if value is not None and not is_gln(value):
            raise ValueError("GLN должен содержать 13 цифр и корректную контрольную цифру")
        return value

    @model_validator(mode="after")
    def installation_revision_if_supplied(self):
        if ("expected_installation_revision" in self.model_fields_set
                and self.expected_installation_revision is None):
            raise ValueError("Installation revision must be a positive integer when supplied")
        return self

    @model_validator(mode="after")
    def postal_address_selection(self):
        selected = "postal_same_as_legal" in self.model_fields_set
        if not selected:
            if "postal_address" in self.model_fields_set:
                raise ValueError("Postal address requires an explicit address choice")
            return self
        if self.postal_same_as_legal is None:
            raise ValueError("Postal address choice must be a strict boolean")
        if self.postal_same_as_legal and self.postal_address:
            raise ValueError("Matching postal address cannot include a separate address")
        if not self.postal_same_as_legal and not self.postal_address:
            raise ValueError("Separate postal address is required")
        return self

    @model_validator(mode="after")
    def explicit_document_company_fields(self):
        company_fields = {"full_legal_name", "short_legal_name", "head_position",
                          "authority_basis", "account_purpose"}
        supplied = company_fields & self.model_fields_set
        if not supplied:
            return self
        if not {"full_legal_name", "short_legal_name"} <= supplied:
            raise ValueError("Both full and short legal names are required for document fields")
        if any(getattr(self, field) is None for field in supplied):
            raise ValueError("Document company fields cannot be null")
        return self


class CatalogAdoptionInput(Input):
    """Only accountant evidence and timing cross the boundary.

    The regulatory catalogue identity is intentionally never client supplied.
    """
    request_key: UUID
    effective_from: date
    evidence: str = Field(min_length=10, max_length=2000)


class SourceBindingInput(Input):
    source_type: Literal["wms_receipt", "logistics_import", "finance_bank_transaction"]
    source_id: int = Field(gt=0, strict=True)
    ownership: Literal["own", "customer"]
    evidence: str = Field(min_length=10, max_length=1000)


class BankAccountMappingInput(Input):
    provider: str = Field(min_length=1, max_length=100)
    external_account: str = Field(min_length=1, max_length=128)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    valid_from: date
    ledger_account_id: int = Field(gt=0, strict=True)
    dimensions: dict[str, str] = Field(default_factory=dict)
    evidence: str = Field(min_length=10, max_length=1000)

    @model_validator(mode="after")
    def validate_dimensions(self):
        if any(not key.strip() or not value.strip() or len(key) > 100 or len(value) > 200
               or "\x00" in key or "\x00" in value for key, value in self.dimensions.items()):
            raise ValueError("Bank account mapping analytics must be nonempty and bounded")
        return self


class BankAccountMappingCloseInput(Input):
    valid_to: date
    evidence: str = Field(min_length=10, max_length=1000)


class StatutoryRequirementInput(Input):
    request_key: UUID
    kind: Literal["form", "rate"]
    code: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=500)
    effective_from: date
    source_reference: str = Field(min_length=1, max_length=1000)
    evidence: str = Field(min_length=10, max_length=2000)
    form_version: str | None = Field(default=None, min_length=1, max_length=120)
    electronic_format_version: str | None = Field(default=None, min_length=1, max_length=120)
    rate_value: StatutoryRate | None = None
    rate_unit: str | None = Field(default=None, min_length=1, max_length=120)
    rate_basis: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def validate_kind_fields(self):
        if self.effective_from.day != 1:
            raise ValueError("Statutory requirements take effect on the first day of a period")
        for label, value in (("code", self.code), ("title", self.title),
                             ("source reference", self.source_reference), ("evidence", self.evidence)):
            if not value or not value.strip():
                raise ValueError(f"Statutory requirement {label} must be meaningful")
        form_fields = (self.form_version, self.electronic_format_version)
        rate_fields = (self.rate_value, self.rate_unit, self.rate_basis)
        if self.kind == "form":
            if (any(value is None or not value.strip() for value in form_fields)
                    or any(value is not None for value in rate_fields)):
                raise ValueError("A statutory form requires its versions and cannot carry rate fields")
        elif (any(value is not None for value in form_fields)
              or rate_fields[0] is None
              or any(value is None or not value.strip() for value in rate_fields[1:])):
            raise ValueError("A statutory rate requires value, unit and basis and cannot carry form fields")
        return self


class GrantInput(Input):
    subject: str = Field(min_length=1, max_length=200)
    role: Literal["reader", "accountant", "chief"]


class AccountInput(Input):
    code: Code
    title: str = Field(min_length=1, max_length=200)
    category: Literal["asset", "liability", "equity", "income", "expense", "off_balance"]
    valid_from: date
    required_dimensions: list[Literal[
        "counterparty", "contract", "settlement_document", "warehouse", "sku", "lot",
        "order", "employee", "asset", "department", "owner", "serial",
    ]] = Field(default_factory=list)
    currency_tracking: bool = False
    quantity_tracking: bool = False
    cash: bool = False
    normative_ref: str = Field(min_length=1, max_length=200)


class CurrencyRevaluationPolicyInput(Input):
    """Explicit account roles for a reviewed FX revaluation.

    No account or gain/loss direction is inferred from a chart-of-accounts
    number.  The organisation policy must name every role and its analytics.
    """
    monetary_accounts: list[Code] = Field(min_length=1, max_length=200)
    gain_account: Code
    loss_account: Code
    gain_dimensions: dict[str, str] = Field(default_factory=dict)
    loss_dimensions: dict[str, str] = Field(default_factory=dict)
    reference: str = Field(min_length=10, max_length=1000)
    settlement_allocation: Literal["proportional_carrying"] | None = None
    settlement_rate_date: Literal["posting_date"] | None = None
    customer_advance_account: Code | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_roles(self):
        roles = [*self.monetary_accounts, self.gain_account, self.loss_account]
        if self.customer_advance_account is not None:
            roles.append(self.customer_advance_account)
        if len(roles) != len(set(roles)):
            raise ValueError("Currency revaluation account roles must be distinct")
        for dimensions in (self.gain_dimensions, self.loss_dimensions):
            if any(not isinstance(key, str) or not key.strip() or len(key) > 100
                   or not isinstance(value, str) or not value.strip() or len(value) > 200
                   or "\x00" in key or "\x00" in value
                   for key, value in dimensions.items()):
                raise ValueError("Currency revaluation analytics must be nonempty and bounded")
        return self


class FinancialClosingInput(Input):
    monthly_accounts: list[Code] = Field(min_length=1, max_length=200)
    result_account: Code
    retained_earnings_account: Code
    year_end_month: int = Field(ge=1, le=12, strict=True)
    result_dimensions: dict[str, str]
    retained_dimensions: dict[str, str]
    opening_balance_treatment: Literal["include", "exclude"]
    reference: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def distinct_accounts(self):
        codes = [*self.monthly_accounts, self.result_account, self.retained_earnings_account]
        if len(codes) != len(set(codes)):
            raise ValueError("Closing account roles must be distinct and cannot repeat")
        for dimensions in (self.result_dimensions, self.retained_dimensions):
            if any(not k.strip() or not v.strip() or len(k) > 100 or len(v) > 200
                   or "\x00" in k or "\x00" in v for k, v in dimensions.items()):
                raise ValueError("Closing analytical identifiers must be nonempty and bounded")
        return self


class LateCostPolicyInput(Input):
    basis: Literal["quantity", "received_value"]
    rounding: Literal["largest_remainder_cent"]


class LateCostConversionInput(Input):
    """Exact source-document conversion required for a foreign late cost.

    The rate is evidence supplied by the accountant.  No provider, reserve or
    current-date lookup is implicit in this contract.
    """

    currency: str = Field(pattern=r"^[A-Z]{3}$")
    rate: Annotated[Decimal, BeforeValidator(exact), Field(gt=0, max_digits=24, decimal_places=12)]
    rate_scale: int = Field(gt=0, le=2147483647, strict=True)
    rate_date: date
    rate_source: str = Field(min_length=10, max_length=200)


class ProductionCostPolicyInput(Input):
    overhead_accounts: list[Code] = Field(min_length=1, max_length=200)
    wip_account: Code
    # No statutory account is inferred.  Until this is filled the production
    # output screen can only show a provisional cost basis.
    finished_goods_account: Code | None = None
    material_inventory_account: Code | None = None
    pool_dimensions: list[Literal['department']]
    order_dimension: Literal['order']
    rounding: Literal['largest_remainder_cent']
    reference: str = Field(min_length=10, max_length=1000)

    @model_validator(mode='after')
    def unique_roles(self):
        codes = [*self.overhead_accounts, self.wip_account]
        if self.finished_goods_account is not None:
            codes.append(self.finished_goods_account)
        if self.material_inventory_account is not None:
            codes.append(self.material_inventory_account)
        if len(codes) != len(set(codes)) or len(self.pool_dimensions) != len(set(self.pool_dimensions)):
            raise ValueError('Production cost accounts and pool dimensions must not repeat')
        return self


class ShipmentDocumentScenarioInput(Input):
    """One explicit TN/TTN scenario from the organisation's policy.

    The platform records the accountant's selected scenario only.  It does
    not infer applicability, a statutory form, numbering, signing, or an
    external exchange operator from the WMS act or a sales document.
    """

    kind: Literal["tn", "ttn"]
    exchange_mode: Literal["paper", "electronic"]
    form_version: str = Field(min_length=1, max_length=200)
    numbering_rule: str = Field(min_length=1, max_length=500)
    signing_rule: str = Field(min_length=1, max_length=500)
    exchange_rule: str = Field(min_length=1, max_length=1000)
    evidence: str = Field(min_length=10, max_length=2000)

    @model_validator(mode="after")
    def explicit_nonempty_evidence(self):
        values = (self.form_version, self.numbering_rule, self.signing_rule,
                  self.exchange_rule, self.evidence)
        if any("\x00" in value for value in values):
            raise ValueError("Shipment document policy text cannot contain null characters")
        return self


class ShipmentDocumentsPolicyInput(Input):
    scenarios: list[ShipmentDocumentScenarioInput] = Field(min_length=1, max_length=2)

    @model_validator(mode="after")
    def one_explicit_scenario_per_kind(self):
        kinds = [scenario.kind for scenario in self.scenarios]
        if len(kinds) != len(set(kinds)):
            raise ValueError("Shipment document policy cannot contain duplicate document kinds")
        return self


class LateCostPreviewInput(Input):
    expected_version: int = Field(gt=0, strict=True)
    policy_id: int = Field(gt=0, strict=True)
    posting_date: date
    capitalizable_amount_byn: Money
    excluded_amount_byn: Money
    classification_evidence: str = Field(min_length=10, max_length=1000)
    conversion: LateCostConversionInput | None = None


def selector_id(value):
    if int(value) > 2147483647:
        raise ValueError("Native selector ID is out of range")
    return value


SelectorId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,9}$"), AfterValidator(selector_id)]
PostingAccount = Annotated[str, Field(max_length=20, pattern=r"^[0-9]+(?:\.[0-9]+)*$")]


class PurchasePostingPolicyInput(Input):
    default_inventory_account: PostingAccount | None = None
    inventory_by_sku: dict[SelectorId, PostingAccount] = Field(default_factory=dict, max_length=300)
    inventory_by_category: dict[SelectorId, PostingAccount] = Field(default_factory=dict, max_length=300)
    default_settlement_account: PostingAccount | None = None
    settlement_by_supplier: dict[SelectorId, PostingAccount] = Field(default_factory=dict, max_length=300)
    vat_account: PostingAccount | None = None


BankOperationKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,49}$")]


class BankPostingRuleInput(Input):
    title: str = Field(min_length=1, max_length=100)
    direction: Literal["receipt", "payment"]
    settlement_account: PostingAccount
    cash_activity: Literal["operating", "investing", "financing"]


class BankPostingPolicyInput(Input):
    rules: dict[BankOperationKey, BankPostingRuleInput] = Field(min_length=1, max_length=100)


class SalesPostingPolicyInput(Input):
    buyer_account: PostingAccount
    revenue_account: PostingAccount
    vat_revenue_account: PostingAccount
    vat_payable_account: PostingAccount
    expense_account: PostingAccount
    return_credit_account: PostingAccount | None = Field(default=None, exclude_if=lambda value: value is None)

    def commercial_accounts(self) -> dict[str, str]:
        return self.model_dump(include={"buyer_account", "revenue_account", "vat_revenue_account", "vat_payable_account"})


class DocumentPostingPolicyInput(Input):
    purchase: PurchasePostingPolicyInput
    bank: BankPostingPolicyInput | None = None
    sales: SalesPostingPolicyInput | None = None
    auto_post_shipments: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    auto_post_additional_expenses: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    additional_expense_accounts: dict[SelectorId, PostingAccount] = Field(
        default_factory=dict, max_length=300, exclude_if=lambda value: not value,
    )
    trusted_fx_statement_mapping_ids: list[Annotated[int, Field(gt=0, strict=True)]] = Field(
        default_factory=list, max_length=30, exclude_if=lambda value: not value,
    )
    trusted_byn_statement_mapping_ids: list[Annotated[int, Field(gt=0, strict=True)]] = Field(
        default_factory=list, max_length=30, exclude_if=lambda value: not value,
    )


class PolicyInput(Input):
    effective_from: date
    reference: str = Field(min_length=1, max_length=200)
    inventory_method: Literal["fifo", "weighted_average", "specific"]
    allocation_basis: Literal["direct_cost", "labor_hours", "output_quantity"]
    depreciation_method: Literal["straight_line", "declining_balance", "production_units"]
    normative_reference: str = Field(min_length=1, max_length=200)
    normative_verified: bool = False
    financial_closing: FinancialClosingInput | None = None
    currency_revaluation: CurrencyRevaluationPolicyInput | None = None
    late_cost_allocation: LateCostPolicyInput | None = None
    production_costing: ProductionCostPolicyInput | None = None
    shipment_documents: ShipmentDocumentsPolicyInput | None = None
    document_posting: DocumentPostingPolicyInput | None = None


OPENING_RECORDED_VALUATION = "opening-balance-v2:recorded-ledger-value"


class LineInput(Input):
    account: Code
    side: Literal["debit", "credit"]
    amount: Money
    dimensions: dict[str, str] = Field(default_factory=dict)
    currency: str = Field(default="BYN", pattern=r"^[A-Z]{3}$")
    original_amount: Money | None = None
    rate: Quantity | None = None
    rate_scale: int | None = Field(default=None, gt=0, le=2147483647)
    rate_date: date | None = None
    rate_source: str | None = Field(default=None, max_length=200)
    quantity: Quantity | None = None
    cash_activity: Literal["operating", "investing", "financing", "internal"] | None = None

    @model_validator(mode="after")
    def fx_complete(self):
        if self.currency != "BYN" and self.rate_source == OPENING_RECORDED_VALUATION:
            if not self.original_amount or any(value is not None for value in (self.rate, self.rate_scale, self.rate_date)):
                raise ValueError("A recorded opening valuation requires a nonzero nominal and no exchange rate")
        elif self.currency != "BYN":
            if any(x is None for x in (self.original_amount, self.rate, self.rate_scale,
                                      self.rate_date, self.rate_source)) or not self.rate_source:
                raise ValueError("Foreign currency needs amount, rate, scale, date and source")
            # Round final cents once, independently of ambient Decimal precision.
            # Inputs are nonnegative; quotient/remainder implements half-up exactly.
            cents = Fraction(self.original_amount) * Fraction(self.rate) * 100 / self.rate_scale
            whole, remainder = divmod(cents.numerator, cents.denominator)
            converted_cents = whole + (2 * remainder >= cents.denominator)
            if converted_cents != Fraction(self.amount) * 100:
                raise ValueError("BYN amount does not match the documented exchange rate")
        elif any(x is not None for x in (self.original_amount, self.rate, self.rate_scale,
                                        self.rate_date, self.rate_source)):
            raise ValueError("BYN lines must not carry foreign-exchange metadata")
        if any(not k or not v.strip() or len(v) > 200 for k, v in self.dimensions.items()):
            raise ValueError("Analytical identifiers must be nonempty and bounded")
        return self


class PostingInput(Input):
    source: str = Field(min_length=1, max_length=160)
    source_version: int = Field(ge=1)
    operation: str = Field(min_length=1, max_length=60)
    document_date: date
    operation_date: date
    posting_date: date
    policy_id: int = Field(gt=0)
    rule_version: str = Field(min_length=1, max_length=100)
    explanation: str = Field(min_length=1, max_length=1000)
    lines: list[LineInput] = Field(min_length=1, max_length=1000)
    opening: bool = False
    correction_of: int | None = Field(default=None, gt=0)


class CloseInput(Input):
    expected_generation: int = Field(ge=0)
    evidence: dict[str, str]


class ReopenInput(Input):
    reason: str = Field(min_length=10, max_length=1000)


class FinancialCloseInput(CloseInput):
    request_key: UUID
    expected_basis_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_fx_valuation_digest: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None,
    )


    expected_late_cost_review_digest: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None,
    )


class FinancialMonthAutoCloseInput(Input):
    automatic_evidence: Literal[True]
    request_key: UUID
    expected_basis_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class FinancialQuarterCloseInput(Input):
    request_key: UUID
    expected_basis_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    month_evidence: dict[str, dict[str, str]] | None = Field(
        default=None, max_length=3, exclude_if=lambda value: value is None,
    )
    automatic_evidence: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    include_expense_plan_fact: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    late_cost_review_digests: dict[str, Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = Field(
        default_factory=dict, max_length=3, exclude_if=lambda value: not value,
    )

    @model_validator(mode="after")
    def validate_evidence_source(self):
        if self.automatic_evidence and (self.month_evidence is not None or self.late_cost_review_digests):
            raise ValueError("Для автоматического закрытия основания собирает сервер.")
        if not self.automatic_evidence and self.month_evidence is None:
            raise ValueError("Укажите основания проверок для ручного закрытия.")
        return self


class FinancialReopenInput(ReopenInput):
    request_key: UUID


class FinancialReopenConfirmInput(FinancialReopenInput):
    expected_basis_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class FxRateInput(Input):
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    rate: Annotated[Decimal, BeforeValidator(exact), Field(gt=0, max_digits=24, decimal_places=12)]
    rate_scale: int = Field(gt=0, le=2147483647, strict=True)
    rate_date: date
    rate_source: str = Field(min_length=10, max_length=200)


class FxRevaluationInput(Input):
    request_key: UUID
    policy_id: int = Field(gt=0, strict=True)
    posting_date: date
    expected_generation: int = Field(ge=0, strict=True)
    rates: list[FxRateInput] = Field(min_length=1, max_length=100)
    evidence: str = Field(min_length=10, max_length=2000)
    scope: Literal["noncash", "cash"] = "noncash"
    correction_reference: str | None = Field(
        default=None, min_length=5, max_length=200, exclude_if=lambda value: value is None,
    )


class FxRevaluationConfirmInput(FxRevaluationInput):
    basis_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class OpeningPostingInput(PostingInput):
    # Keep one balanced source posting intact when it includes many analytical rows.
    lines: list[LineInput] = Field(min_length=1, max_length=10_000)


class ImportInput(Input):
    batch: str = Field(min_length=1, max_length=120)
    request_key: UUID
    protocol_version: Literal["opening-balance-v1", "opening-balance-v2"]
    source_system: str = Field(min_length=1, max_length=80)
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    cutover_date: date
    evidence: str = Field(min_length=10, max_length=2000)
    expected_entry_count: int = Field(gt=0, le=500, strict=True)
    # A single opening receipt covers the entire cutover.
    expected_line_count: int = Field(gt=0, le=10_000, strict=True)
    expected_debit_byn: Money
    expected_credit_byn: Money
    expected_off_balance_debit_byn: Money | None = Field(default=None, exclude_if=lambda value: value is None)
    expected_off_balance_credit_byn: Money | None = Field(default=None, exclude_if=lambda value: value is None)
    entries: list[OpeningPostingInput] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def validate_control_totals(self):
        if self.expected_entry_count != len(self.entries):
            raise ValueError("Opening import entry count does not match the package")
        keys = {(entry.source, entry.source_version, entry.operation) for entry in self.entries}
        if len(keys) != len(self.entries):
            raise ValueError("Opening import entries must have distinct posting identities")
        line_count = sum(len(entry.lines) for entry in self.entries)
        if self.expected_line_count != line_count:
            raise ValueError("Opening import line count does not match the package")
        dates = {entry.posting_date for entry in self.entries}
        if dates != {self.cutover_date} or self.cutover_date.day != 1:
            raise ValueError("Opening import entries must share a first-of-month cutover date")
        if any(not entry.opening or entry.correction_of is not None for entry in self.entries):
            raise ValueError("Opening import accepts opening entries only")
        debit = sum((line.amount for entry in self.entries for line in entry.lines if line.side == "debit"), Decimal("0"))
        credit = sum((line.amount for entry in self.entries for line in entry.lines if line.side == "credit"), Decimal("0"))
        off_debit, off_credit = self.expected_off_balance_debit_byn, self.expected_off_balance_credit_byn
        if self.protocol_version == "opening-balance-v2":
            if off_debit is None or off_credit is None:
                raise ValueError("Opening import v2 requires separate off-balance control totals")
        else:
            if off_debit is not None or off_credit is not None:
                raise ValueError("Separate off-balance totals require opening import v2")
            if any(len(entry.lines) > 1000 for entry in self.entries):
                raise ValueError("Opening import v1 allows up to 1000 lines per entry")
        if debit != self.expected_debit_byn + (off_debit or 0) or credit != self.expected_credit_byn + (off_credit or 0):
            raise ValueError("Opening import control totals do not match the package")
        if self.expected_debit_byn != self.expected_credit_byn:
            raise ValueError("Opening import control totals must balance")
        return self


class ReconciliationInput(Input):
    # Preserve original file bytes (including BOM/newlines) for evidence hashes.
    left_base64: str = Field(min_length=1, max_length=2_800_000)
    right_base64: str = Field(min_length=1, max_length=2_800_000)


class ReconciliationConfirmInput(ReconciliationInput):
    """Accept an exact, eligible OSV pair as accountant evidence."""

    request_key: UUID
    evidence: str = Field(min_length=10, max_length=2000)


class ReconciliationIssueInput(ReconciliationInput):
    """Persist a non-eligible comparison as a work queue, never as acceptance."""

    request_key: UUID
    responsible: str = Field(min_length=1, max_length=200)
    evidence: str = Field(min_length=10, max_length=2000)


class InventoryLotQuery(Input):
    policy_id: int = Field(gt=0)
    posting_date: date
    account: Code
    warehouse: str = Field(min_length=1, max_length=200)
    sku: str = Field(min_length=1, max_length=200)
    search: str = Field(default="", max_length=200)


class InventoryIssuePreviewInput(Input):
    policy_id: int = Field(gt=0)
    posting_date: date
    account: Code
    warehouse: str = Field(min_length=1, max_length=200)
    sku: str = Field(min_length=1, max_length=200)
    # Specific costing requires a lot; FIFO/weighted average may value the
    # selected warehouse/SKU across all explicit lots.
    lot: str = Field(default="", max_length=200)
    quantity: Quantity


class InventoryWarehouseIdentity(Input):
    """Directory identity saved with a new accountant-entered stock document."""

    id: int = Field(gt=0, le=2147483647, strict=True)
    name: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=255)


class InventorySkuIdentity(Input):
    """Golden-record identity and historical description of one SKU."""

    id: int = Field(gt=0, le=2147483647, strict=True)
    code: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=255)
    unit: str = Field(min_length=1, max_length=16)


class InventoryIssueDocument(InventoryIssuePreviewInput):
    source: str = Field(min_length=1, max_length=160)
    source_version: int = Field(ge=1)
    document_date: date
    operation_date: date
    expense_account: Code
    expense_dimensions: dict[str, str] = Field(default_factory=dict)
    explanation: str = Field(min_length=1, max_length=1000)
    warehouse_identity: InventoryWarehouseIdentity | None = None
    sku_identity: InventorySkuIdentity | None = None


class InventoryIssueConfirm(InventoryIssueDocument):
    basis_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class SpecificZeroValueIssueDocument(InventoryIssueDocument):
    """One entryless disposal of a verified zero-cost production-output layer."""

    source_entry_id: int = Field(gt=0, strict=True)
    source_line_id: int = Field(gt=0, strict=True)
