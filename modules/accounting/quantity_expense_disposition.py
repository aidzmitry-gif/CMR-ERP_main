"""Read-only attribution of the late freight share of one zero-cost FIFO issue."""

from collections import Counter, defaultdict
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from modules.accounting import service
from modules.accounting.models import ShipmentAccountingReceipt
from modules.accounting.shipment_cost_split import split_cost_basis
from modules.accounting.shipment_preview import canonical, shipment_cost_shares
from modules.accounting.shipment_return_split import _at_boundary
from modules.accounting.shipment_source_valuation import _proportion

RETURN_FREIGHT_HOLD = ("Расход не проведён: товар из поступления уже возвращён с нулевой "
                       "себестоимостью. Для этой партии нужен отдельный расчёт расходов.")


async def route_return_freight(session, calculated, cutoff, before_entry):
    from modules.accounting.closing_commands import checksum

    removals = Counter()
    additions = []
    for pool in calculated["pools"]:
        for movement in pool["movements"]:
            if not movement.get("quantity_only") or not movement["destinations"]:
                continue
            [source] = movement["baseline"]["layers"]
            try:
                async with session.begin_nested():
                    routed = await session.scalar(text("""
                        SELECT accounting.return_freight_destinations(:org,:receipt,:entry,:line,:day,:token,:old,:new)
                    """), {"org": calculated["organization_id"], "receipt": movement["receipt_id"],
                            "entry": source["source_entry_id"], "line": source["source_line_id"],
                            "day": cutoff, "token": before_entry,
                            "old": Decimal(movement["baseline"]["amount_byn"]) * 100,
                            "new": Decimal(movement["prospective"]["amount_byn"]) * 100})
            except DBAPIError as exc:
                if getattr(exc.orig, "sqlstate", None) != "P0001":
                    raise
                raise service.AccountingError(RETURN_FREIGHT_HOLD) from exc
            if routed is not None:
                additions.extend(routed)
                removals.update(canonical({"kind": "shipment_split", "identity": movement["receipt_id"], **row})
                                for row in movement["destinations"])
    if not removals:
        raise service.AccountingError(RETURN_FREIGHT_HOLD)

    destinations = []
    for row in calculated["destinations"]:
        fingerprint = canonical(row)
        if removals[fingerprint]:
            removals[fingerprint] -= 1
        else:
            destinations.append(row)
    destinations.extend(additions)
    if any(removals.values()) or sum(Decimal(row["delta_byn"]) for row in destinations) != sum(
        Decimal(row["delta_byn"]) for row in calculated["destinations"]
    ):
        raise service.AccountingError("Поздний расход по возврату не сходится с суммой исходного акта.")
    updated = {key: value for key, value in calculated.items() if key != "basis_digest"}
    return {**updated, "destinations": destinations,
            "basis_digest": checksum({**updated, "destinations": destinations})}


async def separate_return_freight_lines(session, org, rows):
    """Separate the ledger of a typed return layer from ordinary purchase layers."""
    value_candidates, credit_candidates, reversal_candidates = [], [], []
    for entry, line in rows:
        if not ((line.dimensions or {}).get("lot") or "").startswith("return:"):
            continue
        if entry.rule_version == "late-cost-pool-v3" and line.quantity is None:
            value_candidates.append(line.id)
        elif entry.operation == service.POOL_EXPENSE_REVERSAL and line.side == "credit" and line.quantity is None:
            reversal_candidates.append(line.id)
        elif entry.operation == "inventory_sale" and line.side == "credit" and line.quantity is not None:
            credit_candidates.append(line.id)
    if not (value_candidates or credit_candidates or reversal_candidates) or session.get_bind().dialect.name != "postgresql":
        return rows, []
    keys = set()
    if value_candidates and await session.scalar(text(
        "SELECT to_regclass('accounting.return_freight_value_link') IS NOT NULL"
    )):
        keys.update((await session.scalars(text("""
            SELECT l.value_line_id FROM accounting.return_freight_value_link l
            JOIN accounting.late_pool_package p ON p.id=l.package_id
            WHERE p.organization_id=:org AND l.value_line_id=ANY(CAST(:ids AS integer[]))
        """), {"org": org, "ids": value_candidates})).all())
    if credit_candidates and await session.scalar(text(
        "SELECT to_regprocedure('accounting.valued_return_credit_lines(integer,integer)') IS NOT NULL"
    )):
        keys.update((await session.scalars(text("""
            SELECT line_id FROM accounting.valued_return_credit_lines(:org,NULL)
            WHERE line_id=ANY(CAST(:ids AS integer[]))
        """), {"org": org, "ids": credit_candidates})).all())
    if reversal_candidates and await session.scalar(text(
        "SELECT to_regclass('accounting.quantity_return_freight_reversal_evidence') IS NOT NULL"
    )):
        keys.update((await session.scalars(text("""
            SELECT reversal_line_id FROM accounting.quantity_return_freight_reversal_evidence
            WHERE organization_id=:org AND reversal_line_id=ANY(CAST(:ids AS integer[]))
        """), {"org": org, "ids": reversal_candidates})).all())
    return ([(entry, line) for entry, line in rows if line.id not in keys],
            [(entry, line) for entry, line in rows if line.id in keys])


