"""PostgreSQL regression coverage for quarterly FX bank movement boundaries."""

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from core.domain.models import AuditLog
from core.domain.reference import Currency
from core.services import nbrb
from modules.accounting import (
    bank_import,
    closing_commands,
    financial_closing,
    fx_customer_advance,
    fx_revaluation,
    fx_shipment_posting,
    monthly_closing,
    quarter_closing,
    reports,
    service,
    trade_settlement_report,
)
from modules.accounting.models import (
    Account,
    BankAccountMapping,
    BankImportReceipt,
    FinancialCloseReceipt,
    FxRevaluationReceipt,
    Policy,
    SourceBinding,
)
from modules.accounting.return_payout_approval import ReturnPayoutRequest, _request_digest
from modules.accounting.schemas import (
    FinancialCloseInput,
    FinancialQuarterCloseInput,
    FxRevaluationConfirmInput,
    FxRevaluationInput,
    LineInput,
    PostingInput,
)
from modules.finance.models import BankTransaction
from modules.sales import documents
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.invoice_issuance import InvoiceIssuanceReceipt
from modules.sales.models import Deal, DealDocument, DocumentPackage
from tests.accounting.test_fx_bank_settlement_preview import command
from tests.accounting.test_fx_revaluation import _foreign_posting, _policy
from tests.accounting.test_postgres import pg_book, pg_factory  # noqa: F401
from tests.accounting.test_zero_value_output_cost_postgres import run_migration

PAYER = "190000001"


async def configured_book(
    db,
    book,
    *,
    customer_advance=False,
    financial_closing=None,
    document_posting=None,
    seed_foreign_position=True,
):
    initial = await _policy(db, book[0], monetary_accounts=("51", "62", "60"))
    old = await db.get(Policy, initial)
    if customer_advance:
        db.add(
            Account(
                organization_id=book[0],
                code="62.02",
                title="Synthetic customer advance",
                category="liability",
                valid_from=date(2026, 1, 1),
                required_dimensions=["contract", "counterparty", "settlement_document"],
                currency_tracking=True,
                quantity_tracking=False,
                cash=False,
                normative_ref="Synthetic",
            )
        )
    policy = Policy(
        organization_id=book[0],
        effective_from=date(2026, 3, 1),
        reference="Synthetic FX bank policy",
        inventory_method="specific",
        allocation_basis="direct_cost",
        depreciation_method="straight_line",
        normative_reference="Synthetic",
        normative_verified=True,
        approved_by="tester",
        financial_closing=financial_closing,
        document_posting=document_posting,
        currency_revaluation={
            **old.currency_revaluation,
            "settlement_allocation": "proportional_carrying",
            "settlement_rate_date": "posting_date",
            **({"customer_advance_account": "62.02"} if customer_advance else {}),
        },
    )
    db.add(policy)
    await db.flush()
    if await db.scalar(select(Currency.id).where(Currency.code == "USD")) is None:
        db.add(Currency(code="USD", title="Synthetic USD"))
    if seed_foreign_position:
        receivable = _foreign_posting(policy.id, source="foreign-receivable")
        await service.post(db, book[0], receivable, "tester")
    cash_account = await db.scalar(
        select(Account).where(Account.organization_id == book[0], Account.code == "51")
    )
    db.add(
        BankAccountMapping(
            organization_id=book[0],
            provider="synthetic-bank",
            external_account="USD-ACCOUNT",
            currency="USD",
            valid_from=date(2026, 1, 1),
            version=1,
            ledger_account_id=cash_account.id,
            dimensions={},
            evidence="Synthetic USD account mapping",
            actor="tester",
        )
    )
    await db.commit()
    return policy.id


