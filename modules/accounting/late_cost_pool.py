"""Internal prospective valuation over caller-authenticated inventory history.

No posting authority: callers must load complete book history, authenticate source
receipts and resolve destination documents before using the monetary differences.
"""
from decimal import Decimal, localcontext
from fractions import Fraction

from modules.accounting.inventory_allocation_loader import AuthenticatedInventoryDisposition
from modules.accounting.inventory_cost import (
    ShipmentQuantityCredit,
    _chronological_events,
    _distribute_pool_value,
    _valuation_layers,
    load_shipment_quantity_credits,
    project_source_allocation,
)
from modules.accounting.service import (
    PAID_POOL_EXPENSE_REVERSAL_RULE,
    POOL_EXPENSE_REVERSAL,
    POOL_EXPENSE_REVERSAL_RULE,
    AccountingError,
)
from modules.accounting.zero_value_disposals import (
    AllocatedZeroValueDisposalCommand,
    AuthenticatedZeroValueDisposal,
    InventoryDispositionAllocation,
)


async def load_expense_pools(session, organization_id, expense_id, version, on, policy_id,
                             procurement, *, before_entry_id=None):
    """Internal complete history with primary-source and destination provenance.

    The result contains DB rows and authenticated replay objects, not a public
    payload. Acquisition ordinals are converted once to actual database Line IDs.
    A future receipt verifier may bind the original registration cutoff explicitly.
    """
    from sqlalchemy import select, text

    from modules.accounting import service
    from modules.accounting.closing_commands import actual_posting, checksum
    from modules.accounting.inventory_allocation_loader import (
        load_authenticated_inventory_dispositions,
    )
    from modules.accounting.late_cost_receipts import verified_value_lines
    from modules.accounting.late_cost_sources import expense_basis
    from modules.accounting.models import (
        Entry,
        InventoryIssueReceipt,
        InventorySaleReceipt,
        Line,
        Policy,
    )
    from modules.accounting.onec_inventory_scope import valuation_rows
    from modules.accounting.production_material_cost import verify_material_issue_receipt
    from modules.accounting.purchases import purchase_from_receipt_basis
    from modules.accounting.quantity_expense_disposition import separate_return_freight_lines
    from modules.accounting.shipment_cost_split import load_split_shipments
    from modules.accounting.zero_value_disposals import available_authenticated_zero_value_disposals

    source = await expense_basis(session, organization_id, expense_id, version, procurement)
    # The reviewed request names its policy. Selecting merely "latest" here
    # makes same-day policy revisions nondeterministic and can silently use a
    # policy that has no late-cost rule.
    policy = await session.get(Policy, policy_id)
    if (policy is None or policy.organization_id != organization_id
            or policy.effective_from > on):
        raise AccountingError("Late-cost pool requires the applicable reviewed policy")
    query = select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == organization_id,
        Line.account_code.in_({link["account"] for link in source["receipt_sources"]}))
    if before_entry_id is not None:
        anchor = await session.get(Entry, before_entry_id)
        if (anchor is None or anchor.organization_id != organization_id or anchor.posting_date != on
                or anchor.operation != "inventory_late_cost" or anchor.source_version != version
                or anchor.source != f"procurement:additional-expense:{expense_id}"):
            raise AccountingError("Late-cost cutoff must identify this exact expense posting")
        query = query.where(Entry.id < before_entry_id)
    rows = list((await session.execute(query.order_by(Entry.posting_date, Entry.id, Line.id))).all())
    rows, _ = await separate_return_freight_lines(session, organization_id, rows)
    evidence, entry_lines = {}, {}
    for entry, _ in rows:
        if entry.id in evidence:
            continue
        posting = await actual_posting(session, entry)
        if entry.operation == "inventory_purchase":
            prefix = "procurement:receipt:"
            if not entry.source.startswith(prefix) or not entry.source[len(prefix):].isdigit():
                raise AccountingError("Pool purchase needs its primary procurement receipt")
            basis = await procurement.posted_receipt_basis(
                session, organization_id, int(entry.source[len(prefix):]), entry.source_version)
            _, expected = purchase_from_receipt_basis(basis)
            if (basis["entry_id"] != entry.id or basis["actor"] != entry.actor or basis["digest"] != entry.digest
                    or service.digest(expected) != entry.digest or posting.model_dump() != expected.model_dump()):
                raise AccountingError("Pool purchase differs from its authenticated primary receipt")
        # Database numeric scale can differ from the original command's scale.
        # Compare purchases semantically above; fingerprint actual rows as well
        # as stored digests instead of rehashing normalized rows as a command.
        evidence[entry.id] = {"digest": entry.digest, "posting": posting.model_dump(mode="json")}
        entry_lines[entry.id] = list((await session.scalars(select(Line).where(
            Line.entry_id == entry.id).order_by(Line.id))).all())
    origins = {}
    for link in source["receipt_sources"]:
        lines = entry_lines.get(link["entry_id"], [])
        ordinal = link["acquisition_line"]
        if not 1 <= ordinal <= len(lines):
            raise AccountingError("Expense acquisition is missing from the complete history")
        line = lines[ordinal - 1]
        if line.side != "debit" or line.account_code != link["account"] or line.dimensions != link["inventory_dimensions"]:
            raise AccountingError("Expense acquisition ordinal differs from its actual inventory line")
        origins[(link["receipt_id"], link["version"], link["line_number"])] = (link["entry_id"], line.id)
    zeros = await available_authenticated_zero_value_disposals(session, organization_id,
        before_registration_token=before_entry_id, procurement=procurement)
    pools, shipment_quantity_history = [], []
    for account in sorted({link["account"] for link in source["receipt_sources"]}):
        scopes = {(link["warehouse"], link["item"]["sku"])
                  for link in source["receipt_sources"] if link["account"] == account}
        quantity_credits = tuple(credit for credit in await load_shipment_quantity_credits(session, organization_id, account)
            if (credit.layer.inventory_dimensions["warehouse"], credit.layer.inventory_dimensions["sku"]) in scopes
            and (before_entry_id is None or credit.anchor_entry_id < before_entry_id))
        shipment_quantity_history.extend(credit.evidence() for credit in quantity_credits)
        account_rows = [(entry, line) for entry, line in rows if line.account_code == account]
        values = await verified_value_lines(session, organization_id, account_rows, procurement)
        shipment_splits = await load_split_shipments(session, organization_id, account_rows,
                                                     entry_lines, values.split_credits, quantity_credits=quantity_credits)
        weighted_physical_expense_groups = {}
        if (policy.inventory_method == "weighted_average"
                and source["document"].get("expense_scope") == "itemized_inventory"
                and session.get_bind().dialect.name == "postgresql"
                and await session.scalar(text("""
                    SELECT to_regprocedure(
                        'accounting.weighted_physical_expense_groups(integer,text,text,text,date,integer)'
                    ) IS NOT NULL
                """))):
            for warehouse, sku in sorted(scopes):
                group_rows = (await session.execute(text("""
                    SELECT anchor_entry_id,posting_date,evidence
                    FROM accounting.weighted_physical_expense_groups(
                        :organization_id,:account,:warehouse,:sku,:cutoff,CAST(:before_entry AS integer))
                    ORDER BY anchor_entry_id
                """), {
                    "organization_id": organization_id, "account": account, "warehouse": warehouse,
                    "sku": sku, "cutoff": on, "before_entry": before_entry_id,
                })).mappings().all()
                if group_rows:
                    weighted_physical_expense_groups[warehouse, sku] = [
                        {"anchor_entry_id": row["anchor_entry_id"], "posting_date": row["posting_date"],
                         "evidence": row["evidence"]}
                        for row in group_rows
                    ]
        dispositions = await load_authenticated_inventory_dispositions(session, organization_id,
            before_entry_id=before_entry_id, procurement=procurement, inventory_account=account)
        destinations = {}
        # A shipment page can contain several cost accounts or analytical splits.
        # Its sealed posting places each cost debit immediately before its stock credit.
        shipment_entries = {key[0] for key in values.shipment_origins} if values.shipment_destinations_checked else ()
        for entry_id in shipment_entries:
            lines = entry_lines[entry_id]
            for debit, credit in zip(lines, lines[1:]):
                if (entry_id, credit.id) not in values.shipment_origins:
                    continue
                if (debit.side != "debit" or debit.category != "expense" or debit.quantity is not None
                        or debit.currency != "BYN" or debit.amount != credit.amount
                        or not (debit.account_code == "90.4" or debit.account_code.startswith("90.4."))):
                    raise AccountingError("Строка списания партии не связана с проведённой себестоимостью продажи.")
                posted = evidence[entry_id]["posting"]
                destinations[("shipment_credit", credit.id)] = {
                    "account": debit.account_code, "dimensions": debit.dimensions,
                    "source": posted["source"], "source_version": posted["source_version"]}
        for event in dispositions:
            if event.source.startswith("production:material:"):
                await verify_material_issue_receipt(session, organization_id, event.entry_id, procurement=procurement)
            receipt = await session.get(InventoryIssueReceipt, event.entry_id)
            if receipt is None:
                receipt = await session.get(InventorySaleReceipt, event.entry_id)
            destinations[("entry", event.entry_id)] = {
                "account": receipt.command["expense_account"], "dimensions": receipt.command["expense_dimensions"],
                "source": event.source, "source_version": event.source_version}
        for event in zeros:
            destinations[("zero_receipt", event.receipt_id)] = {
                "account": event.command.destination_account, "dimensions": event.command.destination_dimensions,
                "source": event.command.source, "source_version": event.command.source_version}
        for warehouse, sku in sorted(scopes):
            pool_rows = await valuation_rows(session, organization_id, sku, account_rows, before_entry_id=before_entry_id)
            pools.append({"account": account, "warehouse": warehouse, "sku": sku,
                "rows": pool_rows, "entry_lines": entry_lines, "dispositions": dispositions, "zeros": zeros,
                "verified_values": values, "destinations": destinations, "shipment_splits": shipment_splits,
                "shipment_quantity_credits": quantity_credits,
                "weighted_physical_expense_groups": weighted_physical_expense_groups.get((warehouse, sku), [])})
    fingerprint = {"source": source, "origins": [{"primary": key, "ledger": value} for key, value in sorted(origins.items())],
        "entries": sorted(evidence.items()), "zero_receipts": [{"id": row.receipt_id,
            "token": row.registration_token, "digest": row.digest} for row in zeros],
        # The authenticated rows identify the economic history. The replay
        # boundary is validated above, but None in a fresh preview becomes the
        # saved entry ID on readback and must not change its economic digest.
        "policy_id": policy_id, "on": on.isoformat()}
    if shipment_quantity_history:
        fingerprint["shipment_quantity_history"] = sorted(shipment_quantity_history,
            key=lambda credit: (credit["entry_id"], credit["source_entry_id"], credit["source_line_id"]))
    if weighted_group_history := [
        {"account": pool["account"], "warehouse": pool["warehouse"], "sku": pool["sku"],
         **group, "posting_date": group["posting_date"].isoformat()}
        for pool in pools for group in pool.get("weighted_physical_expense_groups", ())
    ]:
        fingerprint["weighted_physical_expense_groups"] = sorted(
            weighted_group_history,
            key=lambda group: (group["anchor_entry_id"], group["account"], group["warehouse"], group["sku"]),
        )
    return {"source": source, "origins": origins, "pools": pools, "method": policy.inventory_method,
            "policy_id": policy.id, "on": on.isoformat(), "rule": policy.late_cost_allocation,
            "normative_verified": policy.normative_verified,
            "basis_digest": checksum(fingerprint), "before_registration_token": before_entry_id}


