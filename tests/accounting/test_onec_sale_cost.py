"""Verify that reconciled 1C sales keep their source lines through quarter close."""
import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from core.domain.models import SyncLink, User
from modules.accounting import onec_sale_cost, service
from modules.accounting.models import Entry, Line, SourceControl
from modules.accounting.onec_ledger_replay import OPERATION, entry_source
from tests.accounting.test_closing_policy import policy_body
from tests.accounting.test_postgres import pg_book, pg_factory  # noqa: F401
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401


async def prepare_cost_book(api, factory, org, source_organization, *, native=False):
    root = f"/accounting/organizations/{org}"
    api.headers["X-User"] = "tester"
    async with factory.begin() as db:
        db.add(User(username="tester", full_name="Training director", role="director"))
        db.add(SyncLink(
            entity_type="organization", entity_id=org, system="1c", origin="1c", direction="in",
            state="synced", external_ref=str(source_organization),
        ))
        for table in ("accounting.account", "accounting.policy"):
            await db.execute(text(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), (SELECT max(id) FROM {table}))"))
    codes = [
        ("62.01", "asset"), ("41.01", "asset"), ("90.01.1", "income"), ("90.04.1", "expense"),
        ("99", "income"), ("84", "equity"),
    ]
    required = {"99": ["department"]}
    monthly = ["90.01.1", "90.04.1"]
    if native:
        codes += [("62.02", "liability"), ("90.02", "income"), ("68.02.1", "liability")]
        required.update({"41.01": ["sku", "warehouse"], "62.01": ["counterparty", "contract"],
                         "62.02": ["counterparty", "contract"]})
        monthly.append("90.02")
    for code, category in codes:
        result = await api.post(root + "/accounts", json={
            "code": code, "title": f"Training account {code}", "category": category,
            "required_dimensions": required.get(code, []), "valid_from": "2026-01-01",
            "currency_tracking": False, "quantity_tracking": native and code == "41.01", "cash": False,
            "normative_ref": "Training only",
        })
        assert result.status_code == 201, result.text
    settings = policy_body()
    settings.update(effective_from="2026-06-01", normative_verified=True)
    settings["financial_closing"]["monthly_accounts"] = monthly
    result = await api.post(root + "/policies", json=settings)
    assert result.status_code == 201, result.text
    return result.json()["id"]


async def test_historical_realization_is_held_before_observation_and_reposting(pg_book, pg_factory):  # noqa: F811
    org, policy_id = pg_book
    fixture = Path(__file__).parent / "fixtures" / "onec_sale_cost_sep_2026.json"
    queued, fresh = onec_sale_cost.Export.model_validate_json(fixture.read_text(encoding="utf-8-sig")).results

    async def historical(db, kind, sale):
        on = sale.day + timedelta(days=1)
        entry = Entry(
            organization_id=org, source=entry_source(kind, sale.document, on.isoformat()),
            source_version=1, operation=OPERATION, document_date=on, operation_date=on, posting_date=on,
            policy_id=policy_id, rule_version="onec-ledger-replay-v1:test", explanation="Historical source",
            opening=False, digest="a" * 64, actor="historical",
        )
        db.add(entry)
        await db.flush()
        accounts = await service.accounts_on(db, org, on)
        for code, side in (("90.4", "debit"), ("60", "credit")):
            account = accounts[code]
            db.add(Line(entry_id=entry.id, account_id=account.id, account_code=code,
                account_title=account.title, category=account.category, cash=account.cash,
                side=side, amount=Decimal("100.00"), currency="BYN", dimensions={}))

    async with pg_factory.begin() as db:
        db.add(SyncLink(
            entity_type="organization", entity_id=org, system="1c", origin="1c", direction="in",
            state="synced", external_ref=str(queued.sale.organization),
        ))
        await historical(db, "Document_ВозвратТоваровОтКлиента", queued.sale)
        await historical(db, onec_sale_cost.SALE_ENTITY, fresh.sale)
        control = await onec_sale_cost.observe(db, org, queued.sale, "tester")
        assert control is not None and control.entry_id is None

    reason = "уже отражена в исторической книге 1С"
    async with pg_factory.begin() as db:
        await historical(db, onec_sale_cost.SALE_ENTITY, queued.sale)
        with pytest.raises(service.AccountingError, match=reason):
            await onec_sale_cost.observe(db, org, fresh.sale, "tester")
        with pytest.raises(service.AccountingError, match=reason):
            await onec_sale_cost.reconcile(db, org, queued, "tester")
        day = fresh.sale.day
        legacy = service.PostingInput(
            source=onec_sale_cost.LEGACY_PREFIX + str(fresh.sale.document), source_version=1,
            operation="legacy_realization", document_date=day, operation_date=day, posting_date=day,
            policy_id=policy_id, rule_version="test", explanation="Synthetic repeat",
            lines=[{"account": "90.4", "side": "debit", "amount": "100.00"},
                   {"account": "60", "side": "credit", "amount": "100.00"}],
        )
        with pytest.raises(service.AccountingError, match=reason):
            await service.post(db, org, legacy, "tester")
        assert await db.scalar(select(func.count()).select_from(SourceControl)) == 1
        assert await db.scalar(select(SourceControl.entry_id)) is None
        assert await db.scalar(select(func.count()).select_from(Entry)) == 3


