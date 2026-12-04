from copy import deepcopy
from datetime import date
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from core.domain.models import AuditLog
from core.domain.reference import Currency
from core.services import nbrb
from modules.accounting import (
    closing_commands,
    expense_budget_analysis,
    expenses,
    financial_closing,
    fixed_assets,
    foreign_trade_register,
    fx_cash_position,
    fx_revaluation,
    input_vat_register,
    late_cost_receipts,
    manual_documents,
    output_vat_register,
    quarter_closing,
    reports,
    service,
    trade_settlement_report,
)
from modules.accounting.expense_schemas import BudgetApprovalCommand, BudgetCommand, CatalogCommand
from modules.accounting.models import (
    AccessGrant,
    Account,
    Entry,
    FinancialCloseReceipt,
    FinancialQuarterCloseReceipt,
    FxRevaluationReceipt,
    Line,
    Organization,
    Period,
    Policy,
)
from modules.accounting.schemas import (
    FinancialCloseInput,
    FinancialQuarterCloseInput,
    FinancialReopenInput,
    FxRevaluationConfirmInput,
    FxRevaluationInput,
    PostingInput,
)
from tests.accounting.test_financial_closing_commands import close
from tests.accounting.test_financial_closing_preview import setup_policy
from tests.accounting.test_fx_revaluation import _foreign_posting
from tests.accounting.test_postgres import pg_book, pg_factory  # noqa: F401
from tests.accounting.test_zero_value_output_cost_postgres import run_migration
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401

QUARTER = "2026-Q4"


@pytest.mark.asyncio
async def test_archived_invoice_details_require_an_unambiguous_buyer(monkeypatch):
    from modules.sales import invoice_issuance

    def position(name, buyer_id, unp, contract):
        return {
            "document": "sales:document:71", "classification": "receivable",
            "counterparty": name, "contract": contract,
            "movements": [{"operation": "inventory_sale", "side": "debit", "dimensions": {
                "counterparty_id": buyer_id, "counterparty_unp": unp,
            }}],
        }

    rows = [position("Покупатель А", "14", "101000014", "А-1"),
            position("Покупатель А", "42", "101000042", "А-2"),
            position("Покупатель Б", "14", "101000014", "Б-1")]
    invoice = SimpleNamespace(id=71, snapshot_json={
        "number": "ERP-INV-71", "document_date": "2026-11-15",
        "buyer": {"name": "Покупатель А", "counterparty_id": 14, "unp": "101000014"},
    })

    async def report(*args, **kwargs):
        return {"rows": deepcopy(rows)}

    async def execute(_statement):
        return [(invoice, object())]

    monkeypatch.setattr(trade_settlement_report, "report", report)
    monkeypatch.setattr(invoice_issuance, "verified_receipt_values", lambda *args: None)
    session = SimpleNamespace(execute=execute)
    start, end = date(2026, 10, 1), date(2026, 12, 31)

    saved = (await quarter_closing._saved_trade_settlements(session, 1, start, end, {}))["rows"]
    assert (saved[0]["document_number"], saved[0]["document_date"]) == ("ERP-INV-71", "2026-11-15")
    assert all("document_number" not in row and "document_date" not in row for row in saved[1:])

    rows.append(position("Покупатель А", "14", "101000014", "А-3"))
    saved = (await quarter_closing._saved_trade_settlements(session, 1, start, end, {}))["rows"]
    assert all("document_number" not in row and "document_date" not in row for row in saved)


async def record_income(db, org, posting, policy, day, amount, source):
    data = posting(source, policy_id=policy, document_date=day, operation_date=day, posting_date=day, lines=[
        {"account": "62", "side": "debit", "amount": amount},
        {"account": "701", "side": "credit", "amount": amount, "dimensions": {"department": "source"}},
    ])
    await service.post(db, org, data, "tester")
    await db.commit()


async def reviewed_command(db, org):
    review = await quarter_closing.readiness(db, org, QUARTER)
    assert review["status"] == "ready"
    return FinancialQuarterCloseInput(request_key=uuid4(), expected_basis_digest=review["basis_digest"],
        month_evidence={
            item["month"]: {step: "Synthetic reviewed control" for step in service.CLOSE_STEPS}
            for item in review["months"] if item["status"] == "ready"
        })


async def count(db, model):
    return await db.scalar(select(func.count()).select_from(model))