async def preview_expense(session, organization_id, expense_id, data, procurement, *, before_entry_id=None):
    """Calculate a complete document from server-selected sources; never post it."""
    from modules.accounting.late_cost_preview import validate_currency
    from modules.accounting.quantity_expense_disposition import (
        RETURN_FREIGHT_HOLD,
        route_return_freight,
    )
    from modules.accounting.shipment_cost_split import verify_split_preview

    loaded = await load_expense_pools(session, organization_id, expense_id, data.expected_version,
        data.posting_date, data.policy_id, procurement, before_entry_id=before_entry_id)
    await validate_currency(session, loaded["source"]["document"]["currency"], data)
    return_conflict = False
    if loaded["source"]["document"].get("expense_scope") == "itemized_inventory":
        import json

        from sqlalchemy import text

        if session.get_bind().dialect.name != "postgresql" or not await session.scalar(text("""
            SELECT to_regprocedure('accounting.itemized_inventory_plan(integer,integer,integer)') IS NOT NULL
        """)):
            raise AccountingError("Itemized inventory expenses require the verified pool schema")
        plan = await session.scalar(text("SELECT accounting.itemized_inventory_plan(:org,:expense,:version)"),
                                    {"org": organization_id, "expense": expense_id, "version": data.expected_version})
        if "error" in plan:
            raise AccountingError(plan["error"])
        return_scope = {"org": organization_id, "before_entry": before_entry_id,
                        "shares": json.dumps(plan["source_apportionment"])}
        if await session.scalar(text("""
            SELECT to_regprocedure('accounting.rounded_purchase_return_expense_conflict(integer,integer,jsonb)') IS NOT NULL
        """)) and await session.scalar(text("""
            SELECT accounting.rounded_purchase_return_expense_conflict(:org,:before_entry,CAST(:shares AS jsonb))
        """), return_scope):
            raise AccountingError(RETURN_FREIGHT_HOLD)
        return_conflict = await session.scalar(text("""
            SELECT to_regprocedure('accounting.quantity_return_expense_conflict(integer,integer,jsonb)') IS NOT NULL
        """)) and await session.scalar(text("""
            SELECT accounting.quantity_return_expense_conflict(:org,:before_entry,CAST(:shares AS jsonb))
        """), return_scope)
        if return_conflict:
            if not await session.scalar(text("""
                SELECT to_regclass('accounting.return_freight_value_link') IS NOT NULL
            """)) or await session.scalar(text("""
                SELECT accounting.return_freight_after_cutoff(:org,:before_entry,:day,CAST(:shares AS jsonb))
            """), {**return_scope, "day": data.posting_date}):
                raise AccountingError(RETURN_FREIGHT_HOLD)
        loaded["itemized_plan"] = plan
    calculated = calculate_expense(loaded, data)
    await verify_split_preview(session, calculated, data.posting_date, before_entry_id)
    if return_conflict:
        calculated = await route_return_freight(session, calculated, data.posting_date, before_entry_id)
    return calculated


