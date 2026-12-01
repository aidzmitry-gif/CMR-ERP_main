"""Explicit source documents for pilot rules; account choices belong to the book.

No legacy finance record is automatically treated as an accounting source.
"""
from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import Field, model_validator

from modules.accounting.schemas import Code, Input, LineInput, Money, PostingInput


def bank_settlement_fact(entry, lines):
    cash = [line for line in lines if line.cash]
    other = [line for line in lines if not line.cash]
    if (entry.operation != "bank_settlement" or entry.rule_version != "bank-byn-v1"
            or entry.opening or entry.correction_of or len(lines) != 2 or len(cash) != 1 or len(other) != 1
            or cash[0].currency != "BYN" or other[0].currency != "BYN"
            or cash[0].amount <= 0 or cash[0].amount != other[0].amount
            or cash[0].side == other[0].side or not cash[0].dimensions.get("bank_statement")
            or other[0].category not in {"asset", "liability"}):
        return None
    return {"entry_id": entry.id, "digest": entry.digest, "amount": str(cash[0].amount),
            "direction": "receipt" if cash[0].side == "debit" else "refund",
            "operation_date": entry.operation_date.isoformat(),
            "statement_reference": cash[0].dimensions["bank_statement"],
            "settlement_account": other[0].account_code,
            "settlement_category": other[0].category,
            "settlement_dimensions": other[0].dimensions, "currency": "BYN"}


class BankDocument(Input):
    source: str = Field(min_length=1, max_length=160)
    source_version: int = Field(ge=1)
    statement_reference: str = Field(min_length=1, max_length=160)
    document_date: date
    operation_date: date
    posting_date: date
    policy_id: int = Field(gt=0)
    direction: Literal["receipt", "payment"]
    bank_account: Code
    settlement_account: Code
    amount: Money
    bank_dimensions: dict[str, str] = Field(default_factory=dict)
    settlement_dimensions: dict[str, str] = Field(default_factory=dict)
    cash_activity: Literal["operating", "investing", "financing"]
    explanation: str = Field(min_length=1, max_length=700)

    @model_validator(mode="after")
    def distinct_accounts(self):
        if self.bank_account == self.settlement_account:
            raise ValueError("Bank and settlement accounts must be different")
        if self.amount <= 0:
            raise ValueError("Bank document amount must be positive")
        if self.bank_dimensions.get("bank_statement", self.statement_reference) != self.statement_reference:
            raise ValueError("Conflicting bank statement reference")
        return self

    def posting(self) -> PostingInput:
        receipt = self.direction == "receipt"
        return PostingInput(
            source=self.source, source_version=self.source_version,
            operation="bank_settlement", document_date=self.document_date,
            operation_date=self.operation_date, posting_date=self.posting_date,
            policy_id=self.policy_id, rule_version="bank-byn-v1",
            explanation=f"{self.explanation}; выписка: {self.statement_reference}",
            lines=[
                LineInput(account=self.bank_account, side="debit" if receipt else "credit",
                          amount=self.amount, dimensions={**self.bank_dimensions, "bank_statement": self.statement_reference},
                          cash_activity=self.cash_activity),
                LineInput(account=self.settlement_account, side="credit" if receipt else "debit",
                          amount=self.amount, dimensions=self.settlement_dimensions),
            ],
        )


async def preview_bank(session, org_id, document: BankDocument, *, return_credit_payout=False, supplier_claim_refund=False):
    from modules.accounting import service

    posting = document.posting()
    accounts, policy = await service.preview_posting(session, org_id, posting,
        return_credit_payout=return_credit_payout, supplier_claim_refund=supplier_claim_refund)
    if not accounts[document.bank_account].cash:
        raise service.AccountingError("Select an actual cash account for the bank side")
    if accounts[document.settlement_account].cash:
        raise service.AccountingError("Internal bank transfers require a separate rule")
    if accounts[document.settlement_account].category not in {"asset", "liability"}:
        raise service.AccountingError("This bank rule settles assets/liabilities; other operations need their own rule")
    return posting, accounts, policy