@pytest.mark.parametrize("opening_date", ["2026-07-01", "2026-08-01"], ids=["on-start", "inside-quarter"])
async def test_pg_bdr_quarter_matches_months_and_freezes_approved_version(
    issuance_pg, pg_book, posting, monkeypatch, opening_date,  # noqa: F811
):
    from core.domain.models import User
    from modules.accounting import budget_cashflow, budget_income, supplier_expense_calendar

    api, factory = issuance_pg
    org = pg_book[0]
    opening_at_start = opening_date == "2026-07-01"
    opening_amount = "70.00" if opening_at_start else "50.00"
    api.headers.update({"X-User": "tester", "X-Expected-Principal": "tester"})
    reporting_day = max(supplier_expense_calendar.today(), date(2026, 10, 1))
    monkeypatch.setattr(supplier_expense_calendar, "today", lambda: reporting_day)
    async with factory.begin() as session:
        session.add(User(username="tester", full_name="Synthetic Director", role="director"))
        # pg_book copied existing IDs explicitly, so advance the synthetic sequences
        # before the HTTP setup creates more accounts and a policy.
        for table in ("accounting.account", "accounting.policy"):
            await session.execute(text(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT max(id) FROM {table}))"))
    root, policy = await setup_policy(api, pg_book, normative_verified=True, effective_from="2026-06-01")
    cash_account = await api.post(root + "/accounts", json={
        "code": "50", "title": "Synthetic cash desk", "category": "asset", "required_dimensions": [],
        "valid_from": "2026-06-01", "cash": True, "currency_tracking": False, "quantity_tracking": False,
        "normative_ref": "Synthetic only",
    })
    assert cash_account.status_code == 201, cash_account.text
    quarter = "2026-Q3"
    path = root + "/quarters/" + quarter
    months = quarter_closing.quarter_months(quarter)

    async def post(endpoint, model):
        response = await api.post(root + endpoint, json=model.model_dump(mode="json"))
        assert response.status_code == 200, response.text
        return response.json()["result"]

    for revision, action in enumerate(("template", "income_template", "cashflow_template")):
        catalog = await post("/expense-catalog/commands", CatalogCommand(
            request_key=uuid4(), expected_revision=revision, evidence="Synthetic BDR catalog", action=action,
        ))
    expense_article = catalog["articles"][0]["id"]
    scope = await api.get(root + "/expense-catalog", params={"include_income": True, "include_cashflow": True})
    assert scope.status_code == 200, scope.text
    articles_by_code = {row["code"]: row["id"] for row in scope.json()["catalog"]["articles"]}
    income_article = articles_by_code["budget_other_ledger_income"]
    inflow_article = articles_by_code["budget_cash_operating_inflow"]
    outflow_article = articles_by_code["budget_cash_operating_outflow"]

    def budget_command(revision, incomes, costs, basis):
        articles = [(outflow_article if basis == "bdds" else expense_article, costs)]
        if incomes is not None:
            articles.append((inflow_article if basis == "bdds" else income_article, incomes))
        return BudgetCommand(
            request_key=uuid4(), expected_revision=revision - 1, expected_catalog_revision=catalog["revision"],
            evidence="Synthetic annual budget", year=2026, currency="BYN", basis=basis,
            lines=[{"article_id": key, "months": [None] * 6 + values + [None] * 3} for key, values in articles],
        )

    async def approve_budget(revision, incomes, costs, basis="bdr"):
        draft = await post("/expense-budgets/drafts", budget_command(revision, incomes, costs, basis))
        return await post("/expense-budgets/approve", BudgetApprovalCommand(
            request_key=uuid4(), budget_id=draft["id"], expected_revision=revision, evidence="Synthetic approval",
        ))

    first = await approve_budget(1, ["30.00", "30.00", "40.00"], ["5.00", "5.00", "15.00"])
    await approve_budget(1, None, ["10.00", "20.00", "30.00"], "cash")
    for invalid in (
        budget_command(1, [None, "-1.00", None], [None, "-20.00", None], "bdds"),
        budget_command(1, [None, "1.00", None], [None, "20.00", None], "bdds"),
    ):
        refusal = await api.post(root + "/expense-budgets/drafts", json=invalid.model_dump(mode="json"))
        assert refusal.status_code == 409 and "со знаком" in refusal.text, refusal.text
    first_cash_budget = await approve_budget(1, ["60.00", None, "40.00"], ["-10.00", "-15.00", "-20.00"], "bdds")
    async with factory() as session:
        # Verify the PostgreSQL guard even when draft input validation is bypassed.
        with pytest.raises(DBAPIError, match="invalid decimal or direction"):
            async with session.begin_nested():
                parent = await session.scalar(text("""
                    INSERT INTO accounting.expense_budget
                      (organization_id,year,currency,basis,revision,state,catalog_revision,actor,evidence)
                    SELECT organization_id,year,currency,basis,99,state,catalog_revision,actor,evidence
                    FROM accounting.expense_budget WHERE id=:id RETURNING id
                """), {"id": first_cash_budget["budget_id"]})
                await session.execute(text("""
                    INSERT INTO accounting.expense_budget_line
                      (organization_id,budget_id,article_id,months,article_snapshot)
                    SELECT organization_id,:parent,article_id,
                      jsonb_set(months::jsonb,'{8}','"1.00"'::jsonb)::json,article_snapshot
                    FROM accounting.expense_budget_line WHERE budget_id=:source AND article_id=:article
                """), {"parent": parent, "source": first_cash_budget["budget_id"], "article": outflow_article})
        opening = await service.post(session, org, posting(
            "synthetic-bdds-opening", "51", "80", opening_amount, policy_id=policy, opening=True,
            document_date=opening_date, operation_date=opening_date, posting_date=opening_date,
        ), "tester")
        opening_id = opening.id
        for day in ("2026-08-02", "2026-08-03", "2026-09-03"):
            await record_income(session, org, posting, policy, day, "40.00", "synthetic-bdr-" + day)
        cost = await service.post(session, org, posting(
            "synthetic-bdr-carrier", policy_id=policy, document_date="2026-09-16",
            operation_date="2026-09-16", posting_date="2026-09-16", lines=[
                {"account": "702", "side": "debit", "amount": "15.00",
                 "dimensions": {"expense_article_id": str(expense_article)}},
                {"account": "702", "side": "debit", "amount": "5.00"},
                {"account": "60", "side": "credit", "amount": "20.00"},
            ],
        ), "tester")
        for day, name, lines in (
            ("2026-08-10", "receipt", [
                {"account": "51", "side": "debit", "amount": "90.00", "cash_activity": "operating"},
                {"account": "62", "side": "credit", "amount": "90.00"},
            ]),
            ("2026-09-27", "payment", [
                {"account": "60", "side": "debit", "amount": "35.00"},
                {"account": "51", "side": "credit", "amount": "35.00", "cash_activity": "operating"},
            ]),
        ):
            await service.post(session, org, posting(
                "synthetic-bdds-" + name, policy_id=policy,
                document_date=day, operation_date=day, posting_date=day, lines=lines,
            ), "tester")
        transfer = await service.post(session, org, posting(
            "synthetic-bdds-internal-transfer", policy_id=policy,
            document_date="2026-08-20", operation_date="2026-08-20", posting_date="2026-08-20", lines=[
                {"account": "50", "side": "debit", "amount": "12.00", "cash_activity": "internal"},
                {"account": "51", "side": "credit", "amount": "12.00", "cash_activity": "internal"},
            ],
        ), "tester")
        await session.commit()
        cost_id = cost.id
        transfer_id = transfer.id

    async def analysis(basis="bdr", **params):
        response = await api.get(root + "/expense-budgets/quarter-analysis",
                                 params={"quarter": quarter, "currency": "BYN", "basis": basis, **params})
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "private, no-store"
        return {key: value for key, value in response.json().items()
                if key not in {"organization_id", "principal", "digest"}}

    async def check_empty_month_actuals(month, amount, coverage):
        for basis in ("cash", "accrual"):
            response = await api.get(root + "/expense-actuals", params={
                "year": 2026, "month": month, "currency": "BYN", "basis": basis,
            })
            assert response.status_code == 200, response.text
            actuals = response.json()["actuals"]
            assert (actuals["amount"], actuals["coverage"]) == (amount, coverage), basis
            assert actuals["matched_lines"] == actuals["unmatched_lines"] == 0
            assert actuals["rows"] == []

    await check_empty_month_actuals(7, None, "unknown")
    first_report = await analysis(revision=1)
    assert first_report["approval"]["approval_digest"] == first["approval_digest"]
    assert tuple(first_report["months"]) == months
    assert all(part["approval"] == first_report["approval"] for part in first_report["months"].values())
    assert first_report["income"]["actual"] == "120.00"
    assert first_report["totals"]["plan"] == "25.00"
    assert first_report["financial_result"] == {
        "plan": "75.00", "actual": "100.00", "variance": "25.00", "variance_percent": "33.33",
        "forecast": None, "actual_basis": "posted_profit_and_loss",
    }
    assert first_report["months"]["2026-09"]["rows"][0]["actual_sources"][0]["entry_id"] == cost_id
    cash = await analysis("cash")
    assert cash["totals"]["plan"] == "60.00" and cash["totals"]["actual"] is None
    assert "income" not in cash
    first_bdds = await analysis("bdds", revision=1)
    assert first_bdds["cashflow"]["plan"] == {"inflow": "100.00", "outflow": "-45.00", "net": "55.00"}
    assert first_bdds["cashflow"]["actual"] == {"inflow": "90.00", "outflow": "-35.00", "net": "55.00"}
    assert first_bdds["cashflow"]["requires_reconciliation"] is False
    by_code = {row["code"]: row for row in first_bdds["rows"]}
    assert by_code["budget_cash_operating_inflow"]["months"]["08"]["plan"] is None
    assert by_code["budget_cash_operating_outflow"]["variance_percent"] == "22.22"
    before = (await api.get(path + "/financial-closing-readiness")).json()
    assert before["status"] == "ready" and before["bdr_approval"] == first_report["approval"]
    assert before["bdds_approval"] == first_bdds["approval"]

    selected = await approve_budget(2, ["0.00", "60.00", "20.00"], ["0.00", "0.00", "100.00"])
    september_result = {"plan": "-80.00", "actual": "20.00", "variance": "100.00", "variance_percent": "125.00"}
    quarter_result = {"plan": "-20.00", "actual": "100.00", "variance": "120.00", "variance_percent": "600.00"}
    selected_report = await analysis(revision=2)
    assert selected_report["financial_result"] == {
        **quarter_result, "forecast": None, "actual_basis": "posted_profit_and_loss",
    }
    selected_september = await api.get(root + "/expense-budgets/analysis", params={
        "year": 2026, "month": 9, "currency": "BYN", "basis": "bdr", "revision": 2,
    })
    assert selected_september.status_code == 200, selected_september.text
    assert selected_september.json()["financial_result"] == selected_report["months"]["2026-09"]["financial_result"] == {
        **september_result, "forecast": None, "actual_basis": "posted_profit_and_loss",
    }
    command = {"request_key": str(uuid4()), "expected_basis_digest": before["basis_digest"],
               "month_evidence": {month: {step: "Synthetic source check" for step in service.CLOSE_STEPS}
                                  for month in months}}
    stale = await api.post(path + "/financial-closing-confirm", json=command)
    assert stale.status_code == 422 and "Основание изменилось" in stale.text, stale.text
    current = (await api.get(path + "/financial-closing-readiness")).json()
    assert current["bdr_approval"]["approval_digest"] == selected["approval_digest"]
    command["expected_basis_digest"] = current["basis_digest"]
    selected_bdds = await approve_budget(2, ["60.00", "0.00", "50.00"], ["-5.00", "-10.00", "-15.00"], "bdds")
    stale = await api.post(path + "/financial-closing-confirm", json=command)
    assert stale.status_code == 422 and "Основание изменилось" in stale.text, stale.text
    current = (await api.get(path + "/financial-closing-readiness")).json()
    assert current["bdds_approval"]["approval_digest"] == selected_bdds["approval_digest"]
    command["expected_basis_digest"] = current["basis_digest"]
    monkeypatch.setattr(supplier_expense_calendar, "today", lambda: date(2026, 9, 20))
    entry_facts = select(Entry.id, Entry.digest).where(Entry.organization_id == org).order_by(Entry.id)
    async with factory() as session:
        original_entries = (await session.execute(entry_facts)).all()

    original_income_snapshot = budget_income.snapshot

    for fields, message in (
        (("expense_actual",), "Расходы БДР за 2026-08 не совпадают с ОПиУ."),
        (("actual", "actual_profit", "forecast"), "Доходы БДР за 2026-08 не совпадают с ОПиУ."),
        (("actual_profit",), "Финансовый результат БДР за 2026-08 не совпадает с ОПиУ."),
    ):
        async def shifted_month(session, org_id, first, last, as_of, closed, *, drift_fields=fields):
            result = await original_income_snapshot(session, org_id, first, last, as_of, closed)
            if closed and first.month in (8, 9):
                # Move one BYN between months while preserving the quarter totals.
                delta = Decimal("1.00") if first.month == 8 else Decimal("-1.00")
                for field in drift_fields:
                    result[field] = str(Decimal(result[field]) + delta)
                if "actual" in drift_fields:
                    [row] = result["rows"]
                    row["actual"] = str(Decimal(row["actual"]) + delta)
            return result

        with monkeypatch.context() as reconcile:
            reconcile.setattr(budget_income, "snapshot", shifted_month)
            rejected = await api.post(path + "/financial-closing-confirm", json=command)
        assert (rejected.status_code, rejected.json().get("detail")) == (422, message), rejected.text
        async with factory() as session:
            assert (await session.execute(entry_facts)).all() == original_entries
            assert await count(session, FinancialCloseReceipt) == 0
            assert await count(session, FinancialQuarterCloseReceipt) == 0
            assert not (await session.scalars(select(Period.month).where(
                Period.organization_id == org, Period.closed.is_(True),
            ))).all()

    original_snapshot = budget_cashflow.snapshot
    for drift in ("duplicate", "activity", "date", "opening", "gross_actual", "internal"):
        if opening_at_start and drift == "opening":
            continue

        async def divergent_snapshot(*args, failure=drift, **kwargs):
            snapshot = await original_snapshot(*args, **kwargs)
            assert kwargs["closing"]
            [payment] = [row for row in snapshot["actual_sources"] if row["direction"] == "credit"]
            if failure == "duplicate":
                snapshot["actual_sources"].append(dict(payment))
            elif failure == "activity":
                payment["activity"] = "investing"
            elif failure == "date":
                payment["posting_date"] = "2026-08-27"
            elif failure == "opening":
                snapshot["other_movements"] = [
                    row for row in snapshot["other_movements"] if not row["opening_adjustment"]
                ]
            elif failure == "gross_actual":
                assert snapshot["actual"] == {"inflow": "90.00", "outflow": "-35.00", "net": "55.00"}
                snapshot["actual"] = {"inflow": "91.00", "outflow": "-36.00", "net": "55.00"}
            else:
                [credit] = [row for row in snapshot["other_movements"]
                            if row["entry_id"] == transfer_id and row["direction"] == "credit"]
                snapshot["other_movements"].remove(credit)
            return snapshot

        with monkeypatch.context() as reconcile:
            reconcile.setattr(budget_cashflow, "snapshot", divergent_snapshot)
            rejected = await api.post(path + "/financial-closing-confirm", json=command)
        assert (rejected.status_code, rejected.json().get("detail")) == (
            422, "Квартальный БДДС не совпадает с утверждённым планом или движением денег.",
        ), (drift, rejected.text)
        async with factory() as session:
            assert (await session.execute(entry_facts)).all() == original_entries, drift
            assert await count(session, FinancialCloseReceipt) == 0
            assert await count(session, FinancialQuarterCloseReceipt) == 0
            assert not (await session.scalars(select(Period.month).where(
                Period.organization_id == org, Period.closed.is_(True),
            ))).all()

    original_cashflow_rows = expense_budget_analysis._cashflow_rows

    def wrong_cashflow_month(*args, **kwargs):
        rows = original_cashflow_rows(*args, **kwargs)
        [outflow] = [row for row in rows if row["code"] == "budget_cash_operating_outflow"]
        august, september = (outflow["months"][month] for month in ("08", "09"))
        assert (august["actual"], september["actual"]) == ("0.00", "-35.00")
        august["actual"], september["actual"] = september["actual"], august["actual"]
        return rows

    with monkeypatch.context() as reconcile:
        reconcile.setattr(expense_budget_analysis, "_cashflow_rows", wrong_cashflow_month)
        rejected = await api.post(path + "/financial-closing-confirm", json=command)
    assert (rejected.status_code, rejected.json().get("detail")) == (
        422, "Движение денег БДДС за 2026-08 не совпадает с проводками.",
    ), rejected.text
    async with factory() as session:
        assert (await session.execute(entry_facts)).all() == original_entries
        assert await count(session, FinancialCloseReceipt) == 0
        assert await count(session, FinancialQuarterCloseReceipt) == 0
        assert not (await session.scalars(select(Period.month).where(
            Period.organization_id == org, Period.closed.is_(True),
        ))).all()

    closed = await api.post(path + "/financial-closing-confirm", json=command)
    assert closed.status_code == 201, closed.text
    monkeypatch.setattr(supplier_expense_calendar, "today", lambda: date(2026, 7, 30))
    await check_empty_month_actuals(7, None, "unknown")
    monkeypatch.setattr(supplier_expense_calendar, "today", lambda: reporting_day)
    await check_empty_month_actuals(7, "0.00", "complete")
    saved_url = f"{path}/financial-closing-history/{closed.json()['receipt_id']}/report"
    saved = (await api.get(saved_url)).json()
    [saved_outflow] = [row for row in saved["bdds_plan_fact"]["rows"] if row["code"] == "budget_cash_operating_outflow"]
    assert {month: row["actual"] for month, row in saved_outflow["months"].items()} == {
        "07": "0.00", "08": "0.00", "09": "-35.00",
    }
    flow = saved["report"]["cashflow_ledger"]
    expected_opening = opening_amount if opening_at_start else "0.00"
    expected_adjustment = "0.00" if opening_at_start else opening_amount
    assert (flow["opening"], flow["external_net"], flow["opening_adjustment_net"], flow["closing"]) == (
        expected_opening, "55.00", expected_adjustment, "125.00" if opening_at_start else "105.00",
    )
    assert saved["report"]["cashflow"]["operating"] == flow["activities"]["operating"]["net"] == "55.00"
    adjustments = saved["report"]["cash_opening_adjustment_movements"]
    if opening_at_start:
        assert "opening_adjustment" not in saved["report"]["cashflow"]
        assert adjustments == []
        starting = saved["report"]["opening_movements"]
        opening_line, = [row for row in starting if row["entry_id"] == opening_id and row["account"] == "51"]
    else:
        assert saved["report"]["cashflow"]["opening_adjustment"] == expected_adjustment
        opening_line, = adjustments
    assert (opening_line["entry_id"], opening_line["source"], opening_line["date"], opening_line["amount"]) == (
        opening_id, "synthetic-bdds-opening", opening_date, opening_amount,
    )
    entry = await api.get(root + f"/entries/{opening_id}")
    assert entry.status_code == 200, entry.text
    assert any(line["id"] == opening_line["line_id"] and Decimal(line["amount"]) == Decimal(opening_line["amount"])
               for line in entry.json()["lines"])
    assert all(row["entry_id"] != opening_id for row in saved["report"]["cash_movements"])
    archive = saved["bdr_plan_fact"]
    assert archive["closed"] and archive == await analysis(revision=2)
    assert "scenario_baseline" not in archive
    closed_scenario = await api.post(root + "/expense-budgets/accrual-scenario/preview", json={
        "period": quarter, "revision": 2, "baseline_digest": "0" * 64,
        "assumptions": [{"id": str(uuid4()), "kind": "expense", "accrual_date": "2026-09-30",
                         "evidence": "Synthetic late expense", "amount": "10.00"}],
    })
    assert closed_scenario.status_code == 422 and "закрытого периода" in closed_scenario.text
    assert archive["financial_result"] == {**quarter_result, "forecast": "100.00", "actual_basis": "posted_profit_and_loss"}
    assert archive["months"]["2026-09"]["financial_result"] == {
        **september_result, "forecast": "20.00", "actual_basis": "posted_profit_and_loss",
    }
    july_result = archive["months"]["2026-07"]["financial_result"]
    assert (july_result["plan"], july_result["variance"], july_result["variance_percent"]) == ("0.00", "0.00", None)
    assert archive["financial_result"]["actual"] == archive["financial_result"]["forecast"] == saved["report"]["pnl"]["profit"]
    assert archive["financial_result"]["actual"] == "100.00"
    assert archive["income"]["actual"] == saved["report"]["pnl"]["income"] == "120.00"
    assert archive["totals"]["actual"] == "15.00"
    assert archive["months"]["2026-09"]["actual_unmatched_lines"] == 1
    assert archive["months"]["2026-09"]["income"]["expense_actual"] == saved["report"]["pnl"]["expenses"] == "20.00"
    cash_archive = saved["bdds_plan_fact"]
    assert cash_archive == await analysis("bdds", revision=2)
    assert cash_archive["totals"] == {
        "plan": "80.00", "actual": "55.00", "variance": "-25.00", "variance_percent": "-31.25", "forecast": "55.00",
    }
    other = cash_archive["cashflow"]["other_movements"]
    assert first_bdds["cashflow"]["other_movements"] == cash["cashflow"]["other_movements"] == other
    internal = [row for row in other if row["activity"] == "internal" and not row["opening_adjustment"]]
    assert {(row["account"], row["direction"], row["amount"]) for row in internal} == {
        ("50", "debit", "12.00"), ("51", "credit", "12.00"),
    }
    assert len(internal) == 2 and all(row["entry_id"] == transfer_id for row in internal)
    assert {row["line_id"] for row in internal} == {
        row["line_id"] for row in saved["report"]["cash_movements"] if row["entry_id"] == transfer_id
    }
    assert (flow["internal_count"], flow["internal_net"]) == (2, "0.00")
    adjustments = [row for row in other if row["opening_adjustment"]]
    if opening_at_start:
        assert adjustments == [] and len(other) == 2
    else:
        assert len(other) == 3
        opening_cash, = adjustments
        assert opening_cash["opening_adjustment"]
        assert (opening_cash["entry_id"], opening_cash["line_id"], opening_cash["posting_date"], opening_cash["amount"]) == (
            opening_id, opening_line["line_id"], opening_date, opening_amount,
        )
    september = await api.get(root + "/expense-budgets/analysis", params={
        "year": 2026, "month": 9, "currency": "BYN", "basis": "bdds", "revision": 2,
    })
    assert september.status_code == 200, september.text
    assert september.json()["cashflow"]["actual"]["net"] == "-35.00"
    assert september.json()["cashflow"]["plan"]["net"] == "35.00"
    await approve_budget(3, ["99.00", "99.00", "99.00"], ["1.00", "1.00", "1.00"])
    await approve_budget(3, ["100.00", "100.00", "100.00"], ["-1.00", "-1.00", "-1.00"], "bdds")
    assert (await analysis())["financial_result"]["plan"] == "294.00"
    assert (await analysis("bdds"))["totals"]["plan"] == "297.00"
    assert (await api.get(saved_url)).json() == saved
    again = await api.post(path + "/financial-closing-confirm", json=command)
    assert (again.status_code, again.json()) == (201, closed.json())
    print(f"R844: Q3 opening {expected_opening}, adjustment {expected_adjustment}, net flow 55.00")
    print("R862: Q3 archived both internal cash transfer lines; missing credit prevented closing")
    print("R889: September variance +125.00%; quarter variance +600.00%; both preserved in archive")