def _identity(node):
    return node["kind"], node["id"], node["bucket"]


def _sale_shares(event, returned, cents, inventory_account, snapshot):
    allocations, _, cost = split_cost_basis(
        snapshot, inventory_account, event["dimensions"], quantity_only=not event.get("priced"),
    )
    quantities = [allocation.quantity for allocation in allocations]
    if Decimal(cost["issue_quantity"]) != Decimal(event["quantity"]):
        raise service.AccountingError("Количество в цепочке возвратов расходится с подтверждённой выдачей.")

    physical_rows = defaultdict(dict)
    booked = int(Decimal(cost["issue_cost_byn"]) * 100)
    carried = event.get("previous_freight", {})
    baseline = booked + sum(carried.values())
    for allocation, sealed, original, adjusted in zip(
        allocations, shipment_cost_shares(booked, quantities), shipment_cost_shares(baseline, quantities),
        shipment_cost_shares(baseline + cents, quantities), strict=True,
    ):
        key = allocation.expense_account, canonical(allocation.expense_dimensions)
        group = physical_rows[allocation.line_source].setdefault(key, {
            "account": allocation.expense_account, "dimensions": allocation.expense_dimensions,
            "quantity": Decimal(0), "sealed": 0, "booked": 0, "adjusted": 0,
        })
        group["quantity"] += allocation.quantity
        group["sealed"] += sealed
        group["booked"] += original
        group["adjusted"] += adjusted

    by_line = defaultdict(list)
    for item in returned:
        by_line[item["line_source"]].append(item)
    if by_line.keys() - physical_rows.keys():
        raise service.AccountingError("Подтверждённый возврат не совпадает со строкой выдачи.")

    transfers, destinations = {}, []
    for source, group in physical_rows.items():
        groups = list(group.values())
        quantity = sum(part["quantity"] for part in groups)
        booked_amounts = [part["booked"] for part in groups]
        adjusted_amounts = [part["adjusted"] for part in groups]
        if carried and (
            carried.get(source, 0) != sum(part["booked"] - part["sealed"] for part in groups)
            or sum(Decimal(item["quantity"]) for item in by_line[source]) != quantity
        ):
            raise service.AccountingError("Прошлые расходы по строке выдачи расходятся с накопленной стоимостью.")
        full_units = int(quantity * 1_000_000)
        previous_quantity = Decimal(0)
        previous_book = [0] * len(groups)
        previous_adjusted = [0] * len(groups)
        previous_transfer = 0
        for item in by_line[source]:
            previous_quantity += Decimal(item["quantity"])
            if previous_quantity > quantity:
                raise service.AccountingError("Возврат превышает количество точной строки выдачи.")
            returned_units = int(previous_quantity * 1_000_000)
            previous_book = _at_boundary(booked_amounts, returned_units, full_units)
            previous_adjusted = _at_boundary(adjusted_amounts, returned_units, full_units)
            total_transfer = sum(previous_adjusted) - sum(previous_book)
            if total_transfer < previous_transfer:
                raise service.AccountingError("Для уменьшения стоимости уже возвращённой доли нужна проверка сторно.")
            transfers[_identity(item)] = total_transfer - previous_transfer
            previous_transfer = total_transfer
        if previous_quantity < quantity:
            retained = [{"account": part["account"], "dimensions": part["dimensions"],
                         "cents": new - returned_new - old + returned_old}
                        for part, old, new, returned_old, returned_new in zip(
                            groups, booked_amounts, adjusted_amounts, previous_book, previous_adjusted, strict=True,
                        )]
            destinations.append({"kind": "sale", "id": event["id"], "line_source": source,
                "inventory_dimensions": event["dimensions"], "quantity": quantity - previous_quantity,
                "cents": sum(part["cents"] for part in retained), "allocations": retained})
    return transfers, destinations


