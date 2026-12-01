"""Explicit scope, configuration and exact money; never Sheet import bodies."""

import re
from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BeforeValidator, Field, StringConstraints, model_validator

from modules.accounting.schemas import Input


def decimal_string(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,2})?", value
    ):
        raise ValueError("Use a nonnegative exact decimal string with at most two decimal places")
    whole, _, fraction = value.partition(".")
    return whole + "." + fraction.ljust(2, "0")


Amount = Annotated[str, BeforeValidator(decimal_string)]


def signed_decimal_string(value):
    if isinstance(value, str) and value.startswith("-"):
        amount = decimal_string(value[1:])
        if amount == "0.00":
            raise ValueError("Use 0.00 for zero")
        return "-" + amount
    return decimal_string(value)


SignedAmount = Annotated[str, BeforeValidator(signed_decimal_string)]
Id = Annotated[int, Field(gt=0, strict=True)]
Code = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
AnalysisBasis = Literal["cash", "accrual", "bdr", "bdds"]
BudgetBasis = AnalysisBasis | Literal["limit"]


class Command(Input):
    request_key: UUID
    expected_revision: int = Field(ge=0, strict=True)
    evidence: str = Field(min_length=1, max_length=1000)


class CatalogCommand(Command):
    action: Literal[
        "template", "income_template", "cashflow_template", "create_group", "create_article", "archive_group", "archive_article"
    ]
    code: Code | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    group_id: Id | None = None
    target_id: Id | None = None

    @model_validator(mode="after")
    def fields_for_action(self):
        expected = {
            "template": set(),
            "income_template": set(),
            "cashflow_template": set(),
            "create_group": {"code", "title"},
            "create_article": {"code", "title", "group_id"},
            "archive_group": {"target_id"},
            "archive_article": {"target_id"},
        }[self.action]
        actual = {
            k for k in ("code", "title", "group_id", "target_id") if getattr(self, k) is not None
        }
        if actual != expected:
            raise ValueError("Fields do not match catalog action")
        return self


class BudgetLine(Input):
    article_id: Id
    months: list[Amount | None] = Field(min_length=12, max_length=12)


class CashflowBudgetLine(BudgetLine):
    months: list[SignedAmount | None] = Field(min_length=12, max_length=12)


class BudgetCommand(Command):
    year: int = Field(ge=2000, le=2100, strict=True)
    currency: Literal["BYN"]
    basis: BudgetBasis
    expected_catalog_revision: int = Field(ge=0, strict=True)
    lines: list[BudgetLine | CashflowBudgetLine] = Field(min_length=1, max_length=300)

    @model_validator(mode="after")
    def distinct_articles(self):
        if len({v.article_id for v in self.lines}) != len(self.lines):
            raise ValueError("Duplicate article")
        if self.basis != "bdds" and any(
            cell is not None and cell.startswith("-") for row in self.lines for cell in row.months
        ):
            raise ValueError("Only the cash flow budget accepts negative amounts")
        self.lines.sort(key=lambda row: row.article_id)
        return self


class BudgetApprovalCommand(Input):
    """Approve one immutable budget version after a fresh readback."""

    request_key: UUID
    budget_id: Id
    expected_revision: int = Field(gt=0, strict=True)
    evidence: str = Field(min_length=1, max_length=1000)


ScenarioBasis = Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=250)]
ScenarioAmount = Annotated[Amount, Field(max_length=14)]


class ShipmentAssumption(Input):
    id: UUID
    kind: Literal["shipment"]
    accrual_date: date
    evidence: ScenarioBasis
    revenue: ScenarioAmount
    cost: ScenarioAmount


class ExpenseAssumption(Input):
    id: UUID
    kind: Literal["expense"]
    accrual_date: date
    evidence: ScenarioBasis
    amount: ScenarioAmount


class AccrualScenario(Input):
    period: str = Field(pattern=r"^(20[0-9]{2}|2100)-(0[1-9]|1[0-2]|Q[1-4])$")
    revision: Id | None = None
    baseline_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    assumptions: list[Annotated[ShipmentAssumption | ExpenseAssumption, Field(discriminator="kind")]] = Field(
        min_length=1, max_length=100,
    )

    @model_validator(mode="after")
    def distinct_assumptions(self):
        if len({row.id for row in self.assumptions}) != len(self.assumptions):
            raise ValueError("Duplicate accrual assumption")
        return self


class ProcurementReserve(Input):
    action: Literal["reserve"]
    request_key: UUID
    expected_revision: int = Field(ge=0, strict=True)
    expected_request_amount: Amount
    currency: Literal["BYN"]
    article_id: Id
    cash_on: date
    exception_reason: ScenarioBasis | None = None
    expected_available: SignedAmount | None = None

    @model_validator(mode="after")
    def complete_exception(self):
        if (self.exception_reason is None) != (self.expected_available is None):
            raise ValueError("An exception requires both the reason and the expected available amount")
        return self


class ProcurementRelease(Input):
    action: Literal["release"]
    request_key: UUID
    expected_revision: Id
    reason: ScenarioBasis


ProcurementReservationCommand = Annotated[ProcurementReserve | ProcurementRelease, Field(discriminator="action")]


class ExpenseAttributionPreview(Input):
    """Read the exact source/article basis before confirming a receipt."""

    source_line_id: Id
    article_id: Id
    effective_date: date


class ExpenseAttributionCommand(ExpenseAttributionPreview):
    request_key: UUID
    evidence: str = Field(min_length=1, max_length=1000)
    explanation: str = Field(min_length=1, max_length=1000)
    expected_basis_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
