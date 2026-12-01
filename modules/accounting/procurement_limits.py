"""Article-level spending capacity using actual and reserved supplier outflows."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from modules.accounting import (
    expense_budget_analysis,
    expenses,
    procurement_limit_handoffs,
    service,
    supplier_expense_calendar,
    supplier_expense_payment_plans,
    supplier_plan_bank,
)
from modules.accounting.expense_models import ProcurementLimitReservation
from modules.accounting.expense_schemas import ProcurementReserve
from modules.finance import supplier_cashflow
from modules.finance.schemas import money_str
from modules.procurement.models import PurchaseRequest
from modules.procurement.ownership import PurchaseOwnership


def _amount(rows, field):
    return sum((Decimal(row[field]) for row in rows), Decimal(0))


class ExceptionApprovalRequired(ValueError):
    pass


def _verified_reservation(event):
    receipt = event.receipt
    fields = {
        "organization_id": event.organization_id, "ownership_id": event.ownership_id, "article_id": event.article_id,
        "revision": event.revision, "request_key": event.request_key, "command_hash": event.command_hash,
        "cash_on": event.cash_on.isoformat(), "state": event.state, "amount": money_str(event.amount), "actor": event.actor,
    }
    if not isinstance(receipt, dict) or any(receipt.get(key) != value for key, value in fields.items()):
        raise expenses.Conflict("Квитанция резерва закупки повреждена.")
    unsigned = {key: value for key, value in receipt.items() if key != "digest"}
    if expenses.digest(unsigned) != receipt.get("digest"):
        raise expenses.Conflict("Квитанция резерва закупки повреждена.")
    return receipt


async def _requests(session, org_id, article_id, first, last, exclude_ownership):
    model = ProcurementLimitReservation
    sequence = select(
        model.id, func.row_number().over(partition_by=model.ownership_id, order_by=model.revision.desc()).label("rank"),
    ).where(model.organization_id == org_id).subquery()
    query = select(model).join(sequence, sequence.c.id == model.id).where(
        sequence.c.rank == 1, model.state == "held", model.article_id == article_id, model.cash_on.between(first, last),
    )
    if exclude_ownership is not None:
        query = query.where(model.ownership_id != exclude_ownership)
    rows = (await session.scalars(query.order_by(model.id))).all()
    by_reservation = defaultdict(list)
    for transfer in await procurement_limit_handoffs.active(session, org_id, [row.id for row in rows]):
        by_reservation[transfer["reservation_id"]].append(transfer)
    return [_with_remaining(row, by_reservation[row.id]) for row in rows]


def _with_remaining(row, transfers):
    receipt = _verified_reservation(row)
    if not transfers:
        return receipt
    remaining = row.amount - _amount(transfers, "amount")
    if remaining < 0:
        raise expenses.Conflict("Переданные суммы превышают зарезервированный остаток.")
    return {**receipt, "remaining_amount": money_str(remaining), "active_handoffs": transfers}


async def _plans(session, org_id, article_id, first, last, today):
    cutoff = supplier_expense_calendar.day_cutoff(today)
    snapshot = await supplier_expense_payment_plans.plan_snapshot(session, org_id, today, known_before=cutoff)
    scoped = [plan for plan in snapshot["payment_plans"] if plan["state"] in {"planned", "approved"}
              and plan["status"] in {"planned", "approved", "requires_reconciliation"}
              and first <= date.fromisoformat(plan["planned_on"]) <= last]
    states = {plan["plan_id"]: plan["state"] for plan in scoped}
    items = await supplier_cashflow.payment_items(session, org_id, scoped, cutoff)
    catalog = await expenses.catalog(session, org_id)
    classified = await expenses.classify_supplier_expense_articles(
        session, org_id, {item["expense_entry_id"] for item in items}, catalog,
    )
    approved, pending, review = [], [], []
    for item in items:
        match = classified.get(item["expense_entry_id"])
        if match and match[0]["id"] != article_id:
            continue
        known = bool(match and item["cash_currency"] == item["currency"] == "BYN" and item["cash_amount"] is not None)
        if states[item["plan_id"]] == "approved":
            if known and item["status"] == "approved":
                approved.append({**item, "article_basis": match[1]})
            else:
                review.append(item)
        elif known:
            pending.append({**item, "article_basis": match[1]})
    return approved, pending, review


async def snapshot(session, org_id, year, month, article_id, *, revision=None, requested=None, exclude_ownership=None):
    await service.lock_organization(session, org_id)
    approval = await expenses.approved_budget(session, org_id, year, "BYN", "limit", revision=revision)
    if revision is not None and approval is None:
        return None
    identity = expense_budget_analysis.approval_identity(approval)
    cell = expense_budget_analysis._plan_cells(approval, month).get(article_id)
    if cell is None:
        catalog = await expenses.catalog(session, org_id)
        article = next((item for item in catalog["articles"] if item["id"] == article_id), None)
        if article is None:
            return None
    else:
        article = cell["article_snapshot"]
    limit = Decimal(cell["months"][month - 1]) if cell else None
    first, last = expenses._month_bounds(year, month)
    today = supplier_expense_calendar.today()

    async def ledger_rows(**bounds):
        actuals = await expenses.actuals(session, org_id, year, month, "cash", include_sources=True, **bounds)
        return [source for source in actuals["sources"] if source["article_id"] == article_id], actuals["unmatched_lines"]

    paid, unmatched = await ledger_rows(through=min(today, last)) if first <= today else ([], 0)
    registered, future_unmatched = await ledger_rows(from_on=max(first, today + timedelta(days=1))) if today < last else ([], 0)
    payable_registered = [source for source in registered if Decimal(source["amount"]) > 0]
    planning_ready = (await supplier_expense_calendar.schema_ready(session)
                      and await supplier_expense_payment_plans.schema_ready(session))
    approved, pending, review = await _plans(session, org_id, article_id, first, last, today) if planning_ready else ([], [], [])
    held_requests = await _requests(session, org_id, article_id, first, last, exclude_ownership)
    requires_review = bool(unmatched or future_unmatched or review or not planning_ready)
    paid_total = _amount(paid, "amount")
    held = sum((Decimal(row.get("remaining_amount", row["amount"])) for row in held_requests), Decimal(0))
    reserved = _amount(approved, "cash_amount") + _amount(payable_registered, "amount") + held
    capacity = limit - paid_total - reserved if limit is not None and not requires_review else None
    after_request = capacity - Decimal(requested) if requested is not None and capacity is not None else None
    return {
        "year": year, "month": month, "currency": "BYN", "as_of": today.isoformat(), "approval": identity,
        "article_id": article_id, "article_title": article["title"],
        "limit": money_str(limit) if limit is not None else None,
        "paid": money_str(paid_total), "reserved": money_str(reserved),
        "available": money_str(capacity) if capacity is not None else None,
        "requested": requested,
        "available_after_request": money_str(after_request) if after_request is not None else None,
        "exceeds_limit": after_request < 0 if after_request is not None else None,
        "coverage": "requires_review" if requires_review else "complete",
        "unmatched_paid_lines": unmatched, "unmatched_future_lines": future_unmatched,
        "paid_sources": paid, "registered_future_sources": payable_registered,
        "reserved_sources": approved, "request_reservations": held_requests,
        "pending_payment_plans": pending, "plans_requiring_review": review,
    }


async def _owned_request(session, org_id, request_id):
    return await session.scalar(select(PurchaseOwnership).where(
        PurchaseOwnership.organization_id == org_id, PurchaseOwnership.kind == "request",
        PurchaseOwnership.source_id == request_id,
    ))


async def _latest_request(session, ownership_id):
    model = ProcurementLimitReservation
    return await session.scalar(select(model).where(model.ownership_id == ownership_id).order_by(model.revision.desc()).limit(1))


async def read_request(session, org_id, request_id):
    owner = await _owned_request(session, org_id, request_id)
    if owner is None:
        return None
    last = await _latest_request(session, owner.id)
    transfers = await procurement_limit_handoffs.active(session, org_id, [last.id]) if last else []
    return {"request_id": request_id, "revision": last.revision if last else 0,
            "reservation": _verified_reservation(last) if last else None, "active_handoffs": transfers,
            "untransferred_amount": money_str(last.amount - _amount(transfers, "amount"))
            if last and last.state == "held" else None}


def request_summary(request):
    return {"id": request.id, "number": request.number, "item": request.item, "amount": money_str(request.amount)}


async def request_options(session, org_id, search):
    query = select(PurchaseRequest).join(
        PurchaseOwnership, PurchaseOwnership.source_id == PurchaseRequest.id,
    ).where(PurchaseOwnership.organization_id == org_id, PurchaseOwnership.kind == "request")
    if search:
        query = query.where(PurchaseRequest.number.icontains(search, autoescape=True)
                            | PurchaseRequest.item.icontains(search, autoescape=True))
    rows = (await session.scalars(query.order_by(PurchaseRequest.id.desc()).limit(31))).all()
    return {"requests": [request_summary(row) for row in rows[:30]], "more": len(rows) > 30}


async def request_workspace(session, org_id, request_id, state, article_id, cash_on, actor):
    source = await session.get(PurchaseRequest, request_id, populate_existing=True)
    owner = await _owned_request(session, org_id, request_id)
    if source is None or owner is None:
        return None
    result = {"request": request_summary(source), "preview": None, "candidates": [], "matched_orders": [],
              "active_handoffs": state["active_handoffs"]}
    if article_id is not None and cash_on is not None and source.amount > 0:
        result["preview"] = await snapshot(
            session, org_id, cash_on.year, cash_on.month, article_id,
            requested=money_str(source.amount), exclude_ownership=owner.id,
        )
    held = state["reservation"]
    if not held or held["state"] != "held" or not await procurement_limit_handoffs.ready(session):
        return result
    now = supplier_expense_calendar.today()
    orders = await procurement_limit_handoffs.linked_orders(session, org_id, request_ownership_id=owner.id)
    result["matched_orders"] = [{"id": order.id, "number": order.number} for _, _, order in orders]
    if state["active_handoffs"]:
        fulfilled = {str(key): row for key, row in (await supplier_plan_bank.fulfillment(session, org_id)).items()}
        result["active_handoffs"] = [
            {**row, "payment": fulfilled.get(row["plan_id"])} for row in state["active_handoffs"]
        ]
    if not orders or Decimal(state["untransferred_amount"]) <= 0:
        return result
    plans = (await supplier_expense_payment_plans.plan_snapshot(session, org_id, now))["payment_plans"]
    drafts = [plan for plan in plans if plan["status"] == "planned" and plan["currency"] == "BYN"
              and plan["planned_on"] == held["cash_on"] and plan["planned_on"] >= now.isoformat()
              and Decimal(plan["amount"]) <= Decimal(state["untransferred_amount"])]
    matches = await procurement_limit_handoffs.expense_matches(
        session, org_id, {plan["expense_entry_id"] for plan in drafts},
    )
    for link, order_owner, order in orders:
        for plan in drafts:
            entry_id = plan["expense_entry_id"]
            match = matches.get(entry_id)
            if match is None:
                continue
            supplier_id, expense_article_id, expense_id, version = match
            if supplier_id == order.supplier_id == order_owner.snapshot.get("supplier_id") and expense_article_id == held["article_id"]:
                result["candidates"].append({
                    "order_link_id": link.id, "order_id": order.id, "order_number": order.number,
                    "expense_id": expense_id, "expense_version": version, "expense_entry_id": entry_id,
                    "plan_id": plan["plan_id"], "plan_revision": plan["revision"], "cash_on": plan["planned_on"],
                    "amount": plan["amount"], "prepared_by_current_user": plan["actor"] == actor,
                })
    return result


async def record_request(session, org_id, request_id, actor, command, *, can_make_exception=False):
    await service.lock_organization(session, org_id)
    owner = await _owned_request(session, org_id, request_id)
    if owner is None:
        return None
    model = ProcurementLimitReservation
    key = str(command.request_key)
    command_hash = expenses.digest(command.model_dump(mode="json"))
    prior = await session.scalar(select(model).where(model.organization_id == org_id, model.request_key == key))
    if prior:
        if (prior.ownership_id, prior.actor, prior.command_hash) != (owner.id, actor, command_hash):
            raise expenses.Conflict("Ключ запроса уже использован.")
        return _verified_reservation(prior)
    latest = await _latest_request(session, owner.id)
    if command.expected_revision != (latest.revision if latest else 0):
        raise expenses.Conflict("Резерв заявки изменился. Обновите сведения.")
    if latest and await procurement_limit_handoffs.active(session, org_id, [latest.id]):
        raise expenses.Conflict("Часть резерва передана в план оплаты. Измените связанный план по действующему правилу.")

    if isinstance(command, ProcurementReserve):
        row = await session.scalar(select(PurchaseRequest).where(PurchaseRequest.id == request_id).with_for_update())
        if row is None or row.amount <= 0 or money_str(row.amount) != command.expected_request_amount:
            raise expenses.Conflict("Сумма заявки изменилась или отсутствует. Обновите заявку.")
        current = await snapshot(
            session, org_id, command.cash_on.year, command.cash_on.month, command.article_id,
            requested=command.expected_request_amount, exclude_ownership=owner.id,
        )
        if command.cash_on < supplier_expense_calendar.today():
            raise expenses.Conflict("Укажите будущую дату выплаты или сегодня.")
        if current is None or current["available"] is None:
            raise expenses.Conflict("Утвердите лимит по статье и завершите сверку.")
        if current["exceeds_limit"]:
            if not can_make_exception or command.exception_reason is None:
                raise ExceptionApprovalRequired("Превышение требует решения директора и обоснования.")
            if command.expected_available != current["available"]:
                raise expenses.Conflict("Доступная сумма изменилась. Сверьте превышение заново.")
        elif command.exception_reason is not None:
            raise expenses.Conflict("Превышения больше нет. Зарезервируйте заявку по обычному правилу.")
        state, article_id, amount, cash_on = "held", command.article_id, row.amount, command.cash_on
        decision = {
            "limit_approval": current["approval"], "available_before": current["available"],
            "available_after": current["available_after_request"], "exception_reason": command.exception_reason,
        }
    else:
        if latest is None or latest.state != "held":
            raise expenses.Conflict("У заявки нет действующего резерва.")
        state, article_id, amount, cash_on = "released", latest.article_id, latest.amount, latest.cash_on
        decision = {"release_reason": command.reason}

    event = model(organization_id=org_id, ownership_id=owner.id, article_id=article_id, amount=amount, cash_on=cash_on,
                  revision=command.expected_revision + 1, request_key=key, command_hash=command_hash, state=state, actor=actor)
    receipt = {
        "organization_id": org_id, "ownership_id": owner.id, "request_id": request_id, "article_id": article_id,
        "amount": money_str(amount), "currency": "BYN", "cash_on": cash_on.isoformat(), "revision": event.revision,
        "request_key": key, "command_hash": command_hash, "actor": actor, "state": state, **decision,
    }
    event.receipt = {**receipt, "digest": expenses.digest(receipt)}
    session.add(event)
    await session.flush()
    return _verified_reservation(event)