def calculate_expense(loaded, data):
    """Internal calculation after load_expense_pools and currency validation."""
    from modules.accounting.closing_commands import checksum
    from modules.accounting.late_cost_allocation import AllocationInput, preview_allocation
    from modules.accounting.late_cost_preview import source_conversion
    from modules.accounting.schemas import LateCostPolicyInput

    source = loaded["source"]
    if (loaded["policy_id"] != data.policy_id or loaded["on"] != data.posting_date.isoformat()
            or source["version"] != data.expected_version):
        raise AccountingError("Expense pool request differs from its authenticated history")
    if loaded["method"] not in {"fifo", "weighted_average"} or loaded["rule"] is None:
        raise AccountingError("Expense pool needs an explicit supported valuation and allocation policy")
    rule = LateCostPolicyInput.model_validate(loaded["rule"])
    source_amount, conversion = source_conversion(source["document"], data)
    rows = {(entry.id, line.id): line for pool in loaded["pools"] for entry, line in pool["rows"]}
    itemized = loaded.get("itemized_plan")
    if source["document"].get("expense_scope") == "itemized_inventory":
        if (itemized is None or Decimal(itemized["capitalizable_byn"]) != data.capitalizable_amount_byn
                or Decimal(itemized["excluded_byn"]) != data.excluded_amount_byn):
            raise AccountingError("Pool amounts must match the inventory, period and VAT totals of the primary rows")
        origins = itemized["source_apportionment"]
    else:
        lots = []
        for primary, origin in sorted(loaded["origins"].items()):
            line = rows[origin]
            lots.append({"receipt_id": primary[0], "version": primary[1], "line_number": primary[2],
                "received_quantity": line.quantity, "received_value_byn": line.amount,
                "remaining_quantity": line.quantity, "disposed_quantity": "0", "production_quantity": "0"})
        # Apportion before replaying physical dispositions for weighted-average money.
        apportioned = preview_allocation(AllocationInput(**rule.model_dump(),
            amount_byn=data.capitalizable_amount_byn, lots=lots))
        origins = []
        for share in apportioned["shares"]:
            if share["destination"] == "remaining":
                primary = (share["receipt_id"], share["version"], share["line_number"])
                origin = loaded["origins"][primary]
                origins.append({"receipt_id": primary[0], "version": primary[1], "line_number": primary[2],
                    "source_entry_id": origin[0], "source_line_id": origin[1], "amount_byn": share["amount_byn"]})
    additions = {}
    for share in origins:
        primary = (share["receipt_id"], share["version"], share["line_number"])
        origin = (share["source_entry_id"], share["source_line_id"])
        if loaded["origins"].get(primary) != origin:
            raise AccountingError("Expense allocation differs from the authenticated receipt line")
        if amount := Decimal(share["amount_byn"]):
            additions[origin] = amount
    pools, destinations, used = [], [], set()
    for pool in loaded["pools"]:
        selected = {origin: amount for origin, amount in additions.items()
            if rows[origin].account_code == pool["account"]
            and rows[origin].dimensions["warehouse"] == pool["warehouse"]
            and rows[origin].dimensions["sku"] == pool["sku"]}
        if not selected:
            continue
        if used & selected.keys():
            raise AccountingError("Expense source was assigned to more than one inventory pool")
        used.update(selected)
        projected = project_pool(pool["rows"], organization_id=source["organization_id"],
            account=pool["account"], warehouse=pool["warehouse"], sku=pool["sku"], method=loaded["method"],
            on=data.posting_date, additions=selected, dispositions=pool["dispositions"], zeros=pool["zeros"],
            verified_values=pool["verified_values"], before_token=loaded["before_registration_token"],
            shipment_splits=pool.get("shipment_splits"),
            shipment_quantity_credits=pool.get("shipment_quantity_credits", ()),
            weighted_physical_expense_groups=pool.get("weighted_physical_expense_groups", ()),
            entry_lines=pool.get("entry_lines", {}))
        for movement in projected["movements"]:
            if movement["kind"] == "weighted_shipment":
                destinations.extend({"kind": "weighted_shipment", "identity": movement["receipt_id"], **row}
                                    for row in movement["destinations"])
                continue
            if movement["kind"] == "shipment_split":
                destinations.extend({"kind": "shipment_split", "identity": movement["receipt_id"], **row}
                                    for row in movement["destinations"])
                continue
            identity = (movement["kind"], movement.get("entry_id", movement.get("receipt_id")))
            destination_key = (("shipment_credit", movement["shipment_credit_line_id"])
                               if "shipment_credit_line_id" in movement else identity)
            destination = pool["destinations"].get(destination_key)
            if destination is None:
                raise AccountingError("Expense disposition lacks an authenticated destination")
            movement["destination"] = destination
            destinations.append({"kind": movement["kind"], "identity": identity[1],
                "account": destination["account"], "dimensions": destination["dimensions"],
                "delta_byn": movement["delta_byn"]})
        for remaining in projected["remaining"]:
            destinations.append({"kind": "inventory", "source_entry_id": remaining["source_entry_id"],
                "source_line_id": remaining["source_line_id"], "account": pool["account"],
                "dimensions": remaining["dimensions"], "delta_byn": remaining["delta_byn"]})
        pools.append({"account": pool["account"], "warehouse": pool["warehouse"], "sku": pool["sku"],
            **{key: value for key, value in projected.items() if key != "before_registration_token"}})
    if used != set(additions) or sum(Fraction(row["delta_byn"]) for row in destinations) != Fraction(data.capitalizable_amount_byn):
        raise AccountingError("Expense destinations must cover the complete capitalizable amount")
    result = {"calculation_version": 3, "organization_id": source["organization_id"],
        "expense_id": source["expense_id"], "source_version": source["version"],
        "document": source["document"], "request": data.model_dump(mode="json"),
        "inventory_method": loaded["method"], "rule": rule.model_dump(),
        "normative_verified": loaded["normative_verified"], "history_digest": loaded["basis_digest"],
        "source_amount_byn": format(source_amount, ".2f"),
        "conversion": conversion.model_dump(mode="json") if conversion else None,
        "source_apportionment": origins, "pools": pools, "destinations": destinations,
        **({"row_apportionment": itemized["row_apportionment"]} if itemized is not None else {}),
        "posted": False, "confirmation_available": False}
    return {**result, "basis_digest": checksum(result)}