async def test_quarter_records_pending_and_confirmed_zero_cost_exactly_once(issuance_pg, pg_book):  # noqa: F811
    api, factory = issuance_pg
    org = pg_book[0]
    root = f"/accounting/organizations/{org}"
    quarter = root + "/quarters/2026-Q3"
    fixture = Path(__file__).parent / "fixtures" / "onec_sale_cost_sep_2026.json"
    export = onec_sale_cost.Export.model_validate_json(fixture.read_text(encoding="utf-8-sig"))
    calculated, zero = export.results
    assert [service.digest(case) for case in export.results] == [
        "c2ceef4cb846b2a65e52508253379a4483f31a2a8027dac20998881d1fcbc762",
        "44cd2b6f9bc06796260f8627ac3c73bda40418af72633b40ee02856f72ddf24d",
    ]
    await prepare_cost_book(api, factory, org, calculated.sale.organization)

    async def load(packet):
        async with factory.begin() as db:
            return await onec_sale_cost.apply_export(db, org, packet)

    async def get(path, **params):
        result = await api.get(path, params=params)
        assert result.status_code == 200, result.text
        return result.json()

    async def readiness():
        return await get(quarter + "/financial-closing-readiness", automatic_evidence=True)

    assert await load(onec_sale_cost.Export(observations=export.observations)) == []
    initial = await readiness()
    assert [row["status"] for row in initial["months"]] == ["ready", "ready", "blocked"]
    missing_issue = zero.model_copy(update={"zero_inventory_issue": None})
    with pytest.raises(service.AccountingError, match="нулевой себестоимости"):
        await load(onec_sale_cost.Export(results=[missing_issue]))

    [zero_entry] = await load(onec_sale_cost.Export(results=[zero]))
    interim = await get(root + "/reports", start="2026-07-01", end="2026-09-30")
    assert {row["number"]: row["cost"] for row in interim["onec_sales"]} == {
        calculated.sale.number: None, zero.sale.number: "0.00",
    }
    blocked = await readiness()
    assert blocked["status"] == "blocked"
    denied = await api.post(quarter + "/financial-closing-confirm", json={
        "request_key": str(uuid4()), "expected_basis_digest": blocked.get("basis_digest") or "0" * 64,
        "automatic_evidence": True,
    })
    assert denied.status_code == 422 and "есть препятствия" in denied.json()["detail"], denied.text

    [calculated_entry] = await load(onec_sale_cost.Export(results=[calculated]))
    ready = await readiness()
    assert ready["status"] == "ready", ready
    command = {
        "request_key": str(uuid4()), "expected_basis_digest": ready["basis_digest"], "automatic_evidence": True,
    }
    closed = await api.post(quarter + "/financial-closing-confirm", json=command)
    assert closed.status_code == 201, closed.text
    receipt = closed.json()
    assert receipt["active"] is True
    assert [row["status"] for row in (await readiness())["months"]] == ["closed"] * 3
    path = f"{quarter}/financial-closing-history/{receipt['receipt_id']}/report"
    saved = await get(path)
    assert saved["report"]["pnl"] == {"income": "800.00", "expenses": "40.00", "profit": "760.00"}
    assert {row["number"]: (row["cost"], row["entry_id"]) for row in saved["report"]["onec_sales"]} == {
        calculated.sale.number: ("40.00", calculated_entry), zero.sale.number: ("0.00", zero_entry),
    }
    assert await load(export) == [calculated_entry, zero_entry]
    replay = await api.post(quarter + "/financial-closing-confirm", json=command)
    assert replay.status_code == 201 and replay.json() == receipt, replay.text
    assert await get(path) == saved
    async with factory() as db:
        assert await db.scalar(select(func.count(Entry.id)).where(
            Entry.organization_id == org, Entry.operation == onec_sale_cost.OPERATION,
        )) == 2