@pytest.mark.integration
async def test_pg_quarter_opening_import_in_archived_report(issuance_pg, pg_book, posting, opening_package):  # noqa: F811
    api, factory = issuance_pg
    api.headers.update({"X-User": "tester", "X-Expected-Principal": "tester"})
    async with factory.begin() as session:
        for table in ("accounting.access_grant", "accounting.account", "accounting.policy"):
            await session.execute(text(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                                       f"(SELECT max(id) FROM {table}))"))
        other = Organization(id=pg_book[0] + 5000, name="Synthetic separate book", unp="999999998")
        session.add(other)
    root, policy = await setup_policy(api, pg_book, normative_verified=True, effective_from="2026-06-01")
    path = root + "/quarters/2026-Q3"

    def entry(source, day, amount, **changes):
        return posting(source, "51", "80", amount, policy_id=policy,
                       document_date=day, operation_date=day, posting_date=day, **changes)

    async def post(document):
        response = await api.post(root + "/entries", json=document.model_dump(mode="json"))
        assert response.status_code == 201, response.text
        return response.json()["id"]

    async def readiness():
        response = await api.get(path + "/financial-closing-readiness", params={"automatic_evidence": True})
        assert response.status_code == 200 and response.json()["status"] == "ready", response.text
        return response.json()

    async def close(review):
        return await api.post(path + "/financial-closing-confirm", json={
            "request_key": str(uuid4()), "expected_basis_digest": review["basis_digest"],
            "automatic_evidence": True,
        })

    def archive(closed):
        assert closed.status_code == 201, closed.text
        return path + f"/financial-closing-history/{closed.json()['receipt_id']}/report"

    opening = entry("synthetic-1c-opening", "2026-07-01", "120.00", opening=True)
    opening_id = await post(opening)
    ordinary_id = await post(entry("synthetic-normal-capital-contribution", "2026-07-05", "30.00"))
    original_path = archive(await close(await readiness()))
    original = await api.get(original_path)
    assert original.status_code == 200, original.text
    assert any(line["entry_id"] == opening_id for line in original.json()["report"]["opening_movements"])
    assert all("opening_import" not in line for line in original.json()["report"]["opening_movements"])

    reopen_path = root + "/periods/2026-09"
    preview = await api.get(reopen_path + "/financial-reopening-preview")
    assert preview.status_code == 200, preview.text
    reopened = await api.post(reopen_path + "/financial-reopening-confirm", json={
        "request_key": str(uuid4()), "reason": "Synthetic quarter reopened after import receipt reconciliation",
        "expected_basis_digest": preview.json()["basis_digest"],
    })
    assert reopened.status_code == 201, reopened.text
    reviewed = await readiness()
    package = opening_package([opening])
    accepted = await api.post(root + "/imports/confirm", json=package)
    assert accepted.status_code == 200, accepted.text
    receipt = accepted.json()
    assert receipt["entry_ids"] == [opening_id]
    refused = await close(reviewed)
    assert refused.status_code == 422 and "Основание изменилось" in refused.text, refused.text

    detail_path = root + f"/imports/{receipt['receipt_id']}"
    source = {"receipt_id": receipt["receipt_id"], "digest": receipt["digest"],
              "source_system": package["source_system"], "cutover_date": "2026-07-01", "detail_path": detail_path}

    def check_report(report):
        for field in ("opening_movements", "balance_movements"):
            assert [line.get("opening_import") for line in report[field] if line["entry_id"] == opening_id] == [
                source, source,
            ]
        ordinary = [line for line in report["movements"] if line["entry_id"] == ordinary_id]
        assert len(ordinary) == 2 and all("opening_import" not in line for line in ordinary)
        for field in ("balance", "pnl", "cashflow"):
            assert report[field] == original.json()["report"][field]

    live = await api.get(root + "/reports", params={"start": "2026-07-01", "end": "2026-09-30"})
    assert live.status_code == 200, live.text
    check_report(live.json())
    detail = await api.get(detail_path)
    assert detail.status_code == 200 and detail.json() == receipt, detail.text
    assert detail.headers["Cache-Control"] == "private, no-store"
    other_path = f"/accounting/organizations/{other.id}/imports/{receipt['receipt_id']}"
    assert (await api.get(other_path)).status_code == 403
    async with factory.begin() as session:
        session.add(AccessGrant(organization_id=other.id, subject="tester", role="reader"))
    assert (await api.get(other_path)).status_code == 404

    current_path = archive(await close(await readiness()))
    assert current_path != original_path
    current = await api.get(current_path)
    assert current.status_code == 200, current.text
    check_report(current.json()["report"])
    assert (await api.get(original_path)).content == original.content