def project_pool(rows, *, organization_id, account, warehouse, sku, method, on,
                 additions, dispositions=(), zeros=(), verified_values=frozenset(), before_token=None,
                 shipment_splits=None, shipment_quantity_credits=(), weighted_physical_expense_groups=(),
                 entry_lines=None):
    """Replay one complete pool twice; additions identify real acquisition lines.

    Monetary and entryless dispositions retain distinct identities. Legacy
    unallocated credits are rejected rather than guessing their source selection.
    Saved receipt amounts are checked against baseline, never against the overlay.
    """
    return _compare_pool(rows, organization_id=organization_id, account=account, warehouse=warehouse,
        sku=sku, method=method, on=on, additions=additions, omitted={}, dispositions=dispositions,
        zeros=zeros, verified_values=verified_values, before_token=before_token, shipment_splits=shipment_splits,
        shipment_quantity_credits=shipment_quantity_credits,
        weighted_physical_expense_groups=weighted_physical_expense_groups, entry_lines=entry_lines)


def _compare_pool(rows, *, organization_id, account, warehouse, sku, method, on, additions, omitted,
                  dispositions, zeros, verified_values, before_token, return_origins=frozenset(),
                  shipment_splits=None, returned_expense=None, shipment_quantity_credits=(),
                  weighted_physical_expense_groups=(), entry_lines=None):
    if method not in {"fifo", "weighted_average"} or account.split(".")[0] not in {"10", "41"}:
        raise AccountingError("Late-cost pool requires FIFO or weighted owned inventory")
    returned_expense = returned_expense or {}
    exclude_expense = bool(omitted or returned_expense)
    if not warehouse or not sku or bool(additions) == exclude_expense:
        raise AccountingError("Late-cost pool and source additions must be explicit")
    if any(line.account_code != account for _, line in rows):
        raise AccountingError("Late-cost history must contain exactly the selected book account")
    for identity, value in (additions or omitted).items():
        if (not isinstance(identity, tuple) or len(identity) != 2
                or any(type(part) is not int or part <= 0 for part in identity)
                or not isinstance(value, Decimal) or not value.is_finite() or value <= 0
                or (Fraction(value) * 100).denominator != 1):
            raise AccountingError("Late-cost additions require exact origins and positive whole cents")
    if returned_expense and (method != "fifo" or not returned_expense.keys() <= return_origins or any(
        not isinstance(value, Decimal) or not value.is_finite() or not value or (Fraction(value) * 100).denominator != 1
        for value in returned_expense.values()
    )):
        raise AccountingError("Доли расхода требуют подтверждённых возвратов FIFO и точных копеек.")
    target = {"warehouse": warehouse, "sku": sku, "lot": ""}
    pool_value_origins = getattr(verified_values, "pool_origins", {})
    shipment_origins = getattr(verified_values, "shipment_origins", {})
    with localcontext() as context:
        context.prec = 64
        expected, _ = _valuation_layers(rows, target, on, method=method,
            verified_value_lines=verified_values, zero_value_disposals=zeros,
            authenticated_dispositions=dispositions, organization_id=organization_id,
            inventory_account=account, before_registration_token=before_token,
            shipment_quantity_credits=shipment_quantity_credits)
        baseline, prospective, movements, applied = [], [], [], set()
        applied_returns = set()
        events = _chronological_events(rows, organization_id, on, zeros, before_token, dispositions, account,
                                      shipment_quantity_credits)
        split_events = {(entry.id, line.id) for _, _, _, entry, line, event in events
                        if event is None and (entry.id, line.id) in (shipment_splits or {})}
        event_positions = {
            (entry.id, line.id): index
            for index, (_, _, _, entry, line, event) in enumerate(events)
            if event is None and entry is not None and line is not None
        } if weighted_physical_expense_groups else {}
        weighted_groups_by_credit = {}
        if weighted_physical_expense_groups and method != "weighted_average":
            raise AccountingError("Weighted physical shipment evidence differs from the selected inventory method")
        rows_by_key = {(entry.id, line.id): (entry, line) for entry, line in rows} if weighted_physical_expense_groups else {}
        for raw_group in weighted_physical_expense_groups:
            group = _validate_weighted_expense_group(raw_group, rows_by_key, entry_lines or {},
                account=account, warehouse=warehouse, sku=sku, on=on)
            if any(key not in event_positions for key in group["credit_keys"]):
                raise AccountingError("Weighted shipment evidence has a credit outside the replay cutoff")
            ordered_credits = tuple(sorted(group["credit_keys"], key=event_positions.__getitem__))
            if ordered_credits != group["credit_keys"]:
                raise AccountingError("Weighted shipment credits are not in chronological ledger order")
            for key in group["credit_keys"]:
                if key in weighted_groups_by_credit:
                    raise AccountingError("A weighted inventory credit belongs to more than one physical issue")
                weighted_groups_by_credit[key] = group
        weighted_receipts_seen = set()
        combined_credits = set()
        for _, _, _, entry, line, event in events:
            if isinstance(event, AuthenticatedInventoryDisposition):
                allocation, scope = event.allocation, event.selection_lot
                identity = {"kind": "entry", "entry_id": event.entry_id,
                            "registration_token": event.registration_token}
            elif isinstance(event, AuthenticatedZeroValueDisposal):
                if not isinstance(event.command, AllocatedZeroValueDisposalCommand):
                    raise AccountingError("Late-cost replay requires explicit zero source allocation")
                allocation, scope = event.command.allocation, event.command.document["lot"]
                identity = {"kind": "zero_receipt", "receipt_id": event.receipt_id,
                            "registration_token": event.registration_token}
            elif event is None and (entry.id, line.id) in weighted_groups_by_credit:
                group = weighted_groups_by_credit[entry.id, line.id]
                if group["receipt_id"] not in weighted_receipts_seen:
                    if event_positions[entry.id, line.id] != min(
                        event_positions[key] for key in group["credit_keys"]
                    ):
                        raise AccountingError("Weighted shipment replay did not begin at its first posted credit")
                    movements.append(_apply_weighted_physical_expense_group(group, baseline, prospective))
                    weighted_receipts_seen.add(group["receipt_id"])
                    combined_credits.update(group["credit_keys"])
                continue
            elif event is None and (entry.id, line.id) in shipment_origins:
                if (entry.id, line.id) in combined_credits:
                    continue
                origin_entry, origin_line = shipment_origins[(entry.id, line.id)]
                scope = line.dimensions["lot"]
                allocation = InventoryDispositionAllocation.model_validate({
                    "allocation_version": 1, "valuation_method": "fifo", "quantity": line.quantity,
                    "amount_byn": line.amount, "layers": [{"source_entry_id": origin_entry,
                        "source_line_id": origin_line, "inventory_account": account, "inventory_dimensions": line.dimensions,
                        "quantity": line.quantity, "amount_byn": line.amount}],
                })
                identity = {"kind": "entry", "entry_id": entry.id, "registration_token": entry.id,
                            "shipment_credit_line_id": line.id}
            elif isinstance(event, ShipmentQuantityCredit):
                from modules.accounting.shipment_cost_split import project_shipment_split

                layer = event.layer
                dimensions = layer.inventory_dimensions
                if dimensions["warehouse"] != warehouse or dimensions["sku"] != sku:
                    continue
                origin = layer.source_entry_id, layer.source_line_id
                pair = [next((item for item in book if (item["entry_id"], item["line_id"]) == origin), None)
                        for book in (baseline, prospective)]
                split = (shipment_splits or {}).get((event.anchor_entry_id, layer.source_line_id))
                if split is None or any(item is None for item in pair):
                    raise AccountingError("Для распределения нужна подтверждённая выдача с нулевой стоимостью.")
                movement = project_shipment_split(split, origin, *pair, account)
                movements.append({**movement, "quantity_only": True})
                continue
            elif event is not None:
                receipt, layer = event
                if (layer.inventory_account == account and layer.inventory_dimensions["warehouse"] == warehouse
                        and layer.inventory_dimensions["sku"] == sku):
                    raise AccountingError("Late-cost replay requires explicit zero source allocation")
                continue
            else:
                dimensions = line.dimensions
                if dimensions["warehouse"] != warehouse or dimensions["sku"] != sku:
                    continue
                source = (entry.id, line.id)
                if source in verified_values:
                    origin = pool_value_origins.get(source)
                    if origin is not None:
                        supported = (entry.operation, entry.rule_version) in {
                            ("inventory_late_cost", "late-cost-pool-v3"),
                            (POOL_EXPENSE_REVERSAL, POOL_EXPENSE_REVERSAL_RULE),
                            (POOL_EXPENSE_REVERSAL, PAID_POOL_EXPENSE_REVERSAL_RULE),
                        }
                        if (not supported
                                or line.quantity is not None or line.amount <= 0
                                or not isinstance(origin, tuple) or len(origin) != 2
                                or any(type(item) is not int or item <= 0 for item in origin)):
                            raise AccountingError("Historical V3 late cost has an invalid immutable origin")
                        if source in omitted:
                            if line.side != "debit" or omitted[source] != line.amount:
                                raise AccountingError("Стоимость по строке расхода отличается от сохранённой проводки.")
                            applied.add(source)
                        for pool in ((baseline,) if source in omitted else (baseline, prospective)):
                            matches = [layer for layer in pool
                                       if (layer["entry_id"], layer["line_id"]) == origin and layer["quantity"] > 0]
                            if len(matches) != 1 or matches[0]["dimensions"] != dimensions:
                                raise AccountingError("Historical V3 late cost misses its surviving acquisition layer")
                            signed_amount = line.amount if line.side == "debit" else -line.amount
                            if matches[0]["amount"] + signed_amount < 0:
                                raise AccountingError("Historical V3 late cost exhausts prospective cost")
                            matches[0]["amount"] += signed_amount
                        continue
                    for pool in (baseline, prospective):
                        matches = [layer for layer in pool if layer["dimensions"] == dimensions and layer["quantity"] > 0]
                        if len(matches) != 1:
                            raise AccountingError("Historical late cost requires an unambiguous surviving layer")
                        matches[0]["amount"] += line.amount if line.side == "debit" else -line.amount
                        if matches[0]["amount"] < 0:
                            raise AccountingError("Historical value correction exhausts prospective cost")
                        if method == "weighted_average":
                            _distribute_pool_value(pool, sum(layer["amount"] for layer in pool))
                    continue
                if line.side != "debit":
                    raise AccountingError("Late-cost pool contains a disposition without authenticated source allocation")
                if exclude_expense and entry.operation != "inventory_purchase" and (
                        entry.operation != "customer_return" or source not in return_origins):
                    raise AccountingError("Для поступившей партии нужно подтвердить источник её стоимости.")
                layer = {"entry_id": entry.id, "line_id": line.id, "lot": dimensions["lot"],
                         "dimensions": dict(dimensions), "quantity": line.quantity, "amount": line.amount,
                         "posting_date": entry.posting_date.isoformat()}
                baseline.append(layer)
                extra = additions.get(source, Decimal(0))
                if extra:
                    if entry.operation != "inventory_purchase":
                        raise AccountingError("Late-cost addition must identify an inventory purchase")
                    applied.add(source)
                if source in returned_expense:
                    extra = -returned_expense[source]
                    if (entry.operation != "customer_return" or line.quantity is None or line.quantity <= 0
                            or line.amount + extra < 0 or source in applied_returns):
                        raise AccountingError("Возвращённая доля расхода не совпадает со складской проводкой.")
                    applied_returns.add(source)
                prospective.append({**layer, "dimensions": dict(dimensions), "amount": line.amount + extra})
                continue
            first = allocation.layers[0]
            if (first.inventory_account != account or first.inventory_dimensions["warehouse"] != warehouse
                    or first.inventory_dimensions["sku"] != sku):
                continue
            if exclude_expense and allocation.valuation_method != method:
                raise AccountingError("За период изменился метод оценки. Требуется сверка стоимости движения.")
            if (event is None and (entry.id, line.id) in getattr(verified_values, "split_credits", ())):
                # Each analytical credit is a share of one rounded shipment cost.
                # Reuse its booked cents for unrelated lots. Repricing a share
                # in isolation can move one cent to the wrong expense account.
                origin = (first.source_entry_id, first.source_line_id)
                pair = [next((row for row in book if (row["entry_id"], row["line_id"]) == origin), None)
                        for book in (baseline, prospective)]
                if method != "fifo" or any(row is None for row in pair):
                    raise AccountingError("Требуется расчёт по всем строкам себестоимости одной выдачи партии.")
                if pair[0]["amount"] != pair[1]["amount"]:
                    from modules.accounting.shipment_cost_split import project_shipment_split

                    split = (shipment_splits or {}).get((entry.id, line.id))
                    if split is None:
                        raise AccountingError("Требуется расчёт по всем строкам себестоимости одной выдачи партии.")
                    booked = [group["booked"] for group in split["destinations"].values() if group["booked"] is not None]
                    credits = {(entry_id, credit_id) for entry_id, _, credit_id in booked}
                    if not credits <= split_events or credits & combined_credits:
                        raise AccountingError("Для расчёта нужны все страницы проводки по партии выдачи.")
                    movements.append(project_shipment_split(split, origin, *pair, account))
                    combined_credits.update(credits)
                    continue
                for row in pair:
                    if (row["dimensions"] != line.dimensions or line.quantity > row["quantity"]
                            or line.amount > row["amount"]
                            or (line.quantity == row["quantity"] and line.amount != row["amount"])):
                        raise AccountingError("Строка себестоимости превышает остаток своей партии.")
                    row["quantity"] -= line.quantity
                    row["amount"] -= line.amount
                recorded = allocation.model_dump(mode="json")
                movements.append({**identity, "baseline": recorded, "prospective": recorded, "delta_byn": "0.00"})
                continue
            scope = scope if method == "fifo" else ""
            projected = project_source_allocation(
                [layer for layer in baseline if not scope or layer["lot"] == scope],
                [layer for layer in prospective if not scope or layer["lot"] == scope], allocation)
            for pool, key in ((baseline, "baseline_layers"), (prospective, "prospective_layers")):
                updated = {(layer["entry_id"], layer["line_id"]): layer for layer in projected[key]}
                pool[:] = [updated.get((layer["entry_id"], layer["line_id"]), layer) for layer in pool]
            movements.append({**identity, "baseline": allocation.model_dump(mode="json"),
                "prospective": projected["allocation"].model_dump(mode="json"),
                "delta_byn": format(projected["delta_byn"], ".2f")})
        if not weighted_groups_by_credit.keys() <= combined_credits:
            raise AccountingError("A weighted physical shipment was not consumed as one complete issue")
        if applied != set(additions or omitted) or applied_returns != returned_expense.keys():
            raise AccountingError("Late-cost acquisition sources are missing from the selected history")
        if method == "weighted_average":
            for pool in (baseline, prospective):
                _distribute_pool_value(pool, sum(layer["amount"] for layer in pool))
        if [layer for layer in baseline if layer["quantity"] > 0] != expected:
            raise AccountingError("Late-cost baseline differs from the existing inventory valuation engine")
        remaining = [{"source_entry_id": old["entry_id"], "source_line_id": old["line_id"],
            "inventory_account": account, "dimensions": old["dimensions"], "quantity": format(old["quantity"], ".6f"),
            "baseline_byn": format(old["amount"], ".2f"), "prospective_byn": format(new["amount"], ".2f"),
            "delta_byn": format(new["amount"] - old["amount"], ".2f")}
            for old, new in zip(baseline, prospective, strict=True) if old["quantity"] > 0]
        if (sum(map(Fraction, additions.values())) - sum(map(Fraction, omitted.values()))
                - sum(map(Fraction, returned_expense.values()))
                != sum(Fraction(row["delta_byn"]) for row in movements + remaining)):
            raise AccountingError("Late-cost pool does not conserve the complete additional value")
        return {"movements": movements, "remaining": remaining, "posted": False,
                "before_registration_token": before_token}