def native_sale():
    private_case = os.environ.get("ERP_ONEC_PROTECTED_CASE")
    if private_case:
        return onec_sale_cost.NativeSale.model_validate_json(Path(private_case).read_text(encoding="utf-8"))
    source = {"document": str(uuid4()), "organization": str(uuid4()), "day": "2026-07-01"}
    contract = {"counterparty": "training-buyer", "contract": "training-contract"}
    warehouse = str(uuid4())
    zero_ref = "00000000-0000-0000-0000-000000000000"
    goods, items, movements, postings = [], [], [], []

    def line(debit, credit, amount, dr, cr, item=None, quantity=None):
        postings.append({**source, "line": len(postings) + 1, "debit": debit, "credit": credit, "amount": amount,
                         "goods_line": item, "debit_basis": {"dimensions": dr},
                         "credit_basis": {"dimensions": cr, "quantity": quantity}})

    for i, qty, gross, vat, cost, extra in [(1, "2", "120.00", "20.00", "25.00", "0.00"),
                                           (2, "3", "240.00", "40.00", "60.00", "0.05")]:
        sku = f"training-{i}"
        total_cost = Decimal(cost) + Decimal(extra)
        goods.append({"line": i, "item_id": str(uuid4()), "product": str(uuid4()), "warehouse": warehouse,
                      "variant": zero_ref, "purpose": zero_ref, "serial": zero_ref,
                      "quantity": qty, "sku": sku, "revenue": gross})
        items.append({"line": i, "vat": vat, "base_cost": cost, "extra_cost": extra, "movement_lines": [i]})
        movements.append({**source, "line": i, "amount": total_cost, "completed": True})
        line("62.01", "90.01.1", gross, contract, {"sku": sku}, i, qty)
        line("90.04.1", "41.01", total_cost, {}, {"sku": sku, "warehouse": warehouse}, i, qty)
    line("62.02", "62.01", "360.00", contract, contract)
    line("90.02", "68.02.1", "60.00", {}, {"payment_kind": "training-vat"})
    return onec_sale_cost.NativeSale.model_validate({
        "sale": {**source, "number": "TRAINING", "revenue": "360.00", "currency": "BYN", "posted": True,
                 "goods": goods},
        "calculation": str(uuid4()), "calculation_organization": source["organization"],
        "calculation_day": "2026-07-31", "calculation_confirmed": True, "reflected": True,
        "source_digest": "a" * 64, "vat": "60.00", "advance": "360.00", "items": items,
        "movements": movements, "postings": postings,
    })