@pytest.mark.parametrize("accounting_pg_revision", ["0378"], indirect=True)
async def test_pg_quarter_opens_exact_manual_document_blocking_closure(issuance_pg, pg_book, posting):  # noqa: F811
    api, factory = issuance_pg
    api.headers.update({"X-User": "tester", "X-Expected-Principal": "tester"})
    async with factory.begin() as session:
        for table in ("accounting.account", "accounting.policy"):
            await session.execute(text(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT max(id) FROM {table}))"))
    root, policy = await setup_policy(api, pg_book, normative_verified=True, effective_from="2026-06-01")
    quarter = root + "/quarters/2026-Q3"
    manual = root + "/manual-documents"
    query = {"automatic_evidence": True}

    def data(day, amount, name):
        return posting(name, "702", "60", amount, policy_id=policy,
                       document_date=day, operation_date=day, posting_date=day).model_dump(mode="json")

    async def create(day, name):
        reply = await api.post(manual, json={"key": str(uuid4()), "posting": data(day, "100.00", name)})
        assert reply.status_code == 201, reply.text
        return reply.json()["id"]

    later = await create("2026-09-20", "synthetic-later-certificate")
    earlier = await create("2026-09-10", "synthetic-earlier-certificate")
    expected = f"{manual}/{earlier}?expected_version=1"
    before = await api.get(quarter + "/financial-closing-readiness", params=query)
    assert before.status_code == 200, before.text
    assert before.json()["months"][2]["source_document"]["detail_path"] == expected

    edited = await api.put(f"{manual}/{earlier}", json={
        "key": str(uuid4()), "expected_version": 1,
        "posting": data("2026-09-10", "120.00", "synthetic-earlier-certificate"),
    })
    assert edited.status_code == 200 and edited.json()["version"] == 2, edited.text
    assert (await api.get(expected)).status_code == 409
    after = await api.get(quarter + "/financial-closing-readiness", params=query)
    assert after.status_code == 200, after.text
    review = after.json()
    assert review["status"] == "blocked"
    assert [(item["month"], item["status"]) for item in review["months"]] == [
        ("2026-07", "ready"), ("2026-08", "ready"), ("2026-09", "blocked"),
    ]
    september = review["months"][2]
    source = september["source_document"]
    assert source == {"kind": "manual_document", "id": earlier, "version": 2, "number": f"БС-{earlier}",
                      "month": "2026-09", "detail_path": f"{manual}/{earlier}?expected_version=2"}
    assert f"БС-{earlier}" in september["blocker"]
    monthly = await api.get(root + "/periods/2026-09/financial-closing-preview", params=query)
    assert monthly.status_code == 200 and monthly.json()["source_document"] == source, monthly.text
    detail = await api.get(source["detail_path"])
    assert detail.status_code == 200 and detail.headers["Cache-Control"] == "private, no-store", detail.text
    assert detail.json()["revisions"][-1]["posting"]["lines"][0]["amount"] == "120.00"
    assert (await api.get(source["detail_path"], headers={"X-User": "outsider"})).status_code == 403

    refused = await api.post(quarter + "/financial-closing-confirm", json={
        "request_key": str(uuid4()), "expected_basis_digest": review["basis_digest"], **query,
    })
    assert refused.status_code == 422, refused.text
    assert (await api.get(quarter + "/financial-closing-history")).json()["receipts"] == []
    posted = await api.post(f"{manual}/{earlier}/post", json={
        "key": str(uuid4()), "expected_version": 2, "digest": detail.json()["revisions"][-1]["digest"],
    })
    assert posted.status_code == 200, posted.text
    remaining = await api.get(quarter + "/financial-closing-readiness", params=query)
    assert remaining.json()["months"][2]["source_document"]["id"] == later
    voided = await api.post(f"{manual}/{later}/void", json={
        "key": str(uuid4()), "expected_version": 1, "reason": "Synthetic document no longer applies",
    })
    assert voided.status_code == 200, voided.text
    ready = await api.get(quarter + "/financial-closing-readiness", params=query)
    assert ready.status_code == 200 and ready.json()["status"] == "ready", ready.text
    close_request = {"request_key": str(uuid4()), "expected_basis_digest": ready.json()["basis_digest"], **query}
    closed = await api.post(quarter + "/financial-closing-confirm", json=close_request)
    assert closed.status_code == 201, closed.text
    archive = await api.get(f"{quarter}/financial-closing-history/{closed.json()['receipt_id']}/report")
    assert archive.status_code == 200 and archive.json()["report"]["pnl"]["expenses"] == "120.00", archive.text
    assert (await api.post(quarter + "/financial-closing-confirm", json=close_request)).json() == closed.json()


async def test_pg_quarter_review_tracks_expense_attribution(issuance_pg, pg_book, posting):  # noqa: F811
    api, factory = issuance_pg
    org = pg_book[0]
    api.headers.update({"X-User": "tester", "X-Expected-Principal": "tester"})
    async with factory.begin() as session:
        for table in ("accounting.account", "accounting.policy"):
            await session.execute(text(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT max(id) FROM {table}))"))
    root, policy = await setup_policy(api, pg_book, normative_verified=True, effective_from="2026-06-01")
    path = root + "/quarters/2026-Q3"
    catalog = await api.post(root + "/expense-catalog/commands", json=CatalogCommand(
        request_key=uuid4(), expected_revision=0, evidence="Synthetic expense catalog", action="template",
    ).model_dump(mode="json"))
    assert catalog.status_code == 200, catalog.text
    first, second = [row["id"] for row in catalog.json()["result"]["articles"][:2]]
    lines = {}
    async with factory.begin() as session:
        for day in ("2026-09-10", "2026-10-01"):
            entry = await service.post(session, org, posting(
                "synthetic-article-effect-" + day, "702", "60", "7.00", policy_id=policy,
                document_date=day, operation_date=day, posting_date=day,
            ), "tester")
            lines[day] = await session.scalar(select(Line.id).where(Line.entry_id == entry.id, Line.side == "debit"))

    async def readiness():
        response = await api.get(path + "/financial-closing-readiness", params={"automatic_evidence": True})
        assert response.status_code == 200 and response.json()["status"] == "ready", response.text
        return response.json()["basis_digest"]

    async def attribute(day, article_id):
        endpoint = root + "/expense-attributions"
        request = {"source_line_id": lines[day], "article_id": article_id, "effective_date": day}
        preview = await api.post(endpoint + "/preview", json=request)
        assert preview.status_code == 200, preview.text
        command = {**request, "request_key": str(uuid4()),
                   "evidence": "Synthetic verified allocation", "explanation": "Synthetic source reviewed",
                   "expected_basis_digest": preview.json()["preview"]["basis_digest"]}
        confirmed = await api.post(endpoint, json=command)
        assert confirmed.status_code == 200, confirmed.text
        assert (await api.post(endpoint, json=command)).json() == confirmed.json()
        return confirmed.json()

    initial = await readiness()
    await attribute("2026-10-01", first)
    assert await readiness() == initial
    await attribute("2026-09-10", first)
    reviewed = await readiness()
    final = await attribute("2026-09-10", second)
    confirm_path = path + "/financial-closing-confirm"
    command = {"request_key": str(uuid4()), "expected_basis_digest": reviewed,
               "automatic_evidence": True, "include_expense_plan_fact": True}
    refused = await api.post(confirm_path, json=command)
    assert refused.status_code == 422 and "Основание изменилось" in refused.text, refused.text
    history = await api.get(path + "/financial-closing-history")
    assert history.status_code == 200 and history.json()["receipts"] == [], history.text
    current = await readiness()
    assert len({initial, reviewed, current}) == 3
    command["expected_basis_digest"] = current
    closed = await api.post(confirm_path, json=command)
    assert closed.status_code == 201, closed.text
    archive = await api.get(f"{path}/financial-closing-history/{closed.json()['receipt_id']}/report")
    assert archive.status_code == 200, archive.text
    september = archive.json()["expense_plan_fact"]["accrual"]["months"]["2026-09"]
    [line] = september["sources"]
    assert (line["line_id"], line["amount"], line["article_id"], line["attribution_digest"]) == (
        lines["2026-09-10"], "7.00", second, final["receipt_digest"],
    )
    assert (await api.post(confirm_path, json=command)).json() == closed.json()


async def test_one_command_closes_three_months_and_replays_original_report(client, db, book, posting):
    org = book[0]
    _, policy = await setup_policy(client, book, normative_verified=True)
    for month in (10, 11, 12):
        await record_income(db, org, posting, policy, f"2026-{month}-03", "40.00", f"sale-{month}")
    command = await reviewed_command(db, org)
    result = await quarter_closing.confirm(db, org, QUARTER, command, "tester")
    await db.commit()

    assert await count(db, FinancialQuarterCloseReceipt) == 1
    assert await count(db, FinancialCloseReceipt) == 3
    assert (await quarter_closing.readiness(db, org, QUARTER))["status"] == "closed"
    assert result.snapshot["report"]["status"] == "closed_periods"
    assert result.snapshot["report"]["pnl"]["profit"] == "120.00"
    assert result.snapshot["report"]["balance"]["difference"] == "0.00"
    for member in result.snapshot["months"]:
        saved = await db.get(FinancialCloseReceipt, member["receipt_id"])
        assert not member["previously_closed"]
        assert saved.month == member["month"]
        assert saved.monthly_entry_id
        assert (saved.annual_entry_id is not None) == (saved.month == "2026-12")
        assert saved.digest == member["receipt_digest"]
        assert saved.command["quarter_request_key"] == str(command.request_key)

    repeat = await quarter_closing.confirm(db, org, QUARTER, command, "tester")
    assert (repeat.id, repeat.digest, repeat.snapshot) == (result.id, result.digest, result.snapshot)
    with pytest.raises(service.AccountingError, match="уже использован"):
        await quarter_closing.confirm(db, org, QUARTER, command, "another-actor")