async def source(
    db,
    org_id,
    *,
    direction="receipt",
    amount="40.00",
    on=date(2026, 9, 30),
    payer_unp=None,
    commit=True,
):
    row = BankTransaction(
        ext_id=f"FX-{direction}-{amount}-{on.isoformat()}-{org_id}",
        direction=direction,
        source_provider="synthetic-bank",
        source_external_id=f"source-{direction}-{amount}",
        source_kind="api",
        source_reference="Synthetic immutable foreign bank source",
        occurred_on=on,
        amount=amount,
        currency="USD",
        account_code="USD-ACCOUNT",
        match_status="unmatched",
        payer_unp=payer_unp,
    )
    db.add(row)
    await db.flush()
    db.add(
        SourceBinding(
            organization_id=org_id,
            source_type="finance_bank_transaction",
            source_id=row.id,
            ownership="own",
            evidence="Synthetic ownership evidence",
            actor="tester",
        )
    )
    await (db.commit() if commit else db.flush())
    return row


async def invoice(db, org_id, currency, *, suffix="", status="issued", lines=None, on=date(2026, 9, 28)):
    deal = Deal(number=f"FX-ADVANCE{suffix}", title="Synthetic customer order", counterparty="Synthetic buyer")
    db.add(deal)
    await db.flush()
    db.add(DealOwnership(deal_id=deal.id, organization_id=org_id, snapshot={}, evidence="Synthetic", actor="tester"))
    party = {"legal_entity_id": 1, "branch_id": None}
    seller = {"name": "Synthetic organization", "unp": "999999999"}
    buyer = {"name": "Synthetic buyer", "unp": PAYER, "counterparty_id": 1}
    snap = {
        "amount": "100.00",
        "currency": currency,
        "seller": seller,
        "party": party,
        "buyer": buyer,
        "document_date": on.isoformat(),
        "version": 1,
        "organization_id": org_id,
    }
    if lines is not None:
        snap["lines"] = lines
    bill = DealDocument(deal_id=deal.id, kind="invoice", number="INV-1", amount=Decimal("100.00"), status="draft")
    original = "<p>Synthetic contract</p>"
    contract = DealDocument(
        deal_id=deal.id,
        kind="contract",
        number="CTR-1",
        amount=Decimal("100.00"),
        status="issued",
        issued_by="tester",
        issued_at=datetime.combine(on - timedelta(days=1), datetime.min.time()),
        snapshot_json=snap,
        original_html=original,
        content_sha256=documents.digest(original),
    )
    db.add_all([bill, contract])
    await db.flush()
    bill.original_html = "<p>Synthetic invoice</p>"
    bill.content_sha256 = documents.digest(bill.original_html)
    bill.snapshot_json = {
        **snap,
        "document_id": bill.id,
        "issuance_mode": "erp_issuance_v1",
        "reserve_mode": "on_order",
    }
    bill.issued_by = "tester"
    bill.issued_at = datetime.combine(on, datetime.min.time())
    bill.status = status
    bill.reserve_status = "unreserved"
    await db.flush()
    receipt = InvoiceIssuanceReceipt(
        document_id=bill.id,
        deal_id=deal.id,
        organization_id=org_id,
        document_version=1,
        content_sha256=bill.content_sha256,
        snapshot_digest=documents.digest(bill.snapshot_json),
        request_key=str(uuid4()),
        request_hash="a" * 64,
        response={},
        actor="tester",
    )
    package = documents.package_html(bill, contract)
    db.add_all(
        [
            receipt,
            DocumentPackage(
                deal_id=deal.id,
                invoice_id=bill.id,
                contract_id=contract.id,
                original_html=package,
                content_sha256=documents.digest(package),
                created_by="tester",
            ),
        ]
    )
    await db.commit()
    return bill.id


async def save_synthetic_rate(session, on, official_rate):
    quote = nbrb.parse_quote(
        {
            "Cur_Abbreviation": "USD",
            "Date": on.isoformat(),
            "Cur_OfficialRate": official_rate,
            "Cur_Scale": 100,
        },
        "USD",
        on,
    )
    audit = AuditLog(actor="nbrb", action=nbrb.ACTION, entity_ref=f"nbrb:USD:{on}", detail=quote)
    session.add(audit)
    await session.flush()
    return audit.id