def _weighted_group_integer(value, *, minimum=0):
    if type(value) is not int or value < minimum:
        raise AccountingError("Weighted shipment evidence contains an invalid whole-unit value")
    return value


def _weighted_group_booked_cents(value):
    if not isinstance(value, str):
        raise AccountingError("Weighted shipment cent evidence must preserve its exact JSON text")
    try:
        cents = Decimal(value)
    except Exception as error:
        raise AccountingError("Weighted shipment cent evidence is invalid") from error
    if not cents.is_finite() or cents < 0 or cents != cents.to_integral_value():
        raise AccountingError("Weighted shipment cent evidence must be a nonnegative integer")
    return int(cents)


def _weighted_group_money_cents(value):
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise AccountingError("Weighted shipment pool contains an invalid monetary balance")
    cents = Fraction(value) * 100
    if cents.denominator != 1:
        raise AccountingError("Weighted shipment pool contains fractional cents")
    return cents.numerator


def _weighted_issue_cents(pool_value, issue_quantity, pool_quantity):
    if (not pool_value.is_finite() or pool_value < 0 or not issue_quantity.is_finite()
            or not pool_quantity.is_finite() or issue_quantity <= 0 or pool_quantity <= 0
            or issue_quantity > pool_quantity):
        raise AccountingError("Weighted shipment physical quantity exceeds its available pool")
    pool_cents = Fraction(pool_value) * 100
    if pool_cents.denominator != 1:
        raise AccountingError("Weighted shipment book value has fractional cents")
    exact = pool_cents * Fraction(issue_quantity) / Fraction(pool_quantity)
    floor = exact.numerator // exact.denominator
    remainder = exact.numerator % exact.denominator
    return floor + int(remainder * 2 >= exact.denominator)