async def test_saved_report_reads_only_attested_details_and_refuses_summary_only_receipts(client, db, book):
    org = book[0]
    await setup_policy(client, book, normative_verified=True)
    admitted_quantity = {
        "account": "41.2", "title": "Товары", "dimensions": {"warehouse": "W", "sku": "SKU", "lot": "return:1"},
        "quantity": Decimal("1.00"), "side": "debit", "posting_date": date(2026, 10, 2),
    }
    with patch.object(reports, "report_events", return_value=(admitted_quantity,)):
        command = await reviewed_command(db, org)
        receipt = await quarter_closing.confirm(db, org, QUARTER, command, "tester")
    await db.commit()

    legacy_snapshot = deepcopy(receipt.snapshot)
    r69_snapshot = {key: value for key, value in legacy_snapshot.items()
                    if key not in {"input_vat", "output_vat", "depreciation_register", "foreign_trade_register",
                                   "trade_settlements"}}
    del r69_snapshot["report_details"]["cash_opening_adjustment_movements"]
    del legacy_snapshot["report_details"]
    del legacy_snapshot["output_vat"]
    del legacy_snapshot["input_vat"]
    del legacy_snapshot["depreciation_register"]
    del legacy_snapshot["foreign_trade_register"]
    key = str(uuid4())
    legacy = FinancialQuarterCloseReceipt(
        organization_id=org, quarter=QUARTER, request_key=key, actor="tester",
        command={**receipt.command, "request_key": key}, snapshot=legacy_snapshot, digest="",
    )
    legacy.digest = quarter_closing.receipt_digest(legacy)
    key = str(uuid4())
    r69 = FinancialQuarterCloseReceipt(
        organization_id=org, quarter=QUARTER, request_key=key, actor="tester",
        command={**receipt.command, "request_key": key}, snapshot=r69_snapshot, digest="",
    )
    r69.digest = quarter_closing.receipt_digest(r69)
    db.add_all([legacy, r69])
    await db.commit()

    with (patch.object(reports, "report", side_effect=AssertionError("Unexpected live report")),
          patch.object(trade_settlement_report, "report", side_effect=AssertionError("Unexpected live settlements")),
          patch.object(fixed_assets, "quarter_depreciation_register", side_effect=AssertionError("Unexpected register read")),
          patch.object(foreign_trade_register, "register_rows", side_effect=AssertionError("Unexpected live trade register")),
          patch.object(input_vat_register, "register_rows", side_effect=AssertionError("Unexpected live input VAT")),
          patch.object(output_vat_register, "worksheet", side_effect=AssertionError("Unexpected live VAT"))):
        frozen = await quarter_closing.saved_report(db, org, QUARTER, receipt.id)
        assert frozen["digest"] == receipt.digest
        assert frozen["report"]["organization_id"] == org
        [retained_quantity] = frozen["report"]["trial_balance"]
        assert retained_quantity["account"] == admitted_quantity["account"]
        assert retained_quantity["dimensions"] == admitted_quantity["dimensions"]
        assert retained_quantity["debit"] == retained_quantity["closing"] == "0.00"
        assert retained_quantity["quantity_debit"] == retained_quantity["quantity_closing"] == "1.000000"
        assert (frozen["output_vat"]["start"], frozen["output_vat"]["end"],
                frozen["output_vat"]["rows"]) == ("2026-10-01", "2026-12-31", [])
        assert (frozen["input_vat"]["start"], frozen["input_vat"]["end"],
                frozen["input_vat"]["rows"]) == ("2026-10-01", "2026-12-31", [])
        assert frozen["depreciation_register"] == {
            "rows": [], "amount_by_month": dict.fromkeys(("2026-10", "2026-11", "2026-12"), "0.00"),
            "amount": "0.00",
        }
        assert (frozen["foreign_trade_register"]["start"], frozen["foreign_trade_register"]["end"],
                frozen["foreign_trade_register"]["rows"]) == ("2026-10-01", "2026-12-31", [])
        assert "expense_plan_fact" not in frozen and "include_expense_plan_fact" not in receipt.command
        old = await quarter_closing.saved_report(db, org, QUARTER, r69.id)
        assert not old.keys() & {"input_vat", "output_vat", "depreciation_register", "foreign_trade_register",
                                 "trade_settlements"}
        assert frozen["trade_settlements"]["rows"] == []
        assert "cash_opening_adjustment_movements" not in old["report"]
        assert await quarter_closing.saved_report(db, org + 1, QUARTER, receipt.id) is None
        assert await quarter_closing.saved_report(db, org, "2026-Q3", receipt.id) is None
        with pytest.raises(service.AccountingError, match="только итоговые суммы"):
            await quarter_closing.saved_report(db, org, QUARTER, legacy.id)
        assert quarter_closing.result(legacy)["report"] == quarter_closing.result(receipt)["report"]
        for key, change in (
            ("report_details", {"trial_balance": [{**retained_quantity, "quantity_closing": "2.000000"}]}),
            ("input_vat", {"totals_by_status": {"eligible": "99.99"}}),
            ("depreciation_register", {"amount": "99.99"}),
            ("foreign_trade_register", {"rows": [{"id": 1}]}),
            ("output_vat", {"totals": {"debit": "99.99"}}),
        ):
            tampered_snapshot = deepcopy(receipt.snapshot)
            tampered_snapshot[key].update(change)
            tampered = FinancialQuarterCloseReceipt(
                id=receipt.id, organization_id=org, quarter=QUARTER, request_key=receipt.request_key,
                actor=receipt.actor, command=receipt.command, snapshot=tampered_snapshot, digest=receipt.digest,
            )
            with patch.object(db, "scalar", return_value=tampered):
                with pytest.raises(service.AccountingError, match="целостность"):
                    await quarter_closing.saved_report(db, org, QUARTER, receipt.id)


async def test_quarter_accepts_costing_review_after_earlier_month_transfer(client, db, book, posting):
    org = book[0]
    _, policy = await setup_policy(client, book, normative_verified=True)
    await record_income(db, org, posting, policy, "2026-10-03", "40.00", "october-sale")
    await record_income(db, org, posting, policy, "2026-11-03", "20.00", "november-sale")
    november = await db.scalar(select(Period).where(Period.organization_id == org, Period.month == "2026-11"))
    original_generation = november.generation
    proof = await late_cost_receipts.review_for_close(db, org, november.month, None)
    command = await reviewed_command(db, org)
    command.late_cost_review_digests = {november.month: proof["digest"]}

    receipt = await quarter_closing.confirm(db, org, QUARTER, command, "tester")
    await db.commit()

    october_id, november_id, _ = (row["receipt_id"] for row in receipt.snapshot["months"])
    october_receipt = await db.get(FinancialCloseReceipt, october_id)
    november_receipt = await db.get(FinancialCloseReceipt, november_id)
    assert october_receipt.monthly_entry_id is not None
    assert november_receipt.snapshot["preview"]["period_generation"] > original_generation
    assert november_receipt.snapshot["late_cost_review"] == proof


async def test_second_month_failure_rolls_back_first_month_and_stale_review_is_rejected(client, db, book, posting):
    org = book[0]
    _, policy = await setup_policy(client, book, normative_verified=True)
    await record_income(db, org, posting, policy, "2026-10-03", "40.00", "october-sale")
    command = await reviewed_command(db, org)
    command.month_evidence["2026-11"].pop("bank")
    baseline = await quarter_closing.readiness(db, org, QUARTER)

    with pytest.raises(service.AccountingError, match="Evidence required for every closing step"):
        await quarter_closing.confirm(db, org, QUARTER, command, "tester")
    # Even if an internal caller commits after handling the validation error, no month is written.
    await db.commit()
    assert await count(db, Entry) == 1
    assert await count(db, FinancialCloseReceipt) == 0
    assert await count(db, FinancialQuarterCloseReceipt) == 0
    assert await quarter_closing.readiness(db, org, QUARTER) == baseline

    await record_income(db, org, posting, policy, "2026-11-03", "20.00", "november-sale")
    with pytest.raises(service.AccountingError, match="Основание изменилось"):
        await quarter_closing.confirm(db, org, QUARTER, command, "tester")


@pytest.mark.parametrize("register,method", [
    (input_vat_register, "register_rows"),
    (output_vat_register, "worksheet"),
    (foreign_trade_register, "register_rows"),
    (trade_settlement_report, "report"),
])
async def test_register_snapshot_failure_rolls_back_the_quarter(client, db, book, posting, register, method):
    org = book[0]
    _, policy = await setup_policy(client, book, normative_verified=True)
    await record_income(db, org, posting, policy, "2026-10-03", "40.00", "october-sale")
    command = await reviewed_command(db, org)

    with patch.object(register, method, side_effect=service.AccountingError("Register unavailable")):
        with pytest.raises(service.AccountingError, match="Register unavailable"):
            await quarter_closing.confirm(db, org, QUARTER, command, "tester")
    await db.commit()
    assert await count(db, Entry) == 1
    assert await count(db, FinancialCloseReceipt) == await count(db, FinancialQuarterCloseReceipt) == 0
    assert (await reviewed_command(db, org)).expected_basis_digest == command.expected_basis_digest


async def test_keeps_existing_month_and_receipt_history_after_reopening(client, db, book, posting):
    org = book[0]
    _, policy = await setup_policy(client, book, normative_verified=True)
    await record_income(db, org, posting, policy, "2026-10-03", "40.00", "october-sale")
    _, original_october = await close(db, org)
    command = await reviewed_command(db, org)
    original = await quarter_closing.confirm(db, org, QUARTER, command, "tester")
    await db.commit()
    assert original.snapshot["months"][0] == {
        "month": "2026-10", "receipt_id": original_october.id,
        "receipt_digest": original_october.digest, "previously_closed": True,
    }
    await closing_commands.reopen(db, org, "2026-11", FinancialReopenInput(
        request_key=uuid4(), reason="Synthetic November correction"), "tester")
    await db.commit()
    await record_income(db, org, posting, policy, "2026-11-20", "15.00", "november-correction")
    historical = await quarter_closing.confirm(db, org, QUARTER, command, "tester")
    assert historical.digest == original.digest
    assert historical.snapshot["report"]["pnl"]["profit"] == "40.00"
    corrected = await reviewed_command(db, org)
    current = await quarter_closing.confirm(db, org, QUARTER, corrected, "tester")
    await db.commit()
    assert current.id != original.id
    assert current.snapshot["report"]["pnl"]["profit"] == "55.00"
    assert current.snapshot["months"][0] == original.snapshot["months"][0]
    assert {member["receipt_id"] for member in current.snapshot["months"][1:]}.isdisjoint(
        member["receipt_id"] for member in original.snapshot["months"][1:])
    assert await count(db, FinancialQuarterCloseReceipt) == 2


@pytest.mark.integration
@pytest.mark.parametrize("accounting_pg_revision", ["0267", "0270"], indirect=True)
async def test_quarter_finalization_migration_supports_existing_close_schema(
    pg_factory, accounting_pg_revision,  # noqa: F811
):
    async with pg_factory() as session:
        if accounting_pg_revision == "0270":
            assert await quarter_closing._can_finalize_closed_months(session)
            return

        assert not await quarter_closing._can_finalize_closed_months(session)
        posting_validator = text("""
            SELECT pg_get_functiondef('accounting.validate_quarter_close_packet(integer)'::regprocedure)
        """)
        original_validator = await session.scalar(posting_validator)
        revision = "0268_quarter_finalization.py"

        await run_migration(session, revision, "upgrade")
        assert await quarter_closing._can_finalize_closed_months(session)
        await run_migration(session, revision, "downgrade")
        assert not await quarter_closing._can_finalize_closed_months(session)
        assert await session.scalar(posting_validator) == original_validator
        await run_migration(session, revision, "upgrade")
        assert await quarter_closing._can_finalize_closed_months(session)
        await session.commit()