@pytest.mark.parametrize(
    ("debt_month", "already_valued"),
    [(8, None), (7, None), (7, "before"), (7, "after"), (7, "after-closed")],
    ids=[
        "preserved-settlement",
        "would-change-settlement",
        "valuation-was-reviewed",
        "late-recorded-valuation",
        "inherited-closed-month",
    ],
)
async def test_late_bank_movements_preserve_settlement_basis(
    pg_factory, pg_book, debt_month, already_valued, monkeypatch  # noqa: F811 - pytest fixtures
):
    org = pg_book[0]
    quarter = "2026-Q3"
    analytics = {
        "62": {"counterparty": "Buyer", "contract": "B1", "settlement_document": "sales:document:7001"},
        "60": {"counterparty": "Supplier", "contract": "S1", "settlement_document": "purchase:document:8001"},
    }
    async with pg_factory() as session:
        for table in ("account", "policy"):
            await session.execute(
                text(
                    f"SELECT setval(pg_get_serial_sequence('accounting.{table}','id'), "
                    f"(SELECT max(id) FROM accounting.{table}))"
                )
            )
        for code, category in (("99", "income"), ("84", "equity")):
            session.add(
                Account(
                    organization_id=org,
                    code=code,
                    title=code,
                    category=category,
                    valid_from=date(2026, 1, 1),
                    required_dimensions=[],
                    currency_tracking=False,
                    quantity_tracking=False,
                    cash=False,
                    normative_ref="Synthetic only",
                )
            )
        await session.commit()
        policy_id = await configured_book(
            session,
            pg_book,
            seed_foreign_position=False,
            financial_closing={
                "monthly_accounts": ["91.1", "91.2"],
                "result_account": "99",
                "retained_earnings_account": "84",
                "year_end_month": 12,
                "result_dimensions": {},
                "retained_dimensions": {},
                "opening_balance_treatment": "include",
                "reference": "Synthetic quarterly policy",
            },
        )

    def dated_posting(on, source_key):
        posting = _foreign_posting(policy_id, source=source_key)
        posting.document_date = posting.operation_date = posting.posting_date = on
        for line in posting.lines:
            line.rate_date = on
        return posting

    async def record_july_valuation(session, scope="noncash"):
        july = date(2026, 7, 31)
        period = await service.period_for(session, org, "2026-07")
        valuation = FxRevaluationInput(
            request_key=uuid4(),
            policy_id=policy_id,
            posting_date=july,
            scope=scope,
            expected_generation=period.generation,
            rates=[
                {
                    "currency": "USD",
                    "rate": "310.00",
                    "rate_scale": 100,
                    "rate_date": july.isoformat(),
                    "rate_source": "Synthetic July rate",
                }
            ],
            evidence="Synthetic previously recorded settlement valuation",
        )
        draft = await fx_revaluation.preview(session, org, "2026-07", valuation)
        await fx_revaluation.confirm(
            session,
            org,
            "2026-07",
            FxRevaluationConfirmInput(
                **valuation.model_dump(), digest=draft["digest"], basis_digest=draft["basis_digest"]
            ),
            "tester",
        )

    august_payment = date(2026, 8, 16)
    async with pg_factory.begin() as session:
        cash = dated_posting(date(2026, 7, 5), "synthetic-cash-opening")
        cash.lines[0].account = "51"
        cash.lines[0].cash_activity = "financing"
        cash.lines[1] = LineInput(account="80", side="credit", amount="300.00")
        await service.post(session, org, cash, "tester")
        debt = dated_posting(date(2026, debt_month, 10), "synthetic-trade")
        for line in debt.lines:
            line.dimensions = analytics[line.account]
        await service.post(session, org, debt, "tester")
        if already_valued == "before":
            await record_july_valuation(session)
        if already_valued == "after-closed":
            await record_july_valuation(session, "cash")
        bank_ids = []
        for direction, account, amount in (("receipt", "62", "40.00"), ("payment", "60", "30.00")):
            row = await source(session, org, direction=direction, amount=amount, on=august_payment, commit=False)
            data = bank_import.BankImportInput(
                **command(
                    policy_id,
                    row,
                    settlement_account=account,
                    posting_date=august_payment.isoformat(),
                    rate_date=august_payment.isoformat(),
                ),
                request_key=str(uuid4()),
                cash_activity="operating",
                explanation="Synthetic matched statement",
            ).model_copy(update={"settlement_dimensions": analytics[account]})
            draft = await bank_import.prepare(session, org, data)
            receipt = await bank_import.confirm(
                session,
                org,
                bank_import.BankImportConfirmInput(
                    **data.model_dump(), basis_digest=draft["basis_digest"], digest=draft["digest"]
                ),
                "tester",
            )
            bank_ids.append(receipt.entry_id)

        if already_valued in {"after", "after-closed"}:
            await record_july_valuation(session)
        for on, rate in (
            (date(2026, 7, 31), "310.00"),
            (date(2026, 8, 31), "320.00"),
            (date(2026, 9, 30), "320.00"),
        ):
            await save_synthetic_rate(session, on, rate)

    if already_valued == "after-closed":
        async with pg_factory.begin() as session:
            july = await financial_closing.preview(session, org, "2026-07")
            await closing_commands.confirm(
                session,
                org,
                "2026-07",
                FinancialCloseInput(
                    request_key=uuid4(),
                    expected_basis_digest=july["basis_digest"],
                    expected_generation=july["period_generation"],
                    expected_fx_valuation_digest=july["fx_valuation_digest"],
                    evidence={step: "Synthetic historical review" for step in service.CLOSE_STEPS},
                ),
                "tester",
            )

    async with pg_factory() as session:
        checked = await quarter_closing.readiness(session, org, quarter, automatic_evidence=True)
        saved_payment = await session.get(BankImportReceipt, bank_ids[0])
        allocation = saved_payment.snapshot["foreign_settlement"]["allocated_book_amount"]
        expected_allocation = Decimal("124.00") if already_valued == "before" else Decimal("120.00")
        assert Decimal(allocation) == expected_allocation
        if debt_month == 7 and already_valued != "before":
            assert checked["status"] == "blocked"
            conflict_index = int(already_valued == "after-closed")
            conflicting_month = checked["months"][conflict_index]
            if conflict_index:
                assert checked["months"][0]["status"] == "closed"
            assert f"банковской проводке № {bank_ids[0]}" in conflicting_month["blocker"]
            monthly = await monthly_closing.readiness(session, org, conflicting_month["month"])
            assert monthly["status"] == "blocked"
            assert monthly["blocker"] == conflicting_month["blocker"]
            assert await session.scalar(select(func.count()).select_from(FinancialCloseReceipt)) == conflict_index
            return
        assert checked["status"] == "ready", checked
        evidence = checked["months"][0]["automatic_checks"]["fx_plan"][0]["later_bank_movements"]
        assert [row["bank_receipt_id"] for row in evidence] == bank_ids
        assert [row["book_balance"] for row in evidence] == ["438.00", "342.00"]

    close = FinancialQuarterCloseInput(
        request_key=uuid4(), expected_basis_digest=checked["basis_digest"], automatic_evidence=True
    )
    if already_valued is None:
        record = fx_revaluation._record

        async def wrong_bank_fact(session, org_id, month, data, actor, event_bus, plan):
            if month == "2026-07" and data.scope == "cash":
                plan = deepcopy(plan)
                plan["basis"]["later_bank_movements"][0]["book_balance"] = "437.99"
                plan["basis_digest"] = fx_revaluation._digest(plan["basis"])
                data = data.model_copy(update={"basis_digest": plan["basis_digest"]})
            return await record(session, org_id, month, data, actor, event_bus, plan)

        with monkeypatch.context() as altered:
            altered.setattr(fx_revaluation, "_record", wrong_bank_fact)
            with pytest.raises(DBAPIError, match="Automatic FX receipt differs"):
                async with pg_factory.begin() as session:
                    await quarter_closing.confirm(session, org, quarter, close, "tester")
        async with pg_factory() as session:
            assert await session.scalar(select(func.count()).select_from(FinancialCloseReceipt)) == 0
            assert await session.scalar(select(func.count()).select_from(FxRevaluationReceipt)) == 0

    async with pg_factory.begin() as session:
        result = await quarter_closing.confirm(session, org, quarter, close, "tester")
        flow = result.snapshot["report"]["cashflow_ledger"]
        assert [flow[key] for key in ("external_inflow", "external_outflow", "exchange_rate_effect", "closing")] == [
            "428.00",
            "96.00",
            "20.00",
            "352.00",
        ]
        with pytest.raises(RuntimeError, match="Cannot downgrade with recorded late bank movement evidence"):
            async with session.begin_nested():
                await run_migration(session, "0337_closing_later_fx_bank.py", "downgrade")


