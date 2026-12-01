"""Transfer a procurement hold when the exact supplier plan is approved."""

from datetime import date
from decimal import Decimal

from sqlalchemy import bindparam, select, text
from sqlalchemy.dialects.postgresql import JSONB

from modules.accounting import expenses, service, supplier_expense_calendar
from modules.accounting.models import Entry
from modules.finance.schemas import money_str
from modules.procurement.additional_expenses import (
    AdditionalExpenseDocument,
    AdditionalExpenseRevision,
)
from modules.procurement.models import PurchaseOrder
from modules.procurement.ownership import OrderRequestLink, PurchaseOwnership


async def ready(session):
    return session.get_bind().dialect.name == "postgresql" and bool(
        await session.scalar(text("SELECT to_regclass('accounting.procurement_limit_handoff') IS NOT NULL"))
    )


def _verified(row):
    receipt = row["receipt"]
    unsigned = {key: value for key, value in receipt.items() if key != "digest"}
    if (
        expenses.digest(unsigned) != receipt.get("digest")
        or receipt.get("basis") != row["command"]
        or (receipt["organization_id"], receipt["plan_id"], receipt["plan_revision"], receipt["reservation_id"],
            receipt["order_link_id"], receipt["amount"]) !=
        (row["organization_id"], str(row["plan_id"]), row["plan_revision"], row["reservation_id"],
         row["order_link_id"], money_str(row["amount"]))
    ):
        raise service.AccountingError("Квитанция передачи резерва повреждена.")
    return receipt


async def by_plan(session, org_id, plan_id):
    if not await ready(session):
        return None
    row = (await session.execute(text("""
        SELECT * FROM accounting.procurement_limit_handoff WHERE organization_id=:org AND plan_id=:plan
    """), {"org": org_id, "plan": plan_id})).mappings().one_or_none()
    return _verified(row) if row else None


async def active(session, org_id, reservation_ids):
    if not reservation_ids or not await ready(session):
        return []
    rows = (await session.execute(text("""
        SELECT h.* FROM accounting.procurement_limit_handoff h
        JOIN LATERAL (
          SELECT state FROM accounting.supplier_expense_payment_plan p
          WHERE p.organization_id=h.organization_id AND p.plan_id=h.plan_id
          ORDER BY p.revision DESC LIMIT 1
        ) latest ON latest.state='approved'
        WHERE h.organization_id=:org AND h.reservation_id=ANY(:reservations)
        ORDER BY h.reservation_id,h.plan_id
    """), {"org": org_id, "reservations": list(reservation_ids)})).mappings().all()
    return [_verified(row) for row in rows]


async def expense_matches(session, org_id, entry_ids):
    """Resolve posted obligations to their immutable document version, supplier and article."""
    if not entry_ids:
        return {}
    entries = (await session.scalars(select(Entry).where(
        Entry.id.in_(entry_ids), Entry.organization_id == org_id, Entry.operation == "inventory_late_cost",
    ))).all()
    origins = {}
    for entry in entries:
        origin = supplier_expense_calendar.EXPENSE_SOURCE.fullmatch(entry.source)
        if origin is not None:
            origins[entry.id] = (int(origin[1]), entry.source_version)
    if not origins:
        return {}
    rows = (await session.execute(select(
        AdditionalExpenseRevision.expense_id, AdditionalExpenseRevision.version, AdditionalExpenseRevision.document,
    ).join(AdditionalExpenseDocument).where(
        AdditionalExpenseDocument.organization_id == org_id,
        AdditionalExpenseRevision.expense_id.in_({identity[0] for identity in origins.values()}),
    ))).all()
    documents = {(expense_id, version): document for expense_id, version, document in rows}
    catalog = await expenses.catalog(session, org_id)
    classified = await expenses.classify_supplier_expense_articles(session, org_id, set(origins), catalog)
    matches = {}
    for entry_id, identity in origins.items():
        document = documents.get(identity, {})
        supplier_id = (document.get("registration") or {}).get("supplier_id")
        if supplier_id and entry_id in classified:
            matches[entry_id] = (supplier_id, classified[entry_id][0]["id"], *identity)
    return matches