@pytest.mark.integration
async def test_finalize_already_closed_months_and_preserve_both_quarter_reports(
    pg_factory, pg_book, posting,  # noqa: F811
):
    quarter = "2026-Q3"
    org = pg_book[0]
    months = quarter_closing.quarter_months(quarter)
    policy = 2010

    async with pg_factory() as session:
        accounts = (("701", "income"), ("703", "income"), ("704", "equity"), ("44", "expense"))
        for idx, (code, category) in enumerate(accounts, 2010):
            session.add(Account(id=idx, organization_id=org, code=code, title=f"Test {code}", category=category,
                required_dimensions=["department"] if code == "701" else [], valid_from=date(2026, 1, 1),
                currency_tracking=False, quantity_tracking=False, cash=False, normative_ref="Synthetic only"))
        session.add(Policy(id=policy, organization_id=org, effective_from=date(2026, 6, 1),
            reference="Synthetic closing policy", inventory_method="specific", allocation_basis="direct_cost",
            depreciation_method="straight_line", normative_reference="Synthetic policy verification",
            normative_verified=True, approved_by="tester",
            financial_closing={"monthly_accounts": ["701", "44"], "result_account": "703",
                               "retained_earnings_account": "704", "year_end_month": 12,
                               "result_dimensions": {}, "retained_dimensions": {},
                               "opening_balance_treatment": "include", "reference": "Synthetic closing instructions"},
        ))
        await session.commit()

        catalog_receipt = await expenses.execute(session, org, "tester", "catalog", CatalogCommand(
            request_key=uuid4(), expected_revision=0, action="template", evidence="Synthetic expense catalog",
        ))
        catalog = catalog_receipt["result"]
        article = catalog["articles"][0]["id"]

        async def budget(revision, amount, *, approve, basis="accrual"):
            draft = await expenses.execute(session, org, "tester", "budget", BudgetCommand(
                request_key=uuid4(), expected_revision=revision, expected_catalog_revision=catalog["revision"],
                evidence="Synthetic quarter budget", year=2026, currency="BYN", basis=basis,
                lines=[{"article_id": article, "months": [None] * 8 + [amount] + [None] * 3}],
            ))
            if approve:
                saved = await expenses.approve(session, org, "tester", BudgetApprovalCommand(
                    request_key=uuid4(), budget_id=draft["result"]["id"], expected_revision=revision + 1,
                    evidence="Synthetic budget approval",
                ))
                return saved["result"]

        first_budget = await budget(0, "25.00", approve=True)
        expense_data = posting("carrier-invoice", policy_id=policy, document_date="2026-09-16",
            operation_date="2026-09-16", posting_date="2026-09-16", lines=[
                {"account": "44", "side": "debit", "amount": "20.00", "dimensions": {"expense_article_id": str(article)}},
                {"account": "60", "side": "credit", "amount": "20.00"},
            ])
        expense_entry = await service.post(session, org, expense_data, "tester")
        expense_line = await session.scalar(select(Line).where(Line.entry_id == expense_entry.id, Line.side == "debit"))
        await session.commit()
        monthly_ids = []
        for month in months:
            await record_income(session, org, posting, policy, month + "-03", "40.00", f"income-{month}")
            _, monthly = await close(session, org, month)
            monthly_ids.append(monthly.id)

        ready = await quarter_closing.readiness(session, org, quarter)
        pending = await session.begin_nested()
        try:
            row = await service.receive(session, org, "late-test-document", months[0], {"synthetic": True})
            review = await quarter_closing.readiness(session, org, quarter)
            assert review["status"] == "blocked" and "Не проведено" in review["blocker"]
            assert review["blocking_month"] == months[0]
            assert review["source_document"] == {
                "kind": "accounting_inbox", "id": row.id, "event_key": row.event_key, "month": months[0],
                "detail_path": f"/accounting/organizations/{org}/inbox?inbox_id={row.id}",
            }
            with pytest.raises(service.AccountingError, match="Основание изменилось"):
                await quarter_closing.confirm(session, org, quarter, FinancialQuarterCloseInput(
                    request_key=uuid4(), expected_basis_digest=ready["basis_digest"], month_evidence={}), "tester")
            assert await count(session, FinancialQuarterCloseReceipt) == 0
        finally:
            await pending.rollback()

        async def finalize():
            review = await quarter_closing.readiness(session, org, quarter)
            assert review["status"] == "ready" and all(row["status"] == "closed" for row in review["months"])
            command = FinancialQuarterCloseInput(request_key=uuid4(), expected_basis_digest=review["basis_digest"],
                                                 month_evidence={}, include_expense_plan_fact=True)
            before = [await count(session, model) for model in (Entry, FinancialCloseReceipt, Period)]
            receipt = await quarter_closing.confirm(session, org, quarter, command, "tester")
            await session.commit()
            assert [await count(session, model) for model in (Entry, FinancialCloseReceipt, Period)] == before
            assert all(row["previously_closed"] for row in receipt.snapshot["months"])
            return command, receipt

        initial_command, original = await finalize()
        assert [row["receipt_id"] for row in original.snapshot["months"]] == monthly_ids
        assert original.snapshot["report"]["pnl"]["profit"] == "100.00"
        frozen = await quarter_closing.saved_report(session, org, quarter, original.id)
        plan_fact = frozen["expense_plan_fact"]
        assert plan_fact["accrual"]["approved_budget"] == first_budget
        september = plan_fact["accrual"]["months"]["2026-09"]
        assert september["amount"] == "20.00" and september["coverage"] == "complete"
        assert september["sources"] == [{
            "entry_id": expense_entry.id, "entry_digest": expense_entry.digest, "line_id": expense_line.id,
            "source": "carrier-invoice", "source_version": 1, "article_id": article, "amount": "20.00",
            "attribution_id": None, "attribution_digest": None,
        }]
        page = await expenses.actual_sources(session, org, 2026, 9, "accrual", article)
        assert page["items"] == [{**september["sources"][0], "posting_date": "2026-09-16", "side": "debit"}]
        assert page["next_after_line_id"] is None
        assert plan_fact["cash"]["approved_budget"] is None
        assert plan_fact["cash"]["months"]["2026-09"]["amount"] is None
        assert plan_fact["accrual"]["months"]["2026-07"]["amount"] is None
        closed = await quarter_closing.readiness(session, org, quarter)
        assert closed["status"] == "closed" and closed["quarter_receipt_id"] == original.id
        with pytest.raises(DBAPIError, match="Cannot remove quarter finalization with saved receipts"):
            async with session.begin_nested():
                await run_migration(session, "0268_quarter_finalization.py", "downgrade")
        with pytest.raises(service.AccountingError, match="уже закрыт"):
            await quarter_closing.confirm(session, org, quarter, FinancialQuarterCloseInput(
                request_key=uuid4(), expected_basis_digest=closed["basis_digest"], month_evidence={}), "tester")
        await session.rollback()
        original = await session.get(FinancialQuarterCloseReceipt, closed["quarter_receipt_id"])

        for corrupt in (False, True):
            key = str(uuid4())
            forged = FinancialQuarterCloseReceipt(organization_id=org, quarter=quarter, request_key=key, actor="tester",
                command={**original.command, "request_key": key}, snapshot=deepcopy(original.snapshot), digest="")
            if corrupt:
                forged.snapshot["months"][2]["receipt_id"] = monthly_ids[1]
            forged.digest = quarter_closing.receipt_digest(forged)
            error = "three exact active monthly receipts" if corrupt else "already exists"
            with pytest.raises(DBAPIError, match=error):
                async with session.begin_nested():
                    session.add(forged)
                    await session.flush()
                    await session.execute(text("SET CONSTRAINTS accounting.verify_quarter_close_receipt IMMEDIATE"))
        await session.rollback()

        old_digest = (await session.get(FinancialQuarterCloseReceipt, closed["quarter_receipt_id"])).digest
        await closing_commands.reopen(session, org, months[-1], FinancialReopenInput(
            request_key=uuid4(), reason="Synthetic correction after finalization"), "tester")
        await session.commit()
        assert not (await quarter_closing.history(session, org, quarter))["receipts"][0]["active"]
        await record_income(session, org, posting, policy, months[-1] + "-20", "15.00", "correction")
        _, corrected_month = await close(session, org, months[-1])
        reviewed_old_plan = await quarter_closing.readiness(session, org, quarter)
        next_budget = await budget(1, "30.00", approve=True)
        await session.commit()

        async def reject_stale_budget(review):
            with pytest.raises(service.AccountingError, match="Основание изменилось"):
                await quarter_closing.confirm(session, org, quarter, FinancialQuarterCloseInput(
                    request_key=uuid4(), expected_basis_digest=review["basis_digest"],
                    month_evidence={}, include_expense_plan_fact=True,
                ), "tester")
            assert await count(session, FinancialQuarterCloseReceipt) == 1

        await reject_stale_budget(reviewed_old_plan)
        reviewed_without_cash = await quarter_closing.readiness(session, org, quarter)
        cash_budget = await budget(0, "12.00", approve=True, basis="cash")
        await session.commit()
        await reject_stale_budget(reviewed_without_cash)
        reviewed_approvals = await quarter_closing.readiness(session, org, quarter)
        await budget(2, "45.00", approve=False)
        await session.commit()
        assert (await quarter_closing.readiness(session, org, quarter))["basis_digest"] == reviewed_approvals["basis_digest"]
        _, corrected = await finalize()
        archived = await quarter_closing.confirm(session, org, quarter, initial_command, "tester")
        assert archived.digest == old_digest and archived.snapshot["report"]["pnl"]["profit"] == "100.00"
        assert (await quarter_closing.saved_report(session, org, quarter, archived.id))["expense_plan_fact"] == plan_fact
        assert corrected.snapshot["expense_plan_fact"]["accrual"]["approved_budget"] == next_budget
        assert corrected.snapshot["expense_plan_fact"]["cash"]["approved_budget"] == cash_budget
        assert [row["receipt_id"] for row in corrected.snapshot["months"]] == [*monthly_ids[:2], corrected_month.id]
        assert corrected.snapshot["report"]["pnl"]["profit"] == "115.00"
        assert corrected.snapshot["report"]["balance"]["difference"] == "0.00"
        entries = (await quarter_closing.history(session, org, quarter))["receipts"]
        assert [(row["receipt_id"], row["active"]) for row in entries] == [(corrected.id, True), (archived.id, False)]

        await closing_commands.reopen(session, org, months[-1], FinancialReopenInput(
            request_key=uuid4(), reason="Synthetic mixed quarter confirmation"), "tester")
        await session.commit()
        review = await quarter_closing.readiness(session, org, quarter)
        assert review["status"] == "ready"
        assert [row["status"] for row in review["months"]] == ["closed", "closed", "ready"]
        mixed = await quarter_closing.confirm(session, org, quarter, FinancialQuarterCloseInput(
            request_key=uuid4(), expected_basis_digest=review["basis_digest"],
            month_evidence={months[-1]: {step: "Synthetic reviewed control" for step in service.CLOSE_STEPS}},
        ), "tester")
        await session.commit()
        assert [row["previously_closed"] for row in mixed.snapshot["months"]] == [True, True, False]
        assert mixed.snapshot["report"]["pnl"]["profit"] == "115.00"
        assert "expense_plan_fact" not in mixed.snapshot