def _validate_weighted_expense_group(group, rows_by_key, entry_lines, *, account, warehouse, sku, on):
    import json

    from modules.accounting.shipment_preview import shipment_cost_shares

    evidence = group.get("evidence")
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except (TypeError, ValueError) as error:
            raise AccountingError("Weighted shipment evidence is not valid JSON") from error
    if not isinstance(evidence, dict):
        raise AccountingError("Weighted shipment evidence is incomplete")
    receipt_id = _weighted_group_integer(evidence.get("receipt_id"), minimum=1)
    anchor_entry_id = _weighted_group_integer(group.get("anchor_entry_id"), minimum=1)
    posting_date = group.get("posting_date")
    if posting_date is None or posting_date > on:
        raise AccountingError("Weighted shipment evidence is outside the reviewed cost date")
    credit_values = evidence.get("credits")
    origin_values = evidence.get("origins")
    if not isinstance(credit_values, list) or not credit_values or not isinstance(origin_values, list) or not origin_values:
        raise AccountingError("Weighted shipment evidence must cover its complete physical issue")
    event_credits = []
    credit_totals_by_dimensions = {}
    actual_destinations = {}
    root_source = None
    page_entries = {}
    for value in credit_values:
        if not isinstance(value, dict):
            raise AccountingError("Weighted shipment credit evidence is malformed")
        key = (_weighted_group_integer(value.get("entry_id"), minimum=1),
               _weighted_group_integer(value.get("line_id"), minimum=1))
        if key in event_credits or key not in rows_by_key:
            raise AccountingError("Weighted shipment credits are missing or repeated in the inventory ledger")
        entry, credit = rows_by_key[key]
        if (entry.operation != "inventory_sale" or entry.posting_date != posting_date or credit.side != "credit"
                or credit.category != "asset" or credit.cash or credit.currency != "BYN"
                or credit.account_code != account or credit.quantity is None or credit.quantity <= 0
                or credit.amount <= 0 or credit.dimensions.get("warehouse") != warehouse
                or credit.dimensions.get("sku") != sku):
            raise AccountingError("Weighted shipment credit differs from its posted inventory ledger line")
        if root_source is None:
            root_source = entry.source.split(":part:", 1)[0]
            if not root_source.startswith(f"wms:physical-shipment:{entry.organization_id}:"):
                raise AccountingError("Weighted shipment credit is not bound to a physical warehouse act")
        if entry.source != root_source and not entry.source.startswith(root_source + ":part:"):
            raise AccountingError("Weighted shipment pages do not belong to one physical act")
        if key[0] in page_entries and page_entries[key[0]] != entry.source:
            raise AccountingError("Weighted shipment entry has an inconsistent source identity")
        page_entries[key[0]] = entry.source
        lines = entry_lines.get(entry.id, ())
        position = next((index for index, row in enumerate(lines) if row.id == credit.id), None)
        if position is None or position == 0:
            raise AccountingError("Weighted shipment credit has no adjacent booked expense line")
        debit = lines[position - 1]
        if (debit.side != "debit" or debit.category != "expense" or debit.quantity is not None
                or debit.currency != "BYN" or debit.cash or debit.amount != credit.amount
                or not (debit.account_code == "90.4" or debit.account_code.startswith("90.4."))):
            raise AccountingError("Weighted shipment credit does not match its adjacent cost debit")
        amount_cents = _weighted_group_money_cents(credit.amount)
        dimensions_key = tuple(sorted(credit.dimensions.items()))
        qty, cents = credit_totals_by_dimensions.get(dimensions_key, (Decimal(0), 0))
        credit_totals_by_dimensions[dimensions_key] = qty + credit.quantity, cents + amount_cents
        destination_key = debit.account_code, tuple(sorted(debit.dimensions.items()))
        actual_destinations[destination_key] = actual_destinations.get(destination_key, 0) + amount_cents
        event_credits.append(key)
    if min(entry_id for entry_id, _ in event_credits) < anchor_entry_id:
        raise AccountingError("Weighted shipment page precedes its immutable anchor")
    physical_candidates = {
        (entry.id, line.id)
        for entry, line in rows_by_key.values()
        if entry.operation == "inventory_sale"
        and (entry.source == root_source or entry.source.startswith(root_source + ":part:"))
        and line.side == "credit" and line.category == "asset" and not line.cash and line.currency == "BYN"
        and line.account_code == account and line.quantity is not None and line.quantity > 0
        and line.dimensions.get("warehouse") == warehouse and line.dimensions.get("sku") == sku
    }
    if physical_candidates != set(event_credits):
        raise AccountingError("Weighted shipment does not cover every posted credit in its inventory pool")

    origins = []
    origin_totals_by_dimensions = {}
    expected_destinations = {}
    origin_keys = set()
    for value in origin_values:
        if not isinstance(value, dict) or not isinstance(value.get("dimensions"), dict):
            raise AccountingError("Weighted shipment origin evidence is malformed")
        key = (_weighted_group_integer(value.get("entry"), minimum=1),
               _weighted_group_integer(value.get("line"), minimum=1))
        if key in origin_keys or key not in rows_by_key:
            raise AccountingError("Weighted shipment origins are missing or repeated in the purchase ledger")
        origin_keys.add(key)
        entry, line = rows_by_key[key]
        dimensions = dict(value["dimensions"])
        quantity = Decimal(str(value.get("qty", "0")))
        booked_cents = _weighted_group_booked_cents(value.get("booked"))
        if (entry.operation != "inventory_purchase" or line.side != "debit" or line.category != "asset"
                or line.cash or line.currency != "BYN" or line.account_code != account
                or line.quantity is None or quantity <= 0 or quantity > line.quantity
                or line.dimensions != dimensions or dimensions.get("warehouse") != warehouse
                or dimensions.get("sku") != sku):
            raise AccountingError("Weighted shipment origin differs from its authenticated purchase layer")
        mappings = value.get("mappings")
        if not isinstance(mappings, list) or not mappings:
            raise AccountingError("Weighted shipment origin has no analytical cost mapping")
        normalized_mappings = []
        mapping_quantities, mapping_baseline_cents = [], []
        for mapping in mappings:
            if not isinstance(mapping, dict) or not isinstance(mapping.get("dimensions"), dict):
                raise AccountingError("Weighted shipment analytical cost mapping is malformed")
            mapping_quantity = Decimal(str(mapping.get("qty", "0")))
            mapping_cents = _weighted_group_booked_cents(mapping.get("booked"))
            destination_account = mapping.get("account")
            destination_dimensions = dict(mapping["dimensions"])
            if (not isinstance(destination_account, str)
                    or not (destination_account == "90.4" or destination_account.startswith("90.4."))
                    or mapping_quantity <= 0 or any(not isinstance(key, str) or not isinstance(item, str)
                                                    for key, item in destination_dimensions.items())):
                raise AccountingError("Weighted shipment analytical mapping has invalid cost dimensions")
            normalized_mappings.append({"qty": mapping_quantity, "booked": mapping_cents,
                "account": destination_account, "dimensions": destination_dimensions})
            mapping_quantities.append(mapping_quantity)
            mapping_baseline_cents.append(mapping_cents)
            destination_key = destination_account, tuple(sorted(destination_dimensions.items()))
            expected_destinations[destination_key] = expected_destinations.get(destination_key, 0) + mapping_cents
        if sum(mapping_quantities, Decimal(0)) != quantity or sum(mapping_baseline_cents) != booked_cents:
            raise AccountingError("Weighted shipment analytical mapping does not conserve its origin")
        if shipment_cost_shares(booked_cents, mapping_quantities) != mapping_baseline_cents:
            raise AccountingError("Weighted shipment mapping does not preserve its canonical booked-cent order")
        dimensions_key = tuple(sorted(dimensions.items()))
        origin_qty, origin_cents = origin_totals_by_dimensions.get(dimensions_key, (Decimal(0), 0))
        origin_totals_by_dimensions[dimensions_key] = origin_qty + quantity, origin_cents + booked_cents
        origins.append({"entry_id": entry.id, "line_id": line.id, "dimensions": dimensions,
                        "quantity": quantity, "booked_cents": booked_cents, "mappings": normalized_mappings,
                        "posting_date": entry.posting_date})
    ordered_origins = sorted(origins, key=lambda origin: (origin["posting_date"], origin["entry_id"], origin["line_id"]))
    if origins != ordered_origins:
        raise AccountingError("Weighted shipment origins are not in their chronological acquisition order")
    if origin_totals_by_dimensions != credit_totals_by_dimensions:
        raise AccountingError("Weighted shipment lot credits differ from their exact selected purchase origins")
    actual_destinations = {key: value for key, value in actual_destinations.items() if value}
    expected_destinations = {key: value for key, value in expected_destinations.items() if value}
    if actual_destinations != expected_destinations:
        raise AccountingError("Weighted shipment mapping differs from its posted expense lines")
    return {"anchor_entry_id": anchor_entry_id, "posting_date": posting_date, "receipt_id": receipt_id,
            "credit_keys": tuple(event_credits), "credit_lines": tuple(event_credits), "origins": origins}


