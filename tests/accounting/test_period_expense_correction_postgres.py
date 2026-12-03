"""Verify atomic correction of a paid supplier expense and saved quarter report."""
# ruff: noqa: F811 -- imported pytest fixtures

import asyncio
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from modules.accounting import late_cost_commands, period_expense_reversal, service
from modules.accounting.models import (
    Account,
    BankAccountMapping,
    BankImportReceipt,
    Entry,
    PeriodExpenseCorrection,
    Policy,
)
from tests.accounting.test_additional_expense_sources import expense
from tests.accounting.test_postgres import pg_book, pg_factory  # noqa: F401
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401


@pytest.mark.integration
async def test_paid_period_expense_correction_rolls_back_and_replays_once(issuance_pg, pg_book, monkeypatch):
    api, factory = issuance_pg
    api.headers.update({"X-User": "tester", "X-Expected-Principal": "tester"})
    org, _ = pg_book
    accounting = f"/accounting/organizations/{org}"
    procurement = f"/procurement/organizations/{org}/additional-expenses"
    quarter = accounting + "/quarters/2026-Q3"

    async with factory() as session:
        for table in ("account", "policy"):
            await session.execute(text(
                f"SELECT setval(pg_get_serial_sequence('accounting.{table}', 'id'), "
                f"(SELECT max(id) FROM accounting.{table}))"
            ))
        for code, category in (("44", "expense"), ("76.3", "asset"), ("84", "equity"), ("99", "income")):
            session.add(Account(
                organization_id=org,
                code=code,
                title=code,
                category=category,
                valid_from=date(2026, 7, 1),
                required_dimensions=[],
                currency_tracking=False,
                quantity_tracking=False,
                cash=False,
                normative_ref="Synthetic only",
            ))
        policy = Policy(
            organization_id=org,
            effective_from=date(2026, 7, 1),
            reference="Synthetic paid expense correction",
            inventory_method="specific",
            allocation_basis="direct_cost",
            depreciation_method="straight_line",
            normative_reference="Synthetic only",
            normative_verified=True,
            approved_by="tester",
            financial_closing={
                "monthly_accounts": ["44"],
                "result_account": "99",
                "retained_earnings_account": "84",
                "year_end_month": 12,
                "result_dimensions": {},
                "retained_dimensions": {},
                "opening_balance_treatment": "include",
                "reference": "Synthetic closing policy",
            },
        )
        session.add(policy)
        cash_account = await session.scalar(
            select(Account).where(Account.organization_id == org, Account.code == "51")
        )
        session.add(BankAccountMapping(
            organization_id=org,
            provider="test-expense-bank",
            external_account="main",
            currency="BYN",
            valid_from=date(2026, 7, 1),
            version=1,
            ledger_account_id=cash_account.id,
            dimensions={},
            evidence="Synthetic bank mapping evidence",
            actor="tester",
        ))
        await session.commit()
        policy_id = policy.id

    def path(expense_id):
        return f"{accounting}/additional-expenses/{expense_id}"

    async def draft(number, amount, day):
        response = await api.post(procurement, json={
            "key": number,
            "document": expense(
                invoice_reference=number,
                amount=amount,
                supplier="supplier1",
                receipt_lines=[],
                expense_scope="period",
                document_date=day,
                operation_date=day,
            ),
        })
        assert response.status_code == 201, response.text
        return response.json()["id"], {
            "allocation": {
                "expected_version": 1,
                "policy_id": policy_id,
                "posting_date": day,
                "capitalizable_amount_byn": "0.00",
                "excluded_amount_byn": amount,
                "classification_evidence": "Synthetic period classification",
            },
            "accounts": {
                "settlement_account": "60",
                "excluded_costs": [{"account": "44", "amount_byn": amount}],
            },
        }

    async def bank_payment():
        imported = await api.post(accounting + "/bank-statement/sources", json={
            "evidence": "Synthetic imported supplier statement",
            "line": {
                "provider": "test-expense-bank",
                "account_code": "main",
                "external_id": "original-payment",
                "direction": "payment",
                "operation_date": "2026-09-15",
                "amount": "80.00",
                "currency": "BYN",
                "counterparty_name": "supplier1",
                "counterparty_identifier": "190000001",
                "purpose": "Synthetic supplier expense payment",
                "source_kind": "file",
                "source_reference": "Synthetic supplier statement",
            },
        })
        assert imported.status_code == 201, imported.text
        command = {
            "request_key": str(uuid4()),
            "source_transaction_id": imported.json()["source_transaction_id"],
            "source_digest": imported.json()["source_digest"],
            "policy_id": policy_id,
            "bank_account": "51",
            "settlement_account": "60",
            "settlement_dimensions": {
                "counterparty": "supplier1",
                "contract": "carrier-contract",
                "settlement_document": "OLD-EXPENSE",
            },
            "posting_date": "2026-09-15",
            "cash_activity": "operating",
            "explanation": "Synthetic verified supplier movement",
        }
        preview = await api.post(accounting + "/bank-import/preview", json=command)
        assert preview.status_code == 200, preview.text
        posted = await api.post(accounting + "/bank-import/confirm", json={
            **command,
            "basis_digest": preview.json()["basis_digest"],
            "digest": preview.json()["digest"],
        })
        assert posted.status_code == 201, posted.text
        return posted.json()["entry_id"]

    async def correction(original_id, replacement_id, replacement_command):
        command = {
            "discovered_on": "2026-10-09",
            "replacement_expense_id": replacement_id,
            "replacement": replacement_command,
            "reversal": {
                "posting_date": "2026-10-09",
                "policy_id": policy_id,
                "document_reference": f"MEMO-{original_id}",
                "reason": "Synthetic expense correction memo",
                "supplier_claim_account": "76.3",
            },
        }
        preview = await api.post(path(original_id) + "/correction-preview", json=command)
        assert preview.status_code == 200, preview.text
        return {
            **command,
            "request_key": str(uuid4()),
            "expected_basis_digest": preview.json()["basis_digest"],
        }, preview.json()

    async def journal_size():
        async with factory() as session:
            return await session.scalar(select(func.count()).select_from(Entry).where(
                Entry.organization_id == org,
            ))

    original, original_command = await draft("OLD-EXPENSE", "120.00", "2026-09-10")
    original_preview = await api.post(path(original) + "/posting-preview", json=original_command)
    assert original_preview.status_code == 200, original_preview.text
    original_posting = await api.post(path(original) + "/confirm", json={
        **original_command,
        "request_key": str(uuid4()),
        "expected_basis_digest": original_preview.json()["basis_digest"],
        "expected_digest": original_preview.json()["digest"],
    })
    assert original_posting.status_code == 201, original_posting.text
    original_entry_id = original_posting.json()["entry_id"]
    bank_entry_id = await bank_payment()

    async with factory() as session:
        receipt = await session.get(BankImportReceipt, bank_entry_id)
        bank_entry = await session.get(Entry, bank_entry_id)
        assert receipt is not None and receipt.amount == 80
        assert receipt.settlement_account == "60"
        assert bank_entry.operation == "bank_settlement"

    readiness_response = await api.get(quarter + "/financial-closing-readiness")
    assert readiness_response.status_code == 200, readiness_response.text
    readiness = readiness_response.json()
    closed = await api.post(quarter + "/financial-closing-confirm", json={
        "request_key": str(uuid4()),
        "expected_basis_digest": readiness["basis_digest"],
        "month_evidence": {
            row["month"]: {step: "Synthetic tested control" for step in service.CLOSE_STEPS}
            for row in readiness["months"]
        },
    })
    assert closed.status_code == 201, closed.text
    history_url = quarter + "/financial-closing-history"
    quarter_report_url = f"{history_url}/{closed.json()['receipt_id']}/report"
    saved_history = await api.get(history_url)
    saved_quarter_report = await api.get(quarter_report_url)
    assert saved_history.status_code == saved_quarter_report.status_code == 200
    saved_history_body = saved_history.json()
    saved_quarter_report_body = saved_quarter_report.json()
    assert saved_quarter_report_body["report"]["balance"]["difference"] == "0.00"

    replacement, replacement_command = await draft("NEW-EXPENSE", "60.00", "2026-10-09")
    request, planned = await correction(original, replacement, replacement_command)
    assert (planned["transferred_byn"], planned["supplier_claim_byn"], planned["payable_byn"]) == (
        "60.00", "20.00", "0.00",
    )
    assert [(row["origin_entry_id"], row["amount_byn"]) for row in planned["payment_sources"]] == [
        (original_entry_id, "60.00"),
    ]

    entries_before_failure = await journal_size()
    reversal_entries = []
    real_reversal = period_expense_reversal.confirm
    real_replacement = late_cost_commands.confirm

    async def record_reversal(*args, **kwargs):
        result = await real_reversal(*args, **kwargs)
        reversal_entries.append(result["entry_id"])
        return result

    async def fail_after_replacement(*args, **kwargs):
        await real_replacement(*args, **kwargs)
        assert len(reversal_entries) == 1
        raise service.AccountingError("Synthetic failure after the replacement posting")

    with monkeypatch.context() as patch:
        patch.setattr(period_expense_reversal, "confirm", record_reversal)
        patch.setattr(late_cost_commands, "confirm", fail_after_replacement)
        failed = await api.post(path(original) + "/correction-confirm", json=request)
    assert failed.status_code == 409 and "Synthetic failure" in failed.text
    assert len(reversal_entries) == 1
    assert await journal_size() == entries_before_failure
    for suffix, expense_id in (
        ("/correction", original),
        ("/reversal", original),
        ("/posting", replacement),
    ):
        missing = await api.get(path(expense_id) + suffix)
        assert missing.status_code == 404, missing.text

    confirmations = await asyncio.gather(*(
        api.post(path(original) + "/correction-confirm", json=request)
        for _ in range(2)
    ))
    assert all(reply.status_code == 201 for reply in confirmations), [reply.text for reply in confirmations]
    saved_correction = confirmations[0].json()
    assert confirmations[1].json() == saved_correction
    assert await journal_size() == entries_before_failure + 3
    replay = await api.post(path(original) + "/correction-confirm", json=request)
    assert replay.status_code == 201 and replay.json() == saved_correction, replay.text
    assert await journal_size() == entries_before_failure + 3

    correction_status = await api.get(path(original) + "/correction")
    assert correction_status.status_code == 200 and correction_status.json() == saved_correction
    assert saved_correction["payment_sources"] == planned["payment_sources"]
    async with factory() as session:
        corrections = (await session.scalars(select(PeriodExpenseCorrection).where(
            PeriodExpenseCorrection.organization_id == org,
            PeriodExpenseCorrection.original_entry_id == original_entry_id,
        ))).all()
        assert len(corrections) == 1
        assert corrections[0].allocation_entry_id is not None
        assert (await session.get(BankImportReceipt, bank_entry_id)).amount == 80

    settlement = await api.get(accounting + "/reports/trade-settlements", params={
        "start": "2026-07-01",
        "end": "2026-10-31",
    })
    assert settlement.status_code == 200, settlement.text
    claims = settlement.json()["supplier_claims"]
    assert (claims["outstanding_byn"], claims["osv_reconciliation"]) == ("20.00", "matched")
    assert [(row["claimed_byn"], row["allocated_byn"], row["outstanding_byn"]) for row in claims["rows"]] == [
        ("80.00", "60.00", "20.00"),
    ]
    assert (await api.get(history_url)).json() == saved_history_body
    after_correction_report = await api.get(quarter_report_url)
    assert after_correction_report.status_code == 200, after_correction_report.text
    assert after_correction_report.json() == saved_quarter_report_body