async def setup_fx_closing_policy(session, org_id):
    policy_id = 2001
    for account_id, (code, category) in enumerate(
        (("91.1", "income"), ("91.2", "expense"), ("99", "income"), ("84", "equity")), start=2001,
    ):
        session.add(Account(
            id=account_id, organization_id=org_id, code=code, title=f"Synthetic {code}",
            valid_from=date(2026, 1, 1), category=category, required_dimensions=[],
            currency_tracking=False, quantity_tracking=False, cash=False, normative_ref="Synthetic",
        ))
    if await session.scalar(select(Currency.code).where(Currency.code == "USD")) is None:
        session.add(Currency(code="USD", title="Synthetic USD"))
    session.add(Policy(
        id=policy_id, organization_id=org_id, effective_from=date(2026, 2, 1),
        reference="Synthetic FX quarterly policy", inventory_method="specific", allocation_basis="direct_cost",
        depreciation_method="straight_line", normative_reference="Synthetic reviewed policy",
        normative_verified=True, approved_by="tester",
        currency_revaluation={"monetary_accounts": ["51", "60"], "gain_account": "91.1",
                              "loss_account": "91.2", "reference": "Synthetic FX instructions"},
        financial_closing={"monthly_accounts": ["91.1", "91.2"], "result_account": "99",
                           "retained_earnings_account": "84", "year_end_month": 12,
                           "result_dimensions": {}, "retained_dimensions": {}, "opening_balance_treatment": "include",
                           "reference": "Synthetic closing instructions"},
    ))
    await session.commit()
    return policy_id


async def post_fx_cash(session, org_id, policy_id, on, source, *, reverse=False):
    posting = _foreign_posting(policy_id, source=source)
    posting.document_date = posting.operation_date = posting.posting_date = on
    posting.lines[0].account = "51"
    posting.lines[0].cash_activity = "operating"
    for line in posting.lines:
        line.rate_date = on
        if reverse:
            line.side = "credit" if line.side == "debit" else "debit"
    await service.post(session, org_id, posting, "tester")
    await session.commit()


async def run_fx_quarter_acceptance(session, org_id):
    quarter = "2026-Q3"
    policy_id = await setup_fx_closing_policy(session, org_id)

    async def cash(on, source, *, reverse=False):
        await post_fx_cash(session, org_id, policy_id, on, source, reverse=reverse)

    async def valuation(on, rate, scope, correction_reference=None):
        month = on.strftime("%Y-%m")
        period = await service.period_for(session, org_id, month)
        return FxRevaluationInput(
            request_key=uuid4(), policy_id=policy_id, posting_date=on, expected_generation=period.generation,
            scope=scope, evidence="Synthetic checked valuation", correction_reference=correction_reference,
            rates=[{"currency": "USD", "rate": rate, "rate_scale": 1, "rate_date": on,
                    "rate_source": "Synthetic documented closing rate"}],
        )

    async def value(on, rate, *, correction_reference=None, expected_projection=None, correction_input=None):
        month = on.strftime("%Y-%m")
        results = {}
        for scope in ("cash", "noncash"):
            data = correction_input if scope == "cash" else None
            if data is None:
                data = await valuation(on, rate, scope, correction_reference if scope == "cash" else None)
            if data.correction_reference:
                with pytest.raises(service.AccountingError, match="later movement"):
                    await fx_revaluation.preview(session, org_id, month, data.model_copy(
                        update={"correction_reference": None},
                    ))
            plan = await fx_revaluation.preview(session, org_id, month, data)
            if data.correction_reference:
                assert plan["basis"]["correction"]["reference"] == correction_reference
                assert plan["basis"]["correction"]["later_cash_projection"] == expected_projection
            confirmation = FxRevaluationConfirmInput(
                **data.model_dump(), basis_digest=plan["basis_digest"], digest=plan["digest"],
            )
            receipt = await fx_revaluation.confirm(session, org_id, month, confirmation, "tester")
            results[scope] = {"receipt_id": receipt.id, "receipt_digest": receipt.digest, "entry_id": receipt.entry_id}
            await session.commit()
            if data.correction_reference:
                count = await session.scalar(select(func.count(FxRevaluationReceipt.id)))
                replayed = await fx_revaluation.confirm(session, org_id, month, confirmation, "tester")
                assert replayed.id == receipt.id
                assert await session.scalar(select(func.count(FxRevaluationReceipt.id))) == count
        return results

    async def review():
        return await quarter_closing.readiness(session, org_id, quarter)

    def command(checked):
        return FinancialQuarterCloseInput(
            request_key=uuid4(), expected_basis_digest=checked["basis_digest"],
            month_evidence={row["month"]: {step: "Synthetic reviewed control" for step in service.CLOSE_STEPS}
                            for row in checked["months"] if row["status"] != "closed"},
        )

    july, august, september = date(2026, 7, 31), date(2026, 8, 31), date(2026, 9, 30)
    await cash(date(2026, 7, 3), "fx-july")
    initial = await review()
    assert initial["months"][0]["status"] == "blocked"
    assert "31.07.2026" in initial["months"][0]["blocker"]
    with pytest.raises(service.ClosingSourceBlocked, match="FX valuation"):
        await service.validate_close_sources(session, org_id, "2026-07")
    july_receipts = await value(july, "3.00")
    assert all(receipt["entry_id"] is None for receipt in july_receipts.values())
    checked = await review()
    assert checked["months"][0]["fx_valuation"]["receipts"] == july_receipts
    assert "31.08.2026" in checked["months"][1]["blocker"]
    plan = await financial_closing.preview(session, org_id, "2026-07")
    single = FinancialCloseInput(
        request_key=uuid4(), expected_basis_digest=plan["basis_digest"], expected_generation=plan["period_generation"],
        expected_fx_valuation_digest=plan["fx_valuation_digest"],
        evidence={step: "Synthetic reviewed control" for step in service.CLOSE_STEPS},
    )
    await value(july, "3.00")
    updated_plan = await financial_closing.preview(session, org_id, "2026-07")
    assert updated_plan["basis_digest"] == plan["basis_digest"]
    assert updated_plan["fx_valuation_digest"] != plan["fx_valuation_digest"]
    with pytest.raises(service.AccountingError, match="Подтверждение валютной переоценки изменилось"):
        await closing_commands.confirm(session, org_id, "2026-07", single, "tester")
    await value(august, "3.10")
    assert (await review())["months"][1]["status"] == "ready"
    async with session.begin_nested() as ambiguous:
        await service.post(session, org_id, PostingInput(
            source="august-ambiguous-byn", source_version=1, operation="manual", policy_id=policy_id,
            document_date=august, operation_date=august, posting_date=august,
            rule_version="synthetic", explanation="Synthetic BYN on FX cash position",
            lines=[{"account": "51", "amount": "20.00", "side": "debit", "cash_activity": "operating"},
                   {"account": "60", "amount": "20.00", "side": "credit"}],
        ), "tester")
        assert "BYN" in (await review())["months"][1]["blocker"]
        with pytest.raises(service.ClosingSourceBlocked, match="FX valuation"):
            await service.validate_close_sources(session, org_id, "2026-08")
        await ambiguous.rollback()

    await cash(august, "fx-august-in")
    await cash(august, "fx-august-out", reverse=True)
    assert (await review())["months"][1]["status"] == "blocked"
    await value(august, "3.10")
    october = date(2026, 10, 10)
    bank_in = PostingInput(
        source="fx-october-doc", source_version=1, operation="manual", policy_id=policy_id,
        document_date=october, operation_date=october, posting_date=october, rule_version="manual-v1",
        explanation="Synthetic October bank source",
        lines=[
            {"account": "51", "side": "debit", "cash_activity": "operating", "currency": "USD",
             "original_amount": "20.00", "amount": "64.00", "rate": "3.20", "rate_scale": 1,
             "rate_date": october, "rate_source": "Synthetic October documented rate"},
            {"account": "80", "side": "credit", "amount": "64.00"},
        ],
    )
    async def post_manual(posting):
        document = await manual_documents.create(session, org_id, manual_documents.ManualDocumentCreate(
            key=uuid4(), posting=posting,
        ), "tester", "chief")
        return await manual_documents.post(session, org_id, document["id"], manual_documents.ManualDocumentPost(
            key=uuid4(), expected_version=1, digest=document["revisions"][0]["digest"],
        ), "tester", "chief")

    later_receipt = await post_manual(bank_in)
    await session.commit()
    later_entry = await session.get(Entry, later_receipt["entry_id"])
    later_cash = await session.scalar(select(Line).where(Line.entry_id == later_entry.id, Line.cash.is_(True)))
    projection = {
        **fx_revaluation._source_fact(later_entry, later_cash),
        "document_id": later_receipt["document_id"], "document_version": 1, "document_digest": later_entry.digest,
        "original_balance": "120.00", "book_balance": "384.00", "rate": format(later_cash.rate, "f"),
        "rate_scale": 1, "rate_date": october.isoformat(), "rate_source": "Synthetic October documented rate",
    }
    correction = await valuation(september, "3.20", "cash", "БС-0630, учебный досчёт")
    correction_plan = await fx_revaluation.preview(session, org_id, "2026-09", correction)
    async with session.begin_nested() as unverifiable:
        await service.post(session, org_id, bank_in.model_copy(update={"source": "october-without-document"}), "tester")
        with pytest.raises(service.AccountingError, match="individual reconciliation"):
            await fx_revaluation.preview(session, org_id, "2026-09", correction)
        await unverifiable.rollback()
    async with session.begin_nested() as concurrent:
        await post_manual(bank_in.model_copy(update={"source": "october-after-review"}))
        with pytest.raises(service.AccountingError, match="basis changed"):
            await fx_revaluation.confirm(session, org_id, "2026-09", FxRevaluationConfirmInput(
                **correction.model_dump(), basis_digest=correction_plan["basis_digest"], digest=correction_plan["digest"],
            ), "tester")
        await concurrent.rollback()
    async with session.begin_nested() as full_withdrawal:
        withdrawal = bank_in.model_dump(mode="json")
        withdrawal["source"] = "october-full-withdrawal"
        withdrawal["lines"][0].update(side="credit", original_amount="120.00", amount="374.00", rate="3.116667")
        withdrawal["lines"][1].update(side="debit", amount="374.00")
        await post_manual(PostingInput.model_validate(withdrawal))
        with pytest.raises(service.AccountingError, match="settlement reconciliation"):
            await fx_revaluation.preview(session, org_id, "2026-09", correction)
        await full_withdrawal.rollback()
    async def record_october(on, rate, scope):
        data = await valuation(on, rate, scope)
        plan = await fx_revaluation.preview(session, org_id, "2026-10", data)
        result = await fx_revaluation.confirm(session, org_id, "2026-10", FxRevaluationConfirmInput(
            **data.model_dump(), basis_digest=plan["basis_digest"], digest=plan["digest"],
        ), "tester")
        await session.commit()
        return result

    october_mid, october_end = date(2026, 10, 15), date(2026, 10, 31)
    mid_receipt = await record_october(october_mid, "3.30", "cash")
    end_receipt = await record_october(october_end, "3.40", "cash")
    october_originals = {row.id: (row.digest, row.snapshot) for row in (mid_receipt, end_receipt)}
    with pytest.raises(service.AccountingError, match="basis changed"):
        await fx_revaluation.confirm(session, org_id, "2026-09", FxRevaluationConfirmInput(
            **correction.model_dump(), basis_digest=correction_plan["basis_digest"], digest=correction_plan["digest"],
        ), "tester")
    repaired = await fx_revaluation.preview(session, org_id, "2026-09", correction)
    steps = repaired["basis"]["correction"]["later_revaluations"]
    assert [step["source_receipt_id"] for step in steps] == [mid_receipt.id, end_receipt.id]
    assert [row["delta"] for row in steps[0]["adjustments"]] == ["-10.00"]
    assert steps[1]["adjustments"] == []
    review_basis = repaired["basis"]["correction"]["review"]
    position, = review_basis["positions"]
    assert (position["book_balance"], position["revalued_balance"], position["delta"]) == ("310.00", "320.00", "10.00")
    start_of_october, end_of_october = review_basis["later_revaluations"]
    assert start_of_october["source_receipt"]["request_key"] == mid_receipt.request_key
    assert end_of_october["source_receipt"] == {
        "id": end_receipt.id, "request_key": end_receipt.request_key, "digest": end_receipt.digest,
    }
    ending, = end_of_october["positions"]
    assert (ending["book_balance"], ending["revalued_balance"], ending["delta"]) == ("408.00", "408.00", "0.00")
    assert ending["rate"]["rate"] == "3.40"
    repair_input = FxRevaluationConfirmInput(
        **correction.model_dump(), basis_digest=repaired["basis_digest"], digest=repaired["digest"],
    )
    if session.bind.dialect.name == "postgresql":
        async def reject_untrusted_plan(plan, message):
            plan["basis_digest"] = fx_revaluation._digest(plan["basis"])
            forged = repair_input.model_copy(update={"basis_digest": plan["basis_digest"], "digest": plan["digest"]})
            async with session.begin_nested() as partial:
                await fx_revaluation._record(session, org_id, "2026-09", forged, "tester", None, plan)
                with pytest.raises(DBAPIError, match=message):
                    await session.execute(text(
                        "SET CONSTRAINTS accounting.guard_cash_fx_recalculation_batch IMMEDIATE",
                    ))
                await partial.rollback()

        omitted = deepcopy(repaired)
        omitted["basis"]["correction"].pop("later_revaluations")
        await reject_untrusted_plan(omitted, "must include each current dependent date")
        omitted["basis"]["source_lines"] = []
        await reject_untrusted_plan(omitted, "must include each ledger position")
        repeated = deepcopy(repaired)
        items = repeated["basis"]["correction"]["later_revaluations"]
        items[1]["request_key"] = items[0]["request_key"]
        await reject_untrusted_plan(repeated, "requires a distinct request for each dependent date")
        unposted = deepcopy(repaired)
        unposted["posting_document"] = unposted["basis"]["posting"] = None
        await reject_untrusted_plan(unposted, "requires its complete reviewed posting")
        await reject_untrusted_plan(deepcopy(repaired), "batch is incomplete")

    async def reject_final_step(*args):
        await record_dependent(*args)
        if args[2]["posting_date"] == october_end.isoformat():
            raise service.AccountingError("Synthetic failure after final valuation")

    record_dependent = fx_revaluation._record_dependent
    count_before = await session.scalar(select(func.count(FxRevaluationReceipt.id)))
    entries_before = await session.scalar(select(func.count(Entry.id)))
    with patch.object(fx_revaluation, "_record_dependent", new=reject_final_step):
        with pytest.raises(service.AccountingError, match="failure after final valuation"):
            await fx_revaluation.confirm(session, org_id, "2026-09", repair_input, "tester")
    assert await session.scalar(select(func.count(FxRevaluationReceipt.id))) == count_before
    assert await session.scalar(select(func.count(Entry.id))) == entries_before

    september_receipts = await value(september, "3.20", correction_reference="БС-0630, учебный досчёт",
                                     expected_projection=[projection], correction_input=correction)
    recorded = await session.get(FxRevaluationReceipt, september_receipts["cash"]["receipt_id"])
    assert recorded.snapshot["basis"]["correction"]["review"] == review_basis
    exact_end = await session.scalar(select(FxRevaluationReceipt).where(
        FxRevaluationReceipt.organization_id == org_id, FxRevaluationReceipt.request_key == end_of_october["request_key"],
    ))
    assert exact_end.entry_id is None and exact_end.snapshot["basis"]["reviewed_positions"] == [ending]
    await record_october(october_end, "3.40", "noncash")
    october_cash = await fx_cash_position.position(
        session, org_id, as_of=october, account_code="51", dimensions={}, currency="USD",
    )
    assert (october_cash["original_balance"], october_cash["book_balance"]) == ("120.00", "384.00")
    for on, expected in ((october_mid, "396.00"), (date(2026, 10, 30), "396.00"), (october_end, "408.00")):
        cash_position = await fx_cash_position.position(
            session, org_id, as_of=on, account_code="51", dimensions={}, currency="USD",
        )
        assert (cash_position["original_balance"], cash_position["book_balance"]) == ("120.00", expected)
    october_report = await reports.report(session, org_id, date(2026, 10, 1), october_end)
    assert october_report["cashflow_ledger"]["external_net"] == "64.00"
    assert october_report["cashflow_ledger"]["exchange_rate_effect"] == "24.00"
    october_review = await fx_revaluation.closing_review(session, org_id, "2026-10")
    assert "receipts" in october_review, october_review
    assert october_review["receipts"]["cash"]["receipt_id"] != end_receipt.id
    assert october_review["receipts"]["cash"]["entry_id"] is None
    ready = await review()
    assert ready["status"] == "ready"
    initial_command = command(ready)
    first = await quarter_closing.confirm(session, org_id, quarter, initial_command, "tester")
    await session.commit()
    assert first.snapshot["report"]["cashflow_ledger"]["exchange_rate_effect"] == "20.00"
    assert first.snapshot["review"]["months"][2]["fx_valuation"]["receipts"] == september_receipts

    await closing_commands.reopen(session, org_id, "2026-09", FinancialReopenInput(
        request_key=uuid4(), reason="Synthetic same-day correction"), "tester")
    await session.commit()
    await cash(september, "fx-september-correction")
    assert (await review())["months"][2]["status"] == "blocked"
    assert (await quarter_closing.confirm(session, org_id, quarter, initial_command, "tester")).digest == first.digest
    corrected_receipts = await value(september, "3.20", correction_reference="БС-0631, исправление",
                                     expected_projection=[{**projection, "original_balance": "220.00",
                                                           "book_balance": "704.00"}])
    second = await quarter_closing.confirm(session, org_id, quarter, command(await review()), "tester")
    await session.commit()
    assert second.id != first.id
    assert second.snapshot["report"]["cashflow_ledger"]["exchange_rate_effect"] == "40.00"
    assert second.snapshot["review"]["months"][2]["fx_valuation"]["receipts"] == corrected_receipts
    assert first.snapshot["report"]["cashflow_ledger"]["exchange_rate_effect"] == "20.00"
    assert (await session.get(Entry, later_receipt["entry_id"])).digest == projection["document_digest"]
    for receipt_id, contents in october_originals.items():
        original = await session.get(FxRevaluationReceipt, receipt_id, populate_existing=True)
        assert (original.digest, original.snapshot) == contents
    end_cash_position = await fx_cash_position.position(
        session, org_id, as_of=october_end, account_code="51", dimensions={}, currency="USD",
    )
    assert (end_cash_position["original_balance"], end_cash_position["book_balance"]) == ("220.00", "748.00")