def project_disposition(graph, sale_snapshots, cents):
    """Move the issue's allocated cents through its registered returns and sales."""
    if type(cents) is not int or not 0 <= cents < 10**20:
        raise service.AccountingError("Для позднего расхода нужна неотрицательная сумма в копейках.")

    history = graph["history"]
    root, *rest = history
    by_parent = defaultdict(list)
    for event in rest:
        by_parent[event["parent_kind"], event["parent_id"], event["parent_bucket"]].append(event)
    pending = {_identity(root): cents}
    result = []
    for event in history:
        identity = _identity(event)
        value = pending.pop(identity)
        children = by_parent[identity]
        if event["kind"] == "sale":
            transferred, sale = _sale_shares(event, children, value, graph["account"], sale_snapshots[event["id"]])
            pending.update(transferred)
            result.extend(sale)
            continue
        quantity = Decimal(event["quantity"])
        for child in children:
            taken = Decimal(child["quantity"])
            transfer = _proportion(value, int(taken * 1_000_000), int(quantity * 1_000_000))
            pending[_identity(child)] = transfer
            value -= transfer
            quantity -= taken
        if quantity:
            result.append({"kind": event["kind"], "id": event["id"], "account": graph["account"],
                "inventory_dimensions": event["dimensions"], "quantity": quantity, "cents": value})

    actual_quantities = {kind: sum(row["quantity"] for row in result if row["kind"] == kind)
                         for kind in ("sale", "stock", "return")}
    if pending or sum(row["cents"] for row in result) != cents or actual_quantities != {
        "sale": Decimal(str(graph["sold_quantity"])), "stock": Decimal(str(graph["stock_quantity"])),
        "return": Decimal(str(graph["pending_quantity"])),
    }:
        raise service.AccountingError("Распределение расхода не сохраняет количество и полную сумму партии.")
    return result


async def read_disposition(session, org, shipment_id, purchase_entry, purchase_line, through_date, before_token, cents):
    if type(cents) is not int or not 0 <= cents < 10**20:
        raise service.AccountingError("Для позднего расхода нужна неотрицательная сумма в копейках.")
    scope = {"org": org, "shipment": shipment_id, "entry": purchase_entry, "line": purchase_line,
             "date": through_date, "token": before_token}
    independent = await session.scalar(text("""
        SELECT to_regprocedure(
            'accounting.quantity_shipment_expense_distribution(integer,integer,integer,integer,date,integer,numeric)'
        ) IS NOT NULL
    """))
    cumulative = await session.scalar(text("""
        SELECT to_regprocedure('accounting.monetary_freight_sale_basis(integer,jsonb,jsonb,date,integer)') IS NOT NULL
    """))
    if cumulative:
        graph, verified, prior = (await session.execute(text("""
            WITH history AS MATERIALIZED (
                SELECT accounting.quantity_shipment_disposition(:org,:shipment,:entry,:line,:date,:token) AS graph
            )
            SELECT graph,
                   accounting.quantity_shipment_expense_distribution(:org,:shipment,:entry,:line,:date,:token,:cents),
                   (SELECT jsonb_agg(accounting.monetary_freight_sale_basis(:org,graph,node,:date,:token) ORDER BY n)
                    FROM jsonb_array_elements(graph->'history') WITH ORDINALITY AS events(node,n))
            FROM history
        """), {**scope, "cents": Decimal(cents)})).one()
        if graph:
            for node, previous in zip(graph["history"], prior, strict=True):
                node["previous_freight"] = {source: int(amount) for source, amount in previous.items()}
    elif independent:
        # Both calculations must see the same registrations at READ COMMITTED.
        graph, verified = (await session.execute(text("""
            SELECT accounting.quantity_shipment_disposition(:org,:shipment,:entry,:line,:date,:token),
                   accounting.quantity_shipment_expense_distribution(:org,:shipment,:entry,:line,:date,:token,:cents)
        """), {**scope, "cents": Decimal(cents)})).one()
    else:
        graph = await session.scalar(text("""
            SELECT accounting.quantity_shipment_disposition(:org,:shipment,:entry,:line,:date,:token)
        """), scope)
    if graph is None:
        raise service.AccountingError("Для расхода не подтверждена исходная строка закупки и отгрузки.")
    sales = {event["id"] for event in graph["history"] if event["kind"] == "sale"}
    rows = (await session.execute(select(ShipmentAccountingReceipt.id, ShipmentAccountingReceipt.snapshot).where(
        ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.id.in_(sales),
    ))).all()
    if {row.id for row in rows} != sales:
        raise service.AccountingError("Для расчёта расхода недоступна подтверждённая отгрузка.")
    projected = project_disposition(graph, {row.id: row.snapshot for row in rows}, cents)
    if independent and (verified is None or projected != [
        {**row, "quantity": Decimal(row["quantity"])} for row in verified
    ]):
        raise service.AccountingError("Доли позднего расхода не совпали с независимой сверкой PostgreSQL.")
    return projected