async def linked_orders(session, org_id, request_ownership_id=None, link_id=None):
    query = select(OrderRequestLink, PurchaseOwnership, PurchaseOrder).join(
        PurchaseOwnership, OrderRequestLink.order_ownership_id == PurchaseOwnership.id,
    ).join(PurchaseOrder, PurchaseOrder.id == PurchaseOwnership.source_id).where(
        OrderRequestLink.organization_id == org_id, PurchaseOwnership.organization_id == org_id,
        PurchaseOwnership.kind == "order",
    )
    if request_ownership_id is not None:
        query = query.where(OrderRequestLink.request_ownership_id == request_ownership_id)
    if link_id is not None:
        query = query.where(OrderRequestLink.id == link_id)
    return (await session.execute(query.order_by(OrderRequestLink.id))).all()


async def record(session, org_id, plan, command):
    from modules.accounting.procurement_limits import _latest_request, _verified_reservation

    if not await ready(session):
        raise service.AccountingError("Передача резерва требует обновления схемы.")
    linked = await linked_orders(session, org_id, link_id=command.order_link_id)
    if not linked:
        raise service.AccountingError("Связь заявки и заказа поставщику не найдена в этом юрлице.")
    (link, order_owner, order), = linked
    held = await _latest_request(session, link.request_ownership_id)
    if held is None or held.organization_id != org_id or held.state != "held" or held.revision != command.reservation_revision:
        raise service.AccountingError("Резерв заявки изменился. Обновите сведения.")
    _verified_reservation(held)
    paid_date = date.fromisoformat(plan["planned_on"])
    if plan["currency"] != "BYN" or paid_date != held.cash_on:
        raise service.AccountingError("Валюта и дата плана должны совпадать с резервом заявки.")
    amount = Decimal(plan["amount"])
    transfers = await active(session, org_id, [held.id])
    if amount + sum((Decimal(item["amount"]) for item in transfers), Decimal(0)) > held.amount:
        raise service.AccountingError("Сумма плана превышает непереданный остаток резерва заявки.")

    entry_id = plan["expense_entry_id"]
    match = (await expense_matches(session, org_id, {entry_id})).get(entry_id)
    if match is None:
        raise service.AccountingError("Укажите проверенный расход поставщика.")
    supplier_id, article_id, expense_id, expense_version = match
    if supplier_id != order.supplier_id or supplier_id != order_owner.snapshot.get("supplier_id"):
        raise service.AccountingError("Сопоставьте поставщика заказа и проведённого расхода по справочнику.")
    if article_id != held.article_id:
        raise service.AccountingError("Статья обязательства должна совпадать со статьёй резерва.")

    payload = command.model_dump(mode="json")
    receipt = {
        "organization_id": org_id, "plan_id": plan["plan_id"], "plan_revision": plan["revision"],
        "reservation_id": held.id, "reservation_digest": held.receipt["digest"], "order_link_id": link.id,
        "order_id": order.id, "expense_entry_id": entry_id, "expense_document_id": expense_id,
        "expense_version": expense_version, "article_id": held.article_id, "cash_on": paid_date.isoformat(),
        "amount": money_str(amount), "actor": plan["actor"], "basis": payload,
    }
    sealed = {**receipt, "digest": expenses.digest(receipt)}
    await session.execute(text("""
        INSERT INTO accounting.procurement_limit_handoff
          (organization_id,plan_id,plan_revision,reservation_id,order_link_id,amount,command,receipt)
        VALUES (:organization_id,CAST(:plan_id AS uuid),:plan_revision,:reservation_id,:order_link_id,:amount,:command,:receipt)
    """).bindparams(bindparam("command", type_=JSONB), bindparam("receipt", type_=JSONB)), {key: receipt[key] for key in
         ("organization_id", "plan_id", "plan_revision", "reservation_id", "order_link_id")} |
        {"amount": amount, "command": payload, "receipt": sealed})
    return sealed