async def test_quarter_imports_original_vat_advance_and_inventory_lines(issuance_pg, pg_book):  # noqa: F811
    api, factory = issuance_pg
    org = pg_book[0]
    root = f"/accounting/organizations/{org}"
    quarter = root + "/quarters/2026-Q3"
    source = native_sale()
    export = onec_sale_cost.Export(observations=[source.sale], results=[source])
    assert onec_sale_cost.Export.model_validate_json(export.model_dump_json()) == export
    cost = sum(item.base_cost + item.extra_cost for item in source.items)
    net = source.sale.revenue - source.vat
    policy_id = await prepare_cost_book(api, factory, org, source.sale.organization, native=True)

    async def load(packet):
        async with factory.begin() as db:
            return await onec_sale_cost.apply_export(db, org, packet)

    # Provide stock and earlier customer credit in the disposable book.
    # The protected export contributes only the sale, not the starting balances.
    opening_lines = [{"account": row.credit, "side": "debit", "amount": row.amount,
                      "quantity": row.credit_basis.quantity, "dimensions": row.credit_basis.dimensions}
                     for row in source.postings if row.credit == onec_sale_cost.STOCK]
    opening_lines.extend({"account": row.debit, "side": "credit", "amount": row.amount,
                          "dimensions": row.debit_basis.dimensions}
                         for row in source.postings if row.debit == onec_sale_cost.ADVANCE)
    residual = source.advance - cost
    if residual:
        opening_lines.append({"account": "84", "side": "debit" if residual > 0 else "credit",
                              "amount": abs(residual)})
    async with factory.begin() as db:
        day = source.sale.day
        await service.post(db, org, service.PostingInput(
            source="training-portable-sale:opening", source_version=1, operation="opening",
            document_date=day, operation_date=day, posting_date=day, policy_id=policy_id,
            rule_version="training", explanation="Training starting balances",
            opening=True, lines=opening_lines,
        ), "tester")

    wrong_vat = source.model_copy(update={"vat": source.vat + Decimal("0.01")})
    with pytest.raises(service.AccountingError, match="НДС"):
        await load(onec_sale_cost.Export(observations=[source.sale], results=[wrong_vat]))

    [entry_id] = await load(export)
    async with factory() as db:
        lines = (await db.scalars(select(Line).where(Line.entry_id == entry_id).order_by(Line.id))).all()
        assert [(line.account_code, line.side, line.amount) for line in lines] == [
            (account, side, row.amount) for row in source.postings
            for account, side in [(row.debit, "debit"), (row.credit, "credit")]
        ]
        assert [(row.amount, row.quantity, row.dimensions) for row in lines if row.account_code == "41.01"] == [
            (row.amount, row.credit_basis.quantity, row.credit_basis.dimensions)
            for row in source.postings if row.credit == "41.01"
        ]
        assert sum(row.amount * (1 if row.side == "debit" else -1)
                   for row in lines if row.account_code == "62.01") == 0

    ready = await api.get(quarter + "/financial-closing-readiness", params={"automatic_evidence": True})
    assert ready.status_code == 200 and ready.json()["status"] == "ready", ready.text
    closed = await api.post(quarter + "/financial-closing-confirm", json={
        "request_key": str(uuid4()), "expected_basis_digest": ready.json()["basis_digest"], "automatic_evidence": True,
    })
    assert closed.status_code == 201, closed.text
    report_path = f"{quarter}/financial-closing-history/{closed.json()['receipt_id']}/report"
    saved = await api.get(report_path)
    assert saved.status_code == 200, saved.text
    pnl = {"income": f"{net:.2f}", "expenses": f"{cost:.2f}", "profit": f"{net - cost:.2f}"}
    assert saved.json()["report"]["pnl"] == pnl
    [sale] = saved.json()["report"]["onec_sales"]
    assert (sale["revenue"], sale["vat"], sale["advance"], sale["entry_id"]) == (
        pnl["income"], f"{source.vat:.2f}", f"{source.advance:.2f}", entry_id,
    )
    evidence_path = f"{report_path}/onec-sale-cost/{source.sale.document}/{entry_id}"
    evidence = await api.get(evidence_path, params={"digest": saved.json()["digest"]})
    assert evidence.status_code == 200, evidence.text
    assert [row["extra_cost"] for row in evidence.json()["items"]] == [
        f"{item.extra_cost:.2f}" for item in source.items
    ]
    assert await load(export) == [entry_id]
    assert (await api.get(report_path)).json() == saved.json()