def _apply_weighted_physical_expense_group(group, baseline, prospective):
    from modules.accounting.shipment_preview import shipment_cost_shares

    origins = group["origins"]
    issue_quantity = sum((origin["quantity"] for origin in origins), Decimal(0))
    pool_quantity = sum((layer["quantity"] for layer in baseline), Decimal(0))
    before_total = sum((layer["amount"] for layer in baseline), Decimal(0))
    after_total = sum((layer["amount"] for layer in prospective), Decimal(0))
    baseline_issue_cents = _weighted_issue_cents(before_total, issue_quantity, pool_quantity)
    prospective_issue_cents = _weighted_issue_cents(after_total, issue_quantity, pool_quantity)
    origin_quantities = [origin["quantity"] for origin in origins]
    baseline_origin_cents = shipment_cost_shares(baseline_issue_cents, origin_quantities)
    booked_origin_cents = [origin["booked_cents"] for origin in origins]
    if baseline_origin_cents != booked_origin_cents or sum(booked_origin_cents) != baseline_issue_cents:
        raise AccountingError("Weighted shipment booked cost differs from its independently replayed pool")
    if not origins or issue_quantity > pool_quantity:
        raise AccountingError("Weighted shipment exceeds its independently replayed physical pool")
    prospective_origin_cents = shipment_cost_shares(prospective_issue_cents, origin_quantities)
    destinations = {}
    for origin, old_origin_cents, new_origin_cents in zip(
        origins, baseline_origin_cents, prospective_origin_cents, strict=True,
    ):
        mapping_quantities = [mapping["qty"] for mapping in origin["mappings"]]
        old_mapping_cents = [mapping["booked"] for mapping in origin["mappings"]]
        new_mapping_cents = shipment_cost_shares(new_origin_cents, mapping_quantities)
        if sum(old_mapping_cents) != old_origin_cents or sum(new_mapping_cents) != new_origin_cents:
            raise AccountingError("Weighted shipment analytical cost shares do not conserve origin cost")
        for mapping, old_cents, new_cents in zip(
            origin["mappings"], old_mapping_cents, new_mapping_cents, strict=True,
        ):
            key = mapping["account"], tuple(sorted(mapping["dimensions"].items()))
            row = destinations.setdefault(key, {
                "account": mapping["account"], "dimensions": mapping["dimensions"], "old_cents": 0,
                "new_cents": 0,
            })
            row["old_cents"] += old_cents
            row["new_cents"] += new_cents
    if sum(origin["booked_cents"] for origin in origins) != baseline_issue_cents:
        raise AccountingError("Weighted shipment cost evidence does not conserve its recorded pool amount")
    for pool in (baseline, prospective):
        indexed = {(layer["entry_id"], layer["line_id"]): layer for layer in pool}
        for origin in origins:
            layer = indexed.get((origin["entry_id"], origin["line_id"]))
            if (layer is None or layer["dimensions"] != origin["dimensions"]
                    or layer["quantity"] < origin["quantity"]):
                raise AccountingError("Weighted shipment physical origin is no longer available at its posting date")
            layer["quantity"] -= origin["quantity"]
    _distribute_pool_value(baseline, before_total - Decimal(baseline_issue_cents) / 100)
    _distribute_pool_value(prospective, after_total - Decimal(prospective_issue_cents) / 100)
    destination_rows = [
        {"account": row["account"], "dimensions": row["dimensions"],
         "delta_byn": format(Decimal(row["new_cents"] - row["old_cents"]) / 100, ".2f")}
        for _, row in sorted(destinations.items())
    ]
    delta_cents = sum(row["new_cents"] - row["old_cents"] for row in destinations.values())
    if delta_cents != prospective_issue_cents - baseline_issue_cents:
        raise AccountingError("Weighted shipment analytical destinations do not conserve its repriced cost")
    return {"kind": "weighted_shipment", "receipt_id": group["receipt_id"],
            "entry_id": group["anchor_entry_id"], "credit_lines": list(group["credit_lines"]),
            "destinations": destination_rows, "delta_byn": format(Decimal(delta_cents) / 100, ".2f")}
