"""Item cost that can be attributed to an exact line of a finalized 1C sale."""
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BeforeValidator, Field, field_validator

from modules.accounting import service
from modules.accounting.schemas import Input, Money, Quantity, exact

NonnegativeQuantity = Annotated[Decimal, BeforeValidator(exact), Field(ge=0, max_digits=24, decimal_places=6)]


class ItemKey(Input):
    product: UUID
    warehouse: UUID
    variant: UUID
    purpose: UUID
    serial: UUID

    @field_validator("product", "warehouse")
    @classmethod
    def require_id(cls, value):
        if not value.int:
            raise ValueError("Нужна точная ссылка на товар и склад 1С.")
        return value

    def group(self):
        return self.product, self.warehouse, self.variant, self.purpose, self.serial


class GoodsLine(ItemKey):
    line: int = Field(gt=0)
    item_id: UUID
    sku: str = Field(min_length=1, max_length=160)
    quantity: Quantity
    revenue: Money

    def summary(self):
        return {"line": self.line, "item_id": str(self.item_id), "sku": self.sku}


class RegisterMovement(ItemKey):
    document: UUID
    line: int = Field(gt=0)
    quantity: NonnegativeQuantity
    revenue: Money
    amount: Money
    calculated: bool
    incomplete: Literal[False]


class ZeroIssue(ItemKey):
    document: UUID
    line: int = Field(gt=0)
    quantity: Quantity
    amount: Money
    direction: Literal["issue"]
    incomplete: Literal[False]


class ItemBasis(Input):
    document: UUID
    organization: UUID
    day: date
    sales_movements: list[RegisterMovement] = Field(min_length=1, max_length=1000)
    zero_issues: list[ZeroIssue] = Field(default_factory=list, max_length=1000)

    @field_validator("sales_movements", "zero_issues")
    @classmethod
    def order_lines(cls, rows):
        return sorted(rows, key=lambda row: row.line)

    def project(self, goods, movements, zero_posting_count):
        goods_by_group, register_by_group, issues_by_group = defaultdict(list), defaultdict(list), defaultdict(list)
        for row in goods:
            goods_by_group[row.group()].append(row)
        for movement in self.sales_movements:
            register_by_group[movement.group()].append(movement)
        for issue in self.zero_issues:
            issues_by_group[issue.group()].append(issue)

        calculated = {row.line: row.amount for row in self.sales_movements if row.calculated}
        if (len({row.line for row in self.sales_movements}) != len(self.sales_movements)
                or len({row.line for row in self.zero_issues}) != len(self.zero_issues)
                or any(row.document != self.document for row in [*self.sales_movements, *self.zero_issues])
                or calculated != {row.line: row.amount for row in movements}
                or any(row.amount and not row.calculated for row in self.sales_movements)
                or register_by_group.keys() != goods_by_group.keys()
                or issues_by_group.keys() - goods_by_group.keys()):
            raise service.AccountingError("Товарные движения 1С расходятся с расчётом реализации.")

        zero_groups = sum(not any(row.amount for row in rows) for rows in register_by_group.values())
        result = []
        for group, rows in goods_by_group.items():
            register = register_by_group[group]
            issues = issues_by_group[group]
            quantity = sum(row.quantity for row in rows)
            revenue = sum(row.revenue for row in rows)
            cost = sum((row.amount for row in register), Decimal(0))
            if (sum(row.quantity for row in register) != quantity
                    or sum(row.revenue for row in register) != revenue
                    or (issues and (cost or any(issue.amount for issue in issues)
                                    or sum(issue.quantity for issue in issues) != quantity))):
                raise service.AccountingError("Количество, выручка или выдача по товарным строкам 1С расходятся.")

            if len(rows) > 1:
                state = "shared_group"
            else:
                # A posting has no goods analytics in this exchange. A zero is attributable only when unique.
                state = "confirmed" if cost or (issues and zero_posting_count == zero_groups == 1) else "unconfirmed"
            for row in rows:
                result.append({
                    **row.summary(), "state": state, "cost": f"{cost:.2f}" if state == "confirmed" else None,
                    "movement_lines": [move.line for move in register if move.calculated] if state == "confirmed" else [],
                    "zero_issue_lines": [issue.line for issue in issues] if state == "confirmed" else [],
                })
        return sorted(result, key=lambda row: row["line"])