async def test_legacy_sale_red_storno_is_projected_once_in_osv_and_settlements(
    issuance_pg, pg_book,  # noqa: F811
):
    """The signed, supported amount-only 1C correction survives both real readers and replay."""
    from modules.accounting import reports, trade_settlement_report
    from modules.accounting.onec_sale_cost import Correction, FinalCorrection

    api, factory = issuance_pg
    org = pg_book[0]
    root = f"/accounting/organizations/{org}"
    fixture = Path(__file__).parent / "fixtures" / "onec_sale_cost_sep_2026.json"
    source_export = onec_sale_cost.Export.model_validate_json(fixture.read_text(encoding="utf-8-sig"))
    source = source_export.results[0]
    source_sale = source.sale
    assert not isinstance(source, onec_sale_cost.NativeSale) and source.confirmed_cost() == Decimal("40.00")
    await prepare_cost_book(api, factory, org, source_sale.organization)

    # This legacy profile has no 62.02 account. Add it through the ordinary chart API
    # because FinalCorrection restores the corresponding customer advance balance.
    account = await api.post(root + "/accounts", json={
        "code": onec_sale_cost.ADVANCE, "title": "Training customer advance",
        "category": "liability", "required_dimensions": [], "valid_from": "2026-01-01",
        "currency_tracking": False, "quantity_tracking": False, "cash": False,
        "normative_ref": "Training only",
    })
    assert account.status_code == 201, account.text

    reversal_sale = Correction.model_validate({
        "document": str(uuid4()), "organization": str(source_sale.organization),
        "number": f"{source_sale.number}-R", "day": "2026-09-20",
        "revenue": f"{-source_sale.revenue:.2f}", "currency": "BYN", "posted": True,
        "original": str(source_sale.document),
    })
    correction = FinalCorrection.model_validate({
        "sale": reversal_sale, "calculation": str(uuid4()),
        "calculation_organization": str(source_sale.organization),
        "calculation_day": "2026-09-30", "calculation_confirmed": True, "reflected": True,
        "movements": [{
            "document": str(reversal_sale.document), "organization": str(reversal_sale.organization),
            "day": str(reversal_sale.day), "line": 1, "amount": "-40.00", "completed": True,
        }],
        "postings": [
            {"document": str(reversal_sale.document), "organization": str(reversal_sale.organization),
             "day": str(reversal_sale.day), "line": 1, "debit": onec_sale_cost.BUYER,
             "credit": onec_sale_cost.REVENUE, "amount": f"{-source_sale.revenue:.2f}"},
            {"document": str(reversal_sale.document), "organization": str(reversal_sale.organization),
             "day": str(reversal_sale.day), "line": 2, "debit": onec_sale_cost.COST,
             "credit": onec_sale_cost.STOCK, "amount": "-40.00"},
            {"document": str(reversal_sale.document), "organization": str(reversal_sale.organization),
             "day": str(reversal_sale.day), "line": 3, "debit": onec_sale_cost.BUYER,
             "credit": onec_sale_cost.ADVANCE, "amount": f"{source_sale.revenue:.2f}"},
        ],
    })
    assert correction.confirmed_cost() == Decimal("-40.00")
    package = onec_sale_cost.Export(
        observations=[source_sale],
        results=[source],
        correction_observations=[reversal_sale],
        corrections=[correction],
    )

    async def apply():
        async with factory.begin() as session:
            return await onec_sale_cost.apply_export(session, org, package)

    entry_ids = await apply()
    assert len(entry_ids) == 2
    assert await apply() == entry_ids
    original_id, reversal_id = entry_ids

    async with factory() as session:
        original = await session.get(Entry, original_id)
        reversal = await session.get(Entry, reversal_id)
        assert original.operation == onec_sale_cost.OPERATION and original.correction_of is None
        assert reversal.operation == onec_sale_cost.REVERSAL and reversal.correction_of == original_id
        assert reversal.source == onec_sale_cost.PREFIX + str(reversal_sale.document)
        assert await session.scalar(select(func.count()).select_from(Entry).where(
            Entry.organization_id == org, Entry.operation.in_((onec_sale_cost.OPERATION, onec_sale_cost.REVERSAL)),
        )) == 2

        ledger = await reports.report(session, org, source_sale.day, reversal_sale.day)
        settlements = await trade_settlement_report.report(
            session, org, source_sale.day, reversal_sale.day, ledger_report=ledger,
        )

    revenue_turnovers = [
        row for row in ledger["pnl_movements"]
        if row["account"] == onec_sale_cost.REVENUE and row["entry_id"] in entry_ids
    ]
    assert len(revenue_turnovers) == 2
    original_turnover = next(row for row in revenue_turnovers if row["entry_id"] == original_id)
    reversal_turnover = next(row for row in revenue_turnovers if row["entry_id"] == reversal_id)
    assert (original_turnover["side"], original_turnover["amount"]) == ("credit", "400.00")
    assert (reversal_turnover["side"], reversal_turnover["amount"]) == ("debit", "400.00")
    assert reversal_turnover["storno"] == {"side": "credit", "amount": "-400.00", "native_line": 1}
    cost_turnovers = [
        row for row in ledger["pnl_movements"]
        if row["account"] == onec_sale_cost.COST and row["entry_id"] in entry_ids
    ]
    assert len(cost_turnovers) == 2
    original_cost = next(row for row in cost_turnovers if row["entry_id"] == original_id)
    reversal_cost = next(row for row in cost_turnovers if row["entry_id"] == reversal_id)
    assert (original_cost["side"], original_cost["amount"]) == ("debit", "40.00")
    assert (reversal_cost["side"], reversal_cost["amount"]) == ("credit", "40.00")
    assert reversal_cost["storno"] == {"side": "debit", "amount": "-40.00", "native_line": 2}

    assert len(ledger["onec_sales"]) == 2
    source_rows = {row["entry_id"]: row for row in ledger["onec_sales"]}
    assert set(source_rows) == set(entry_ids)
    assert (source_rows[original_id]["number"], source_rows[original_id]["revenue"],
            source_rows[original_id]["cost"]) == (source_sale.number, "400.00", "40.00")
    assert (source_rows[reversal_id]["number"], source_rows[reversal_id]["revenue"],
            source_rows[reversal_id]["cost"]) == (reversal_sale.number, "-400.00", "-40.00")

    for account in (onec_sale_cost.REVENUE, onec_sale_cost.COST):
        account_rows = [row for row in ledger["trial_balance"] if row["account"] == account]
        assert account_rows
        assert sum((Decimal(row["debit"]) for row in account_rows), Decimal(0)) == 0
        assert sum((Decimal(row["credit"]) for row in account_rows), Decimal(0)) == 0
        assert sum((Decimal(row["closing"]) for row in account_rows), Decimal(0)) == 0
    assert ledger["pnl"]["income"] == "0.00"

    settlement_reversals = [
        movement
        for row in settlements["rows"] for movement in row["movements"]
        if movement["entry_id"] == reversal_id and row["account"] == onec_sale_cost.BUYER
    ]
    assert len(settlement_reversals) == 2
    assert sorted((row["side"], row["amount_byn"]) for row in settlement_reversals) == [
        ("debit", "-400.00"), ("debit", "400.00"),
    ]
    assert settlements["osv_reconciliation"]["status"] == "matched"
    assert any(item["code"] == "incomplete_analytics" for item in settlements["review_items"])

    quarter = root + "/quarters/2026-Q3"
    readiness = await api.get(quarter + "/financial-closing-readiness", params={"automatic_evidence": True})
    assert readiness.status_code == 200 and readiness.json()["status"] == "ready", readiness.text
    close_command = {
        "request_key": str(uuid4()), "expected_basis_digest": readiness.json()["basis_digest"],
        "automatic_evidence": True,
    }
    closed = await api.post(quarter + "/financial-closing-confirm", json=close_command)
    assert closed.status_code == 201, closed.text
    report_path = f"{quarter}/financial-closing-history/{closed.json()['receipt_id']}/report"
    saved_response = await api.get(report_path)
    assert saved_response.status_code == 200, saved_response.text
    saved = saved_response.json()
    assert saved["report"]["pnl"] == {"income": "0.00", "expenses": "0.00", "profit": "0.00"}
    archived_sales = {row["entry_id"]: row for row in saved["report"]["onec_sales"]}
    assert set(archived_sales) == set(entry_ids)
    assert (archived_sales[reversal_id]["number"], archived_sales[reversal_id]["revenue"],
            archived_sales[reversal_id]["cost"], archived_sales[reversal_id]["gross_profit"],
            archived_sales[reversal_id]["original_number"]) == (
        reversal_sale.number, "-400.00", "-40.00", "-360.00", source_sale.number,
    )

    original_evidence_path = f"{report_path}/onec-sale-cost/{source_sale.document}/{original_id}"
    reversal_evidence_path = f"{report_path}/onec-sale-cost/{reversal_sale.document}/{reversal_id}"
    original_evidence = await api.get(original_evidence_path, params={"digest": saved["digest"]})
    reversal_evidence = await api.get(reversal_evidence_path, params={"digest": saved["digest"]})
    assert original_evidence.status_code == reversal_evidence.status_code == 200
    assert (original_evidence.json()["cost"], original_evidence.json()["entry_id"]) == ("40.00", original_id)
    assert (reversal_evidence.json()["cost"], reversal_evidence.json()["entry_id"],
            reversal_evidence.json()["original"], reversal_evidence.json()["original_number"],
            reversal_evidence.json()["original_entry_id"]) == (
        "-40.00", reversal_id, str(source_sale.document), source_sale.number, str(original_id),
    )
    assert (await api.get(original_evidence_path, params={"digest": saved["digest"]})).json() == original_evidence.json()
    assert (await api.get(reversal_evidence_path, params={"digest": saved["digest"]})).json() == reversal_evidence.json()
    assert await apply() == entry_ids
    close_replay = await api.post(quarter + "/financial-closing-confirm", json=close_command)
    assert close_replay.status_code == 201 and close_replay.json() == closed.json(), close_replay.text
    assert (await api.get(report_path)).json() == saved
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Entry).where(
            Entry.organization_id == org, Entry.operation.in_((onec_sale_cost.OPERATION, onec_sale_cost.REVERSAL)),
        )) == 2