async def test_fx_quarter_requires_fresh_cash_and_settlement_valuations(db, book):
    await run_fx_quarter_acceptance(db, book[0])


@pytest.mark.integration
async def test_quarter_close_applies_cached_month_end_fx_once(issuance_pg, pg_book):  # noqa: F811
    api, factory = issuance_pg
    api.headers.update({"X-User": "tester", "X-Expected-Principal": "tester"})
    org_id = pg_book[0]
    rates = {"2026-07-31": "310.00", "2026-08-31": "320.00", "2026-09-30": "320.00"}
    quote_ids = []
    async with factory() as session:
        policy_id = await setup_fx_closing_policy(session, org_id)
        await post_fx_cash(session, org_id, policy_id, date(2026, 7, 10), "synthetic-fx-cash")
        for day, rate in rates.items():
            quote = nbrb.parse_quote(
                {"Cur_Abbreviation": "USD", "Date": day, "Cur_OfficialRate": rate, "Cur_Scale": 100},
                "USD",
                date.fromisoformat(day),
            )
            audit = AuditLog(actor="nbrb", action=nbrb.ACTION, entity_ref=f"nbrb:USD:{day}", detail=quote)
            session.add(audit)
            await session.flush()
            quote_ids.append(audit.id)
        await session.commit()

    path = f"/accounting/organizations/{org_id}/quarters/2026-Q3"
    preview = await api.get(path + "/financial-closing-readiness?automatic_evidence=true")
    assert preview.status_code == 200, preview.text
    ready = preview.json()
    assert ready["status"] == "ready", ready
    plans = [row["automatic_checks"]["fx_plan"] for row in ready["months"]]
    assert [[item["quote_audit_ids"] for item in group] for group in plans] == [
        [[quote_id], [quote_id]] for quote_id in quote_ids
    ]

    command = FinancialQuarterCloseInput(
        request_key=uuid4(), expected_basis_digest=ready["basis_digest"], automatic_evidence=True,
    ).model_dump(mode="json")
    async with factory() as session:
        assert await count(session, FxRevaluationReceipt) == 0
    confirmed = await api.post(path + "/financial-closing-confirm", json=command)
    assert confirmed.status_code == 201, confirmed.text
    first = confirmed.json()
    assert first["active"] is True
    archive_path = f"{path}/financial-closing-history/{first['receipt_id']}/report"
    saved = await api.get(archive_path)
    assert saved.status_code == 200, saved.text
    archive = saved.json()
    assert archive["report"]["balance"]["difference"] == "0.00"
    assert archive["report"]["cashflow_ledger"]["external_inflow"] == "300.00"
    assert archive["report"]["cashflow_ledger"]["exchange_rate_effect"] == "20.00"
    assert archive["report"]["cashflow_ledger"]["closing"] == "320.00"
    assert list(archive["fx_revaluation"]) == [day[:7] for day in rates]
    for month, item in archive["fx_revaluation"].items():
        assert len(item["receipts"]) == 2
        assert all((receipt["entry_id"] is None) == (month == "2026-09") for receipt in item["receipts"].values())

    async with factory() as session:
        entries = await count(session, Entry)
        assert await count(session, FxRevaluationReceipt) == 6
    retry = await api.post(path + "/financial-closing-confirm", json=command)
    assert retry.status_code == 201, retry.text
    assert retry.json() == first
    assert (await api.get(archive_path)).json() == archive
    async with factory() as session:
        assert await count(session, FxRevaluationReceipt) == 6
        assert await count(session, Entry) == entries


@pytest.mark.integration
async def test_fx_quarter_close_and_reopen_against_postgres(pg_factory, pg_book):  # noqa: F811
    revision = import_module("migrations.versions.0239_cash_fx_recalculations")

    def migrate(sync_session, action):
        with Operations.context(MigrationContext.configure(sync_session.connection())):
            action()

    async with pg_factory() as session:
        await session.run_sync(migrate, revision.downgrade)
        await session.run_sync(migrate, revision.upgrade)
        await session.commit()
        await run_fx_quarter_acceptance(session, pg_book[0])
        with pytest.raises(DBAPIError, match="Cash FX recalculation history"):
            async with session.begin_nested():
                await session.run_sync(migrate, revision.downgrade)