@pytest.mark.parametrize(
    "scenario",
    [
        "pure",
        "pure-after-policy-change",
        "pure-with-old-debt",
        "excess-with-rounding",
        "excess-would-change-debt",
        "excess-with-later-payout",
    ],
)
async def test_quarter_projection_preserves_customer_advance(pg_factory, pg_book, scenario):  # noqa: F811
    org = pg_book[0]
    quarter = "2026-Q3"
    august, september = date(2026, 8, 31), date(2026, 9, 30)
    issued_on = date(2026, 8 if scenario == "excess-would-change-debt" else 9, 28)
    changed_policy = scenario in {"pure-after-policy-change", "pure-with-old-debt"}
    refund = scenario == "excess-with-later-payout"
    async with pg_factory() as session:
        for table in ("account", "policy"):
            await session.execute(
                text(
                    f"SELECT setval(pg_get_serial_sequence('accounting.{table}','id'), "
                    f"(SELECT max(id) FROM accounting.{table}))"
                )
            )
        for code, category in (("99", "income"), ("84", "equity")):
            session.add(
                Account(
                    organization_id=org,
                    code=code,
                    title=code,
                    category=category,
                    valid_from=date(2026, 1, 1),
                    required_dimensions=[],
                    currency_tracking=False,
                    quantity_tracking=False,
                    cash=False,
                    normative_ref="Synthetic only",
                )
            )
        await session.commit()
        policy_id = await configured_book(
            session,
            pg_book,
            customer_advance=True,
            seed_foreign_position=False,
            financial_closing={
                "monthly_accounts": ["91.1", "91.2"],
                "result_account": "99",
                "retained_earnings_account": "84",
                "year_end_month": 12,
                "result_dimensions": {},
                "retained_dimensions": {},
                "opening_balance_treatment": "include",
                "reference": "Synthetic quarterly policy",
            },
        )
        cash_policy = policy_id
        if changed_policy:
            template = await session.get(Policy, policy_id)
            settings = deepcopy(template.currency_revaluation)
            settings.pop("customer_advance_account")
            settings["monetary_accounts"].append("62.02")
            common = {
                name: getattr(template, name)
                for name in (
                    "reference",
                    "inventory_method",
                    "allocation_basis",
                    "depreciation_method",
                    "normative_reference",
                    "normative_verified",
                    "approved_by",
                    "financial_closing",
                )
            }
            previous = Policy(organization_id=org, effective_from=date(2026, 4, 1), **common,
                              currency_revaluation=settings)
            current = Policy(
                organization_id=org,
                effective_from=date(2026, 9, 1),
                **common,
                currency_revaluation=deepcopy(template.currency_revaluation),
            )
            session.add_all([previous, current])
            await session.flush()
            cash_policy, policy_id = previous.id, current.id
            await session.commit()
        invoice_id = await invoice(session, org, "USD", on=issued_on)

    def posting(on, account, amount, original, dimensions=None):
        return PostingInput(
            source=f"synthetic-advance-test:{account}",
            source_version=1,
            operation="manual",
            rule_version="manual-v1",
            policy_id=cash_policy if on <= august else policy_id,
            document_date=on,
            operation_date=on,
            posting_date=on,
            explanation="Synthetic opening position",
            lines=[
                LineInput(
                    account=account,
                    side="debit",
                    amount=amount,
                    currency="USD",
                    original_amount=original,
                    rate="3.00",
                    rate_scale=1,
                    rate_date=on,
                    rate_source="Synthetic source rate",
                    dimensions=dimensions or {},
                    cash_activity="financing" if account == "51" else None,
                ),
                LineInput(account="80", side="credit", amount=amount),
            ],
        )

    async with pg_factory.begin() as session:
        await service.post(session, org, posting(date(2026, 8, 5), "51", "300.00", "100.00"), "tester")
        if scenario == "pure-with-old-debt":
            historic = posting(
                date(2026, 8, 7),
                "62.02",
                "300.00",
                "100.00",
                {
                    "counterparty": "Previous buyer",
                    "contract": "Previous contract",
                    "settlement_document": "sales:document:836",
                },
            )
            historic.lines[0].side = "credit"
            historic.lines[1].side = "debit"
            await service.post(session, org, historic, "tester")
        cash = await source(session, org, amount="40.02", payer_unp=PAYER, commit=False)
        pure = scenario.startswith("pure")
        payload = command(policy_id, cash, settlement_account="62.02" if pure else "62")
        if pure:
            payload["advance_invoice_id"] = invoice_id
        else:
            _, package = await fx_customer_advance.verified_invoice_basis(session, org, invoice_id)
            dimensions = {
                **fx_shipment_posting.buyer_dimensions(package),
                "settlement_document": f"sales:document:{invoice_id}",
            }
            await service.post(
                session,
                org,
                posting(issued_on, "62", "120.03", "40.01", dimensions),
                "tester",
            )
            payload.update(settlement_dimensions=dimensions, excess_advance_invoice_id=invoice_id)
        payload.update(
            request_key=str(uuid4()),
            cash_activity="operating",
            explanation="Synthetic advance on statement",
            rate={**payload["rate"], "rate": "3.50"},
        )
        draft = await bank_import.prepare(session, org, bank_import.BankImportInput(**payload))
        receipt = await bank_import.confirm(
            session,
            org,
            bank_import.BankImportConfirmInput(
                **payload, basis_digest=draft["basis_digest"], digest=draft["digest"]
            ),
            "tester",
        )
        bank_id = receipt.entry_id
        bank_digest = receipt.basis_digest
        if refund:
            split = receipt.snapshot["foreign_settlement"]["excess_advance"]
            request = ReturnPayoutRequest(
                organization_id=org,
                advance_entry_id=bank_id,
                receipt_digest=receipt.digest,
                amount=Decimal("0.01"),
                reason="Synthetic payout",
                state="pending",
                requester="accountant",
                request_key=str(uuid4()),
                created_at=datetime(2026, 10, 1, 8, tzinfo=timezone.utc),
            )
            request.request_digest = _request_digest(request, "USD")
            session.add(request)
            await session.flush()
            request.state = "approved"
            request.director = "director"
            request.decision_reason = "Synthetic authorized payout"
            request.decided_at = datetime(2026, 10, 1, 9, tzinfo=timezone.utc)
            await session.flush()
            refund_on = date(2026, 10, 3)
            outgoing = await source(
                session,
                org,
                direction="payment",
                amount="0.01",
                payer_unp=PAYER,
                on=refund_on,
                commit=False,
            )
            payment = command(
                policy_id,
                outgoing,
                settlement_account=split["advance_account"],
                posting_date=refund_on.isoformat(),
                rate_date=refund_on.isoformat(),
            )
            payment.update(
                request_key=str(uuid4()),
                cash_activity="operating",
                explanation="Synthetic approved refund",
                advance_payout_request_id=request.id,
                settlement_dimensions=split["advance_dimensions"],
                rate={**payment["rate"], "rate": "3.50"},
            )
            prepared = await bank_import.prepare(session, org, bank_import.BankImportInput(**payment))
            paid = await bank_import.confirm(
                session,
                org,
                bank_import.BankImportConfirmInput(
                    **payment, basis_digest=prepared["basis_digest"], digest=prepared["digest"]
                ),
                "tester",
            )
            paid_id, paid_digest = paid.entry_id, paid.basis_digest
            assert request.state == "fulfilled"
        await save_synthetic_rate(session, august, "310.00")
        await save_synthetic_rate(session, september, "350.00")

    async with pg_factory() as session:
        checked = await quarter_closing.readiness(session, org, quarter, automatic_evidence=True)
        if scenario == "pure-with-old-debt":
            assert checked["status"] == "blocked"
            assert "Сверьте прежние валютные расчёты по счёту 62.02" in checked["months"][2]["blocker"]
            assert await session.scalar(select(func.count()).select_from(FinancialCloseReceipt)) == 0
            return
        if scenario == "excess-would-change-debt":
            assert checked["status"] == "blocked"
            assert f"банковской проводке № {bank_id}" in checked["months"][1]["blocker"]
            assert await session.scalar(select(func.count()).select_from(FinancialCloseReceipt)) == 0
            return
        assert checked["status"] == "ready", checked
        fx_plan = checked["months"][1]["automatic_checks"]["fx_plan"][0]
        movement, *payouts = fx_plan["later_bank_movements"]
        assert (movement["bank_receipt_id"], movement["bank_receipt_digest"], movement["book_balance"]) == (
            bank_id,
            bank_digest,
            "450.07",
        )
        if refund:
            payout, = payouts
            assert (payout["bank_receipt_id"], payout["bank_receipt_digest"], payout["book_balance"]) == (
                paid_id,
                paid_digest,
                "450.03",
            )

    async with pg_factory.begin() as session:
        result = await quarter_closing.confirm(
            session,
            org,
            quarter,
            FinancialQuarterCloseInput(
                request_key=uuid4(), expected_basis_digest=checked["basis_digest"], automatic_evidence=True
            ),
            "tester",
        )
        flow = result.snapshot["report"]["cashflow_ledger"]
        assert (flow["external_inflow"], flow["exchange_rate_effect"], flow["closing"]) == (
            "440.07",
            "50.00",
            "490.07",
        )
        after = await session.get(BankImportReceipt, bank_id)
        assert after.basis_digest == bank_digest
        quote = after.snapshot["foreign_settlement"]
        assert Decimal(quote["allocated_book_amount"]) == Decimal("140.07" if pure else "120.03")
        if not pure:
            assert quote["excess_advance"]["advance_rounding_adjustment_byn"] == "-0.01"
        rows = (await trade_settlement_report.report(session, org, date(2026, 7, 1), september))["rows"]
        advance, = [row for row in rows if row["account"] == "62.02"]
        assert advance["closing_byn"] == ("-140.07" if pure else "-0.03")
        if refund:
            paid = await session.get(BankImportReceipt, paid_id)
            assert paid.basis_digest == paid_digest
            assert paid.snapshot["foreign_settlement"]["allocated_book_amount"] == "0.03"
            flow = (await reports.report(session, org, refund_on.replace(day=1), refund_on))["cashflow_ledger"]
            assert (flow["external_outflow"], flow["closing"]) == ("0.04", "490.03")