async def test_registered_cost_intake_tick_and_outbox_replay_apply_once(issuance_pg, pg_book, monkeypatch):  # noqa: F811
    import asyncio
    from datetime import datetime, time

    from config.settings import Settings
    from core import services as service_registry
    from core.domain.models import OutboxEvent
    from core.runtime import app as runtime_app
    from modules.accounting import cost_review_schedule, onec_cost_intake
    from modules.accounting.models import Audit

    api, factory = issuance_pg
    org = pg_book[0]
    fixture = Path(__file__).parent / "fixtures" / "onec_sale_cost_sep_2026.json"
    package = onec_sale_cost.Export.model_validate_json(fixture.read_text(encoding="utf-8-sig"))
    await prepare_cost_book(api, factory, org, package.results[0].sale.organization)

    monkeypatch.setenv("AIOS_ACCOUNTING_ONEC_COST_INTAKE", "true")
    monkeypatch.setenv("AIOS_ACCOUNTING_COST_REVIEW_TIME", "")
    monkeypatch.setattr(service_registry, "get_settings", Settings)
    core = runtime_app.create_app().state.core
    core.services.db.session_factory = factory
    assert core.services.config.accounting_onec_cost_intake is True
    [tick] = [hook for hook in core.tick_hooks if getattr(hook, "func", None) is onec_cost_intake.tick]
    assert tick.keywords["scheduled_time"] == time(2, 0)
    assert onec_cost_intake.EVENT in core.outbox_recovery_organization_event_types

    async def stage_with_pending_notification():
        async with factory.begin() as db:
            incoming = await onec_cost_intake.stage(db, org, package)
            core.event_bus.emit(db, onec_cost_intake.EVENT, incoming)
            source = await db.get(Audit, incoming["source_id"])
            assert source is not None and source.action == onec_cost_intake.SOURCE
            assert source.detail["digest"] == incoming["digest"]
            assert onec_sale_cost.Export.model_validate(source.detail["package"]) == package
            return incoming, source.created_at.astimezone(cost_review_schedule.MINSK)

    async def applied():
        async with factory() as db:
            return (await db.scalars(select(Audit).where(
                Audit.organization_id == org, Audit.actor == onec_cost_intake.ACTOR,
                Audit.action == onec_cost_intake.APPLIED,
            ).order_by(Audit.id))).all()

    async def outbox_rows(source_id):
        async with factory() as db:
            rows = (await db.execute(select(OutboxEvent.id, OutboxEvent.processed_at).where(
                OutboxEvent.event_type == onec_cost_intake.EVENT,
                OutboxEvent.payload["source_id"].as_integer() == source_id,
            ).order_by(OutboxEvent.id))).all()
            return rows

    async def run_registered_tick():
        async with factory.begin() as db:
            await tick(db, core.services)

    async def journal_snapshot(entry_ids):
        async with factory() as db:
            entries = (await db.scalars(select(Entry).where(
                Entry.organization_id == org, Entry.id.in_(entry_ids),
            ).order_by(Entry.id))).all()
            lines = (await db.scalars(select(Line).where(
                Line.entry_id.in_(entry_ids),
            ).order_by(Line.entry_id, Line.id))).all()
            assert [entry.id for entry in entries] == sorted(entry_ids)
            return (
                [(entry.id, entry.source, entry.source_version, entry.operation, entry.digest) for entry in entries],
                [(line.entry_id, line.account_code, line.side, line.amount, line.quantity, line.currency,
                  line.dimensions) for line in lines],
            )

    incoming, received_at = await stage_with_pending_notification()
    assert await applied() == []
    [queued_event] = await outbox_rows(incoming["source_id"])
    queued_event_id = queued_event.id
    assert queued_event.processed_at is None
    due = datetime.combine(received_at.date(), time(2, 0), cost_review_schedule.MINSK)
    if due <= received_at:
        due += timedelta(days=1)

    monkeypatch.setattr(cost_review_schedule, "_now", lambda: due - timedelta(seconds=1))
    await run_registered_tick()
    assert await applied() == []
    [still_pending] = await outbox_rows(incoming["source_id"])
    assert still_pending.id == queued_event_id and still_pending.processed_at is None

    monkeypatch.setattr(cost_review_schedule, "_now", lambda: due)
    await asyncio.gather(run_registered_tick(), run_registered_tick())
    [saved] = await applied()
    entry_ids = saved.detail["entry_ids"]
    assert len(entry_ids) == len(package.results)
    assert saved.detail["night"] == due.date().isoformat()
    [still_pending] = await outbox_rows(incoming["source_id"])
    assert still_pending.id == queued_event_id and still_pending.processed_at is None
    before_replay = await journal_snapshot(entry_ids)

    assert await core.event_bus.relay_pending(factory, core.services, event_types=(onec_cost_intake.EVENT,)) == 1
    [after_replay] = await applied()
    assert after_replay.detail["entry_ids"] == entry_ids
    assert after_replay.detail["night"] == due.date().isoformat()
    assert await journal_snapshot(entry_ids) == before_replay
    [(event_id, processed_at)] = await outbox_rows(incoming["source_id"])
    assert event_id == queued_event_id and processed_at is not None
