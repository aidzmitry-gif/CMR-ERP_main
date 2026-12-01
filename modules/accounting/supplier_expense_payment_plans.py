"""Partial supplier payment plans against an exact verified expense payable."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import Field
from sqlalchemy import and_, func, select, text

from core.services.auth import get_current_user
from modules.accounting import (
    bank_account_mapping,
    fx_revaluation,
    service,
    supplier_expense_calendar,
    supplier_plan_bank,
)
from modules.accounting.models import (
    Account,
    Audit,
    BankAccountMapping,
    Entry,
    SupplierExpensePaymentTerm,
)
from modules.accounting.return_payout_approval import _is_scoped_director
from modules.accounting.routes import member
from modules.accounting.schemas import FxRateInput, Input, Money


class RevisionInput(Input):
    request_key: UUID
    expected_revision: int = Field(ge=0, strict=True)
    reason: str | None = Field(default=None, min_length=1, max_length=1000)


class PlanInput(RevisionInput):
    planned_on: date = Field(lt=date.max)
    currency: Literal["BYN", "USD", "EUR"]
    amount: Money = Field(gt=0)
    bank_mapping_id: int = Field(gt=0, strict=True)
    rate: FxRateInput | None = None


class DecisionInput(RevisionInput):
    expected_revision: int = Field(gt=0, strict=True)
    reason: str = Field(min_length=1, max_length=1000)


class LimitTransferInput(Input):
    order_link_id: int = Field(gt=0, strict=True)
    reservation_revision: int = Field(gt=0, strict=True)
    evidence: str = Field(min_length=5, max_length=1000, pattern=r"\S")


class ApprovalInput(RevisionInput):
    expected_revision: int = Field(gt=0, strict=True)
    limit_byn: Money = Field(gt=0)
    procurement_reserve: LimitTransferInput | None = None


TERMS = ("planned_on", "currency", "amount", "bank_mapping_id", "rate", "rate_scale",
         "rate_date", "rate_source", "estimate_byn")
router = APIRouter(tags=["Планы оплаты поставщиков"])
PATH = "/organizations/{org_id}/supplier-expense-calendar"
PLANS = PATH + "/{entry_id}/payment-plans"


async def schema_ready(session):
    return session.get_bind().dialect.name == "postgresql" and bool(await session.scalar(text("""
        SELECT to_regprocedure('accounting.guard_supplier_expense_payment_plan()') IS NOT NULL
            AND (SELECT count(*)=2 FROM pg_trigger
                 WHERE tgrelid=to_regclass('accounting.supplier_expense_payment_plan')
                   AND tgname IN ('exact_supplier_expense_payment_plan','immutable_supplier_expense_payment_plan')
                   AND tgenabled IN ('O','A'))
    """)))


async def _require_schema(session):
    if not await schema_ready(session):
        raise service.AccountingError("Supplier expense plans require their verified accounting schema")


def _snapshot(row):
    snapshot = {**row}
    snapshot["plan_id"] = str(row["plan_id"])
    snapshot["request_key"] = str(row["request_key"])
    for key in ("amount", "estimate_byn", "limit_byn", "rate"):
        if row[key] is not None:
            snapshot[key] = format(row[key], "f")
    for key in ("planned_on", "rate_date", "recorded_at"):
        if row[key] is not None:
            snapshot[key] = row[key].isoformat()
    snapshot["fx_estimate"] = row["currency"] != "BYN"
    return snapshot


def _payables(snapshot):
    return {row["source"]["entry_id"]: row for row in snapshot["payables"] if row["source"] is not None}


async def _latest(session, org_id, as_of, entry_id=None):
    cutoff = supplier_expense_calendar.day_cutoff(as_of)
    return (await session.execute(text("""
        SELECT DISTINCT ON (plan_id) * FROM accounting.supplier_expense_payment_plan
        WHERE organization_id=:org AND recorded_at<:cutoff
          AND (CAST(:expense AS integer) IS NULL OR expense_entry_id=:expense)
        ORDER BY plan_id, revision DESC
    """), {"org": org_id, "cutoff": cutoff, "expense": entry_id})).mappings().all()


def _planned_terms(data):
    terms = {key: getattr(data, key) for key in TERMS[:4]}
    if data.currency == "BYN":
        if data.rate is not None:
            raise service.AccountingError("A BYN plan does not use a currency rate")
        return {**terms, "estimate_byn": data.amount, **dict.fromkeys(TERMS[4:8])}
    rate = data.rate
    if rate is None or rate.currency != data.currency or rate.rate_date > supplier_expense_calendar.today():
        raise service.AccountingError("Supply a dated forecast rate for the expense currency")
    estimate = fx_revaluation._converted(data.amount, rate.rate, rate.rate_scale)
    if not 0 < estimate < Decimal("1000000000000000000"):
        raise service.AccountingError("Estimated BYN amount falls outside the supported range")
    return {**terms, "estimate_byn": estimate, "rate": rate.rate, "rate_scale": rate.rate_scale,
            "rate_date": rate.rate_date, "rate_source": rate.rate_source}


async def _historical_account_versions(session, org_id, account_ids, cutoff):
    pinned_codes = select(Account.code).where(Account.organization_id == org_id, Account.id.in_(account_ids))
    versions = (await session.scalars(select(Account).where(
        Account.organization_id == org_id, Account.code.in_(pinned_codes),
    ).order_by(Account.valid_from.desc(), Account.id.desc()))).all()
    excluded = set((await session.execute(select(
        Audit.detail["code"].as_string(), Audit.detail["valid_from"].as_string(),
    ).where(
        Audit.organization_id == org_id, Audit.action == "account_version_created",
        Audit.created_at >= cutoff,
    ))).all())
    by_id = {account.id: account for account in versions}
    by_code = defaultdict(list)
    for account in versions:
        if (account.code, account.valid_from.isoformat()) not in excluded:
            by_code[account.code].append(account)
    return by_id, by_code


async def _valid_bank_mappings(session, org_id, plans, *, historical_cutoff=None):
    ids = {plan["bank_mapping_id"] for plan in plans}
    if not ids:
        return set()
    mappings = {row.id: row for row in (await session.scalars(select(BankAccountMapping).where(
        BankAccountMapping.organization_id == org_id, BankAccountMapping.id.in_(ids),
    ))).all()}
    closed_later = set()
    if historical_cutoff is not None:
        accounts, account_versions = await _historical_account_versions(
            session, org_id, {row.ledger_account_id for row in mappings.values()}, historical_cutoff,
        )
        closed_later = set((await session.scalars(select(Audit.detail["after"]["mapping_id"].as_integer()).where(
            Audit.organization_id == org_id, Audit.action == "bank_account_mapping_closed",
            Audit.created_at >= historical_cutoff,
        ))).all())
    valid = set()
    for mapping_id, on, currency in {_bank_key(plan) for plan in plans}:
        mapping = mappings.get(mapping_id)
        if mapping is None or mapping.currency not in {"BYN", currency}:
            continue
        if historical_cutoff is not None:
            if (mapping.created_at < historical_cutoff and mapping.valid_from <= on
                    and (mapping.valid_to is None or mapping_id in closed_later or on < mapping.valid_to)):
                pinned = accounts.get(mapping.ledger_account_id)
                if pinned is not None:
                    effective = next((row for row in account_versions[pinned.code] if row.valid_from <= on), None)
                    if effective is pinned:
                        valid.add((mapping_id, on, currency))
            continue
        try:
            current = await bank_account_mapping.resolve_fingerprint(
                session, org_id, provider=mapping.provider, external_account=mapping.external_account,
                currency=mapping.currency, on=on,
            )
        except HTTPException as exc:
            if exc.status_code not in {409, 422}:
                raise
            continue
        if current["mapping_id"] == mapping_id:
            valid.add((mapping_id, on, currency))
    return valid


def _bank_key(plan):
    return plan["bank_mapping_id"], plan["planned_on"], plan["currency"]


async def _posted_cutoff(session, org_id, on, horizon, *, known_before=None):
    query = select(func.max(Entry.posting_date)).where(
        Entry.organization_id == org_id, Entry.posting_date > on, Entry.posting_date <= horizon,
    )
    if known_before is not None:
        query = query.where(Entry.created_at < known_before)
    return await session.scalar(query) or on


async def _validate_active(session, org_id, entry_id, plan_id, terms, on):
    payable = _payables(await supplier_expense_calendar.calendar(session, org_id, on)).get(entry_id)
    if payable is None or payable["currency"] != terms["currency"]:
        raise service.AccountingError("Reconcile the exact open expense in its original currency first")
    if terms["planned_on"] < on or _bank_key(terms) not in await _valid_bank_mappings(session, org_id, [terms]):
        raise service.AccountingError("Select a current or future plan date and an effective bank account")
    fulfilled = await supplier_plan_bank.fulfillment(session, org_id)
    others = [row for row in await _latest(session, org_id, on, entry_id)
              if row["state"] != "cancelled" and row["plan_id"] != plan_id and row["plan_id"] not in fulfilled]
    horizon = max(row["planned_on"] for row in [terms, *others])
    through = await supplier_plan_bank.booked_through(session, org_id, entry_id)
    cutoff = await _posted_cutoff(session, org_id, on, max(horizon, through or on))
    if cutoff > on:
        projected = _payables(await supplier_expense_calendar.calendar(session, org_id, cutoff)).get(entry_id)
        if projected is None or projected["currency"] != terms["currency"]:
            raise service.AccountingError("Reconcile already posted movements before the planned payment dates")
        outstanding = min(Decimal(payable["outstanding"]), Decimal(projected["outstanding"]))
    else:
        outstanding = Decimal(payable["outstanding"])
    if sum((row["amount"] for row in others), terms["amount"]) > outstanding:
        raise service.AccountingError("Supplier expense plans exceed the open payable")

async def record(session, org_id, entry_id, plan_id, data, state, actor):
    from modules.accounting import procurement_limit_handoffs

    await service.lock_organization(session, org_id)
    await _require_schema(session)
    plan_id = plan_id or data.request_key
    keys = {"org": org_id, "expense": entry_id, "plan": plan_id}
    previous = (await session.execute(text("""
        SELECT * FROM accounting.supplier_expense_payment_plan
        WHERE organization_id=:org AND plan_id=:plan AND revision=:expected
    """), {"org": org_id, "plan": plan_id, "expected": data.expected_revision})).mappings().one_or_none()
    if previous is None and (data.expected_revision != 0 or state != "planned"):
        raise service.AccountingError("Supplier payment plan changed; reload it")
    if previous is not None and (previous["expense_entry_id"] != entry_id or previous["state"] == "cancelled"):
        raise service.AccountingError("Select an active payment plan of this expense")
    limit = data.limit_byn if state == "approved" else None
    terms = _planned_terms(data) if state == "planned" else {key: previous[key] for key in TERMS}
    if previous is not None and terms["planned_on"] != previous["planned_on"] and not data.reason:
        raise service.AccountingError("Enter the reason for changing the planned payment date")
    facts = {**terms, "state": state, "reason": data.reason, "limit_byn": limit, "actor": actor,
             "expense_entry_id": entry_id, "plan_id": plan_id, "revision": data.expected_revision + 1}
    saved = (await session.execute(text("""
        SELECT * FROM accounting.supplier_expense_payment_plan
        WHERE organization_id=:org AND request_key=:request
    """), {"org": org_id, "request": data.request_key})).mappings().one_or_none()
    if saved is not None:
        if any(saved[key] != val for key, val in facts.items()):
            raise service.AccountingError("Request key is already bound to different payment plan facts")
        result = _snapshot(saved)
        if state == "approved":
            handoff = await procurement_limit_handoffs.by_plan(session, org_id, plan_id)
            if handoff and handoff["plan_revision"] != saved["revision"]:
                handoff = None
            command = data.procurement_reserve.model_dump(mode="json") if data.procurement_reserve else None
            if (handoff["basis"] if handoff else None) != command:
                raise service.AccountingError("Повтор команды содержит другое основание передачи резерва.")
            if handoff:
                result["procurement_reserve"] = handoff
        return result
    if await supplier_plan_bank.fulfillment(session, org_id, plan_id):
        raise service.AccountingError("A fulfilled supplier payment plan is immutable")
    head = await session.scalar(text("""
        SELECT max(revision) FROM accounting.supplier_expense_payment_plan
        WHERE organization_id=:org AND plan_id=:plan
    """), {"org": org_id, "plan": plan_id})
    if (head or 0) != data.expected_revision:
        raise service.AccountingError("Supplier payment plan changed; reload it")
    if state == "planned" and previous is not None and await procurement_limit_handoffs.by_plan(session, org_id, plan_id):
        raise service.AccountingError("Для изменения условий отмените связанный план. Резерв вернётся к заявке.")
    if state == "approved" and (previous["state"] != "planned" or previous["actor"] == actor
                                or limit < terms["estimate_byn"]):
        raise service.AccountingError("Approval needs a separate director and a limit covering the estimate")
    if state != "cancelled":
        await _validate_active(session, org_id, entry_id, plan_id, terms, supplier_expense_calendar.today())
    row = (await session.execute(text("""
        INSERT INTO accounting.supplier_expense_payment_plan
            (organization_id, expense_entry_id, plan_id, revision, request_key, state, planned_on, currency,
             amount, bank_mapping_id, rate, rate_scale, rate_date, rate_source, estimate_byn, limit_byn, reason, actor)
        VALUES (:org, :expense, :plan, :revision, :request, :state, :planned_on, :currency, :amount,
                :bank_mapping_id, :rate, :rate_scale, :rate_date, :rate_source, :estimate_byn, :limit_byn, :reason, :actor)
        RETURNING *
    """), {**keys, **facts, "request": data.request_key})).mappings().one()
    result = _snapshot(row)
    if state == "approved" and data.procurement_reserve:
        result["procurement_reserve"] = await procurement_limit_handoffs.record(
            session, org_id, result, data.procurement_reserve,
        )
    return result


async def _plan_sources(session, org_id, entry_ids, on, known_before):
    if not entry_ids:
        return {}
    term = SupplierExpensePaymentTerm
    query = select(Entry, term).outerjoin(term, and_(
        term.organization_id == Entry.organization_id, term.expense_entry_id == Entry.id,
        term.effective_on <= on, term.recorded_at < known_before,
    )).where(
        Entry.organization_id == org_id, Entry.id.in_(entry_ids), Entry.operation == "inventory_late_cost",
        Entry.posting_date <= on, Entry.created_at < known_before,
    ).order_by(Entry.id, term.revision.desc().nulls_last())
    sources = {}
    for entry, contract_term in (await session.execute(query)).all():
        identity = supplier_expense_calendar.EXPENSE_SOURCE.fullmatch(entry.source)
        if identity and entry.id not in sources:
            sources[entry.id] = {
                "expense_source": {"entry_id": entry.id, "expense_id": int(identity[1]),
                                   "source_version": entry.source_version},
                "contract_term": supplier_expense_calendar.term_snapshot(contract_term) if contract_term else None,
            }
    return sources


async def plan_snapshot(session, org_id, on, *, known_before=None, include_customer_groups=False, include_direct=False):
    await _require_schema(session)
    snapshot = await supplier_expense_calendar.calendar(
        session, org_id, on, known_before=known_before, include_uncovered=True,
        include_customer_groups=include_customer_groups,
    )
    payables = _payables(snapshot)
    plans = await _latest(session, org_id, on)
    sources = await _plan_sources(
        session, org_id, {plan["expense_entry_id"] for plan in plans}, on,
        known_before or supplier_expense_calendar.day_cutoff(on),
    )
    live = on == supplier_expense_calendar.today()
    include_known_future = live or known_before is not None
    fulfilled = await supplier_plan_bank.fulfillment(
        session, org_id, as_of=None if include_known_future else on, known_before=known_before,
    )
    totals = defaultdict(Decimal)
    horizons = {}
    bank_conflicts = defaultdict(list)
    direct = {}
    for payable in snapshot["payables"]:
        if evidence := payable.get("reconciliation_bank_payments"):
            for source in payable["source_candidates"]:
                bank_conflicts[source["entry_id"]].extend(evidence)
    for plan in plans:
        if plan["state"] != "cancelled" and plan["plan_id"] not in fulfilled:
            entry = plan["expense_entry_id"]
            totals[entry] += plan["amount"]
            horizons[entry] = max(horizons.get(entry, on), plan["planned_on"])
    if include_known_future:
        statements, future_conflicts, direct = await supplier_expense_calendar.future_statement_context(
            session, org_id, on, horizons.keys() | payables.keys(), known_before=known_before,
            include_direct=include_direct,
        )
        for entry, posting_on in statements.items():
            if entry in horizons:
                horizons[entry] = max(horizons[entry], posting_on)
        for entry, evidence in future_conflicts.items():
            bank_conflicts[entry].extend(evidence)
        if future_conflicts:
            for payable in snapshot["payables"]:
                evidence = {row["entry_id"]: row for source in payable["source_candidates"]
                            for row in bank_conflicts.get(source["entry_id"], ())}
                if evidence:
                    payable["reconciliation_bank_payments"] = list(evidence.values())
        for payment in fulfilled.values():
            entry = payment["expense_entry_id"]
            if entry in horizons:
                horizons[entry] = max(horizons[entry], date.fromisoformat(payment["posting_date"]))
    projections = {on: payables}
    cutoffs = {}
    for horizon in sorted(set(horizons.values())):
        cutoff = (
            await _posted_cutoff(session, org_id, on, horizon, known_before=known_before)
            if include_known_future else on
        )
        cutoffs[horizon] = cutoff
        if cutoff not in projections:
            projections[cutoff] = _payables(await supplier_expense_calendar.calendar(
                session, org_id, cutoff, known_before=known_before,
            ))
    valid_banks = await _valid_bank_mappings(session, org_id, plans, historical_cutoff=None if live else known_before)
    returns = await supplier_plan_bank.payment_returns(
        session, org_id, as_of=None if include_known_future else on, known_before=known_before,
    )
    returns_by_original = {row["original_entry_id"]: row for row in returns.values()}
    rows = []
    for plan in sorted(plans, key=lambda row: (row["planned_on"], row["plan_id"])):
        entry = plan["expense_entry_id"]
        saved = {**_snapshot(plan), **sources.get(entry, {"expense_source": None, "contract_term": None})}
        payable = payables.get(entry)
        projected = projections[cutoffs[horizons[entry]]].get(entry) if entry in horizons else payable
        posted = fulfilled.get(plan["plan_id"])
        if posted is not None:
            status = "fulfilled" if posted["posting_date"] <= on.isoformat() else "statement_recorded"
            returned = returns_by_original.get(posted["entry_id"])
            payment_return = {"payment_return": returned} if returned is not None else {}
            rows.append({**saved, "status": status, "plan_overdue": False,
                         "fulfillment": posted, **payment_return})
            continue
        status = plan["state"]
        if status != "cancelled" and (
            entry in bank_conflicts or payable is None or payable["currency"] != plan["currency"]
            or projected is None or projected["currency"] != plan["currency"]
            or totals[entry] > min(Decimal(payable["outstanding"]), Decimal(projected["outstanding"]))
            or _bank_key(plan) not in valid_banks
        ):
            status = "requires_reconciliation"
        if status == "requires_reconciliation" and entry in bank_conflicts:
            saved["reconciliation_bank_payments"] = bank_conflicts[entry]
        rows.append({**saved, "status": status, "plan_overdue": status in {"planned", "approved"}
                     and plan["planned_on"] < on})
    result = {**snapshot, "payment_plans": rows}
    if include_direct:
        result["future_direct_payments"] = direct
    return result


@router.get(PATH + "/payment-plans")
async def get_plans(org_id: int, response: Response, as_of: date | None = None, ctx=Depends(member)):
    today = supplier_expense_calendar.today()
    on = as_of or today
    if on > today or on == date.max:
        raise HTTPException(422, "Choose a payment plan snapshot no later than today")
    response.headers["Cache-Control"] = "private, no-store"
    cutoff = supplier_expense_calendar.day_cutoff(on) if on < today else None
    snapshot = await plan_snapshot(ctx[0], org_id, on, known_before=cutoff)
    return {**snapshot, "access": {"can_revise_payment_plans": ctx[2] in {"accountant", "chief"}}}


@router.get(PLANS + "/{plan_id}")
async def get_plan_history(org_id: int, entry_id: int, plan_id: UUID, response: Response, ctx=Depends(member)):
    from modules.accounting import procurement_limit_handoffs

    await _require_schema(ctx[0])
    revisions = (await ctx[0].execute(text("""
        SELECT * FROM accounting.supplier_expense_payment_plan
        WHERE organization_id=:org AND expense_entry_id=:expense AND plan_id=:plan
        ORDER BY revision
    """), {"org": org_id, "expense": entry_id, "plan": plan_id})).mappings().all()
    if not revisions:
        raise HTTPException(404, "План оплаты не найден.")
    response.headers["Cache-Control"] = "private, no-store"
    posted = await supplier_plan_bank.fulfillment(ctx[0], org_id, plan_id)
    fulfillment = posted.get(plan_id)
    returns = await supplier_plan_bank.payment_returns(ctx[0], org_id) if fulfillment else {}
    returned = next((row for row in returns.values() if row["plan_id"] == str(plan_id)), None)
    handoff = await procurement_limit_handoffs.by_plan(ctx[0], org_id, plan_id)
    return {"revisions": [_snapshot(row) for row in revisions], "fulfillment": fulfillment,
            **({"procurement_reserve": handoff} if handoff is not None else {}),
            **({"payment_return": returned} if returned is not None else {})}

@router.post(PLANS, status_code=201)
async def create_plan(org_id: int, entry_id: int, data: PlanInput, ctx=Depends(member)):
    if data.expected_revision != 0:
        raise HTTPException(422, "A new payment plan starts at revision zero")
    return await record(ctx[0], org_id, entry_id, None, data, "planned", ctx[1])


@router.put(PLANS + "/{plan_id}")
async def revise_plan(org_id: int, entry_id: int, plan_id: UUID, data: PlanInput, ctx=Depends(member)):
    if data.expected_revision == 0:
        raise HTTPException(422, "Choose the saved revision to change")
    return await record(ctx[0], org_id, entry_id, plan_id, data, "planned", ctx[1])


@router.post(PLANS + "/{plan_id}/approve")
async def approve_plan(org_id: int, entry_id: int, plan_id: UUID, data: ApprovalInput,
                       ctx=Depends(member), user=Depends(get_current_user)):
    session, actor, book_role = ctx
    # Refresh identity only after taking the same lock as ledger postings and plan edits.
    await service.lock_organization(session, org_id)
    await _require_schema(session)
    if not await _is_scoped_director(session, user, book_role) or not await session.scalar(
        text("SELECT accounting.is_supplier_payment_plan_director(:actor)"), {"actor": actor}
    ):
        raise HTTPException(403, "Решение по плану принимает директор.")
    return await record(session, org_id, entry_id, plan_id, data, "approved", actor)


@router.post(PLANS + "/{plan_id}/cancel")
async def cancel_plan(org_id: int, entry_id: int, plan_id: UUID, data: DecisionInput, ctx=Depends(member)):
    return await record(ctx[0], org_id, entry_id, plan_id, data, "cancelled", ctx[1])
