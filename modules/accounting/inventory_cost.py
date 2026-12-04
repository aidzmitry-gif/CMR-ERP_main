"""Read-only inventory cost preview for policy-selected valuation layers."""
import hashlib
import json
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from fractions import Fraction

from sqlalchemy import select, text

from modules.accounting.models import Entry, Line, Policy
from modules.accounting.service import (
    PAID_POOL_EXPENSE_REVERSAL_RULE,
    POOL_EXPENSE_REVERSAL,
    POOL_EXPENSE_REVERSAL_RULE,
    AccountingError,
    lock_organization,
)
from modules.accounting.zero_value_disposals import (
    AllocatedZeroValueDisposalCommand,
    AuthenticatedZeroValueDisposal,
    ZeroValueInventoryLayer,
    receipt_digest,
)


@dataclass(frozen=True)
class ShipmentQuantityCredit:
    """A single zero-cost bucket supplied by the verified shipment receipt loader."""

    organization_id: int
    receipt_id: int
    anchor_entry_id: int
    posting_date: date
    source: str
    act_digest: str
    layer: ZeroValueInventoryLayer

    def consume(self, quantity, amount):
        taken = self.layer.quantity
        if taken > quantity or quantity <= 0 or amount < 0:
            raise AccountingError("Zero-cost shipment exceeds its historical lot balance")
        cost = amount if taken == quantity else (amount * taken / quantity).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP,
        )
        if cost != 0:
            raise AccountingError("Shipment quantity credit has nonzero historical cost")
        return quantity - taken

    def evidence(self):
        return {
            "shipment_receipt_id": self.receipt_id, "entry_id": self.anchor_entry_id, "line_id": None,
            "source": self.source, "source_version": 1, "act_digest": self.act_digest, "side": "credit",
            "quantity": format(self.layer.quantity, ".6f"), "amount_byn": "0.00",
            "source_entry_id": self.layer.source_entry_id, "source_line_id": self.layer.source_line_id,
        }


@dataclass(frozen=True)
class WeightedZeroReturnEvent:
    """A verified entryless quantity event from a weighted zero-value return."""

    organization_id: int
    account: str
    posting_date: date
    registration_token: int
    source_id: int
    dimensions: dict
    side: str
    quantity: Decimal

    def evidence(self):
        return {
            "return_admission_line_id": self.source_id,
            "registration_token": self.registration_token,
            "posting_date": self.posting_date.isoformat(),
            "entry_id": None,
            "line_id": None,
            "side": self.side,
            "quantity": format(self.quantity, ".6f"),
            "amount_byn": "0.00",
            "dimensions": dict(self.dimensions),
            "weighted_zero_return": True,
        }


async def load_weighted_zero_return_events(session, org_id, account, warehouse, sku, through_date,
                                          before_registration_token=None):
    """Load only the verified entryless admissions used in weighted pool replay.

    Older PostgreSQL installations without the replay function keep their prior
    behavior. When the function exists, malformed or out-of-scope evidence is
    an accounting error rather than a silently omitted quantity.
    """
    if account.split(".")[0] != "41" or session.get_bind().dialect.name != "postgresql":
        return ()
    available = await session.scalar(text("""
        SELECT to_regprocedure(
          'accounting.weighted_zero_return_events(integer,text,text,text,date,integer)'
        ) IS NOT NULL
    """))
    if available is not True:
        return ()
    rows = (await session.execute(text("""
        SELECT posting_date,registration_token,source_id,dimensions,side,quantity
        FROM accounting.weighted_zero_return_events(
            :org,:account,:warehouse,:sku,:through_date,:before_token
        )
    """), {"org": org_id, "account": account, "warehouse": warehouse, "sku": sku,
          "through_date": through_date, "before_token": before_registration_token})).mappings()
    events = []
    identities = set()
    for row in rows:
        try:
            token, source_id = int(row["registration_token"]), int(row["source_id"])
            quantity = Decimal(str(row["quantity"]))
            posting_date = row["posting_date"]
            dimensions = row["dimensions"]
            side = row["side"]
        except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
            raise AccountingError("Weighted zero-return event has an invalid source shape") from exc
        identity = (token, source_id, side)
        if (token <= 0 or source_id <= 0 or identity in identities or not quantity.is_finite() or quantity <= 0
                or not isinstance(posting_date, date) or posting_date > through_date
                or before_registration_token is not None and token >= before_registration_token
                or side not in {"debit", "credit"} or not isinstance(dimensions, dict)
                or dimensions.get("warehouse") != warehouse or dimensions.get("sku") != sku
                or not isinstance(dimensions.get("lot"), str) or not dimensions["lot"].startswith("return:")):
            raise AccountingError("Weighted zero-return event differs from its verified inventory pool")
        identities.add(identity)
        events.append(WeightedZeroReturnEvent(
            organization_id=org_id, account=account, posting_date=posting_date,
            registration_token=token, source_id=source_id, dimensions=dict(dimensions),
            side=side, quantity=quantity,
        ))
    return tuple(sorted(events, key=lambda event: (event.posting_date, event.registration_token, event.source_id)))


async def load_shipment_quantity_credits(session, org_id, account):
    if account.split(".")[0] != "41" or session.get_bind().dialect.name != "postgresql":
        return ()
    if not await session.scalar(text("""
        SELECT to_regprocedure('accounting.wms_shipment_quantity_history(integer,text)') IS NOT NULL
    """)):
        return ()
    rows = (await session.execute(text("""
        SELECT * FROM accounting.wms_shipment_quantity_history(:org, :account)
    """), {"org": org_id, "account": account})).mappings()
    return tuple(ShipmentQuantityCredit(
        organization_id=org_id, receipt_id=row["shipment_receipt_id"], anchor_entry_id=row["entry_id"],
        posting_date=row["posting_date"], source=row["source"], act_digest=row["act_digest"],
        layer=ZeroValueInventoryLayer(
            source_entry_id=row["origin_entry_id"], source_line_id=row["origin_line_id"],
            inventory_account=account, inventory_dimensions=row["dimensions"], quantity=row["quantity"],
        ),
    ) for row in rows)


def _chronological_events(rows, org_id, cutoff, zero_value_disposals, before_registration_token=None,
                          authenticated_dispositions=(), inventory_account=None, shipment_quantity_credits=(),
                          weighted_zero_return_events=()):
    """Merge ledger rows with independently authenticated entryless events."""
    from modules.accounting.inventory_allocation_loader import AuthenticatedInventoryDisposition

    complete_rows = tuple(rows) if shipment_quantity_credits else rows
    rows = [(entry, line) for entry, line in complete_rows
            if before_registration_token is None or entry.id < before_registration_token]
    if (not zero_value_disposals and not authenticated_dispositions and not shipment_quantity_credits
            and not weighted_zero_return_events):
        return [(entry.posting_date, entry.id, line.id, entry, line, None) for entry, line in rows]
    sources = {(entry.id, line.id): (entry, line) for entry, line in rows}
    receipt_ids, tokens, disposition_entries, replaced, admitted_dispositions = set(), set(), set(), set(), []
    for receipt in zero_value_disposals:
        if not isinstance(receipt, AuthenticatedZeroValueDisposal) or receipt.organization_id != org_id:
            raise AccountingError("Zero-value disposal provenance is not authenticated for this organization")
        if (receipt.receipt_id in receipt_ids or receipt.registration_token in tokens
            or receipt.digest != receipt_digest(receipt.organization_id, receipt.actor, receipt.command)):
            raise AccountingError("Zero-value disposal receipt identity or digest changed during replay")
        receipt_ids.add(receipt.receipt_id)
        tokens.add(receipt.registration_token)
    for disposition in authenticated_dispositions:
        if not isinstance(disposition, AuthenticatedInventoryDisposition):
            raise AccountingError("Inventory allocation replay event has an unsupported type")
        disposition.verify_snapshot()
        if disposition.organization_id != org_id:
            raise AccountingError("Inventory allocation provenance is not authenticated for this organization")
        accounts = {layer.inventory_account for layer in disposition.allocation.layers}
        if len(accounts) != 1:
            raise AccountingError("Inventory allocation spans more than one account")
        if inventory_account is not None and accounts != {inventory_account}:
            continue
        if before_registration_token is not None and disposition.registration_token >= before_registration_token:
            continue
        if disposition.entry_id in disposition_entries or disposition.registration_token in tokens:
            raise AccountingError("Inventory allocation replay registration is duplicated")
        disposition_entries.add(disposition.entry_id)
        tokens.add(disposition.registration_token)
        positive = [layer for layer in disposition.allocation.layers if layer.amount_byn > 0]
        if len(positive) != len(disposition.replaced_credit_line_ids):
            raise AccountingError("Inventory allocation replacement count changed")
        for line_id, layer in zip(disposition.replaced_credit_line_ids, positive, strict=True):
            replacement = sources.get((disposition.entry_id, line_id))
            if replacement is None:
                raise AccountingError("Inventory allocation replacement line is missing from replay history")
            entry, line = replacement
            if (entry.id != disposition.entry_id or entry.posting_date != disposition.posting_date
                    or entry.source != disposition.source or entry.source_version != disposition.source_version
                    or line.side != "credit" or line.account_code != layer.inventory_account
                    or line.quantity != layer.quantity or line.amount != layer.amount_byn
                    or line.dimensions != layer.inventory_dimensions or line.currency != "BYN"
                    or line.category != "asset" or line.cash):
                raise AccountingError("Inventory allocation replacement line changed")
        if any(line_id in replaced for line_id in disposition.replaced_credit_line_ids):
            raise AccountingError("Inventory allocation replaces a credit more than once")
        replaced.update(disposition.replaced_credit_line_ids)
        admitted_dispositions.append(disposition)
    events = [(entry.posting_date, entry.id, line.id, entry, line, None) for entry, line in rows
              if line.id not in replaced]
    for receipt in zero_value_disposals:
        if before_registration_token is not None and receipt.registration_token >= before_registration_token:
            continue
        command = receipt.command
        is_v4 = isinstance(command, AllocatedZeroValueDisposalCommand)
        if is_v4:
            accounts = {layer.inventory_account for layer in command.allocation.layers}
            if len(accounts) != 1:
                raise AccountingError("Allocation zero-value receipt spans more than one account")
            if inventory_account is not None and accounts != {inventory_account}:
                continue
        for layer in command.inventory_layers:
            source = sources.get((layer.source_entry_id, layer.source_line_id))
            if (source is None or source[0].posting_date > receipt.posting_date
                or source[0].id >= receipt.registration_token or source[1].side != "debit"
                or source[1].quantity is None or source[1].quantity <= 0
                or source[1].account_code != layer.inventory_account
                or (source[1].dimensions or {}) != layer.inventory_dimensions):
                raise AccountingError("Zero-value disposal source layer does not match ledger history")
            if not is_v4:
                events.append((receipt.posting_date, receipt.registration_token, receipt.receipt_id, None, None, (receipt, layer)))
        if is_v4:
            events.append((receipt.posting_date, receipt.registration_token, receipt.receipt_id, None, None, receipt))
    for disposition in admitted_dispositions:
        events.append((disposition.posting_date, disposition.registration_token, 0, None, None, disposition))
    if shipment_quantity_credits:
        anchors, receipt_anchors, source_anchors, origins = {}, {}, {}, set()
        dimensions_keys = ("warehouse", "sku", "lot")
        monetary_credits = {
            (entry.source.split(":part:", 1)[0], line.account_code,
             tuple((line.dimensions or {}).get(key) for key in dimensions_keys))
            for entry, line in complete_rows if line.side == "credit" and line.quantity is not None
        }
        for credit in shipment_quantity_credits:
            if (not isinstance(credit, ShipmentQuantityCredit) or credit.organization_id != org_id
                    or credit.receipt_id <= 0 or credit.anchor_entry_id <= 0
                    or not credit.source.startswith(f"wms:physical-shipment:{org_id}:")):
                raise AccountingError("Shipment quantity credit has an invalid receipt identity")
            layer = credit.layer
            anchor = credit.anchor_entry_id
            if inventory_account is not None and layer.inventory_account != inventory_account:
                continue
            if before_registration_token is not None and anchor >= before_registration_token:
                continue
            header = (credit.receipt_id, credit.source, credit.act_digest, credit.posting_date)
            origin = (layer.source_entry_id, layer.source_line_id)
            if (anchor in tokens or anchors.setdefault(anchor, header) != header or (anchor, origin) in origins
                    or receipt_anchors.setdefault(credit.receipt_id, anchor) != anchor
                    or source_anchors.setdefault(credit.source, anchor) != anchor):
                raise AccountingError("Shipment quantity credit reuses a receipt or source line")
            origins.add((anchor, origin))
            acquisition = sources.get(origin)
            dimensions = layer.inventory_dimensions
            if (acquisition is None or origin[0] >= anchor or acquisition[0].posting_date > credit.posting_date
                    or acquisition[1].side != "debit" or acquisition[1].quantity is None or acquisition[1].quantity <= 0
                    or acquisition[1].account_code != layer.inventory_account or acquisition[1].dimensions != dimensions):
                raise AccountingError("Shipment quantity credit does not match its acquisition")
            if (credit.source, layer.inventory_account, tuple(dimensions[key] for key in dimensions_keys)) in monetary_credits:
                raise AccountingError("Shipment quantity credit duplicates a monetary inventory credit")
            events.append((credit.posting_date, anchor, layer.source_line_id, None, None, credit))
    weighted_return_identities = set()
    for event in weighted_zero_return_events:
        if not isinstance(event, WeightedZeroReturnEvent) or event.organization_id != org_id:
            raise AccountingError("Weighted zero-return event has an invalid organization identity")
        if event.account.split(".")[0] != "41" or event.posting_date > cutoff:
            raise AccountingError("Weighted zero-return event is not applicable to this inventory replay")
        if inventory_account is not None and event.account != inventory_account:
            continue
        if before_registration_token is not None and event.registration_token >= before_registration_token:
            continue
        identity = (event.registration_token, event.source_id, event.side)
        if identity in weighted_return_identities:
            raise AccountingError("Weighted zero-return event is duplicated")
        weighted_return_identities.add(identity)
        events.append((event.posting_date, event.registration_token, event.source_id, None, None, event))
    return sorted(events, key=lambda item: item[:3])


async def _inventory_rows(session, org_id, data, *, include_return_values=False):
    await lock_organization(session, org_id)
    policy = await session.scalar(select(Policy).where(
        Policy.organization_id == org_id, Policy.effective_from <= data.posting_date,
    ).order_by(Policy.effective_from.desc()).limit(1))
    if policy is None or policy.id != data.policy_id:
        raise AccountingError("Select the applicable accounting policy")
    if policy.inventory_method not in {"specific", "fifo", "weighted_average"}:
        raise AccountingError("The selected inventory valuation method is not supported")
    finished_goods = False
    if data.account.split(".")[0] not in {"10", "41"}:
        from modules.accounting.production_output_inventory import is_finished_goods_account

        if not is_finished_goods_account(policy, data.account):
            raise AccountingError("Select an owned inventory account 10/41 or the policy finished-goods account")
        finished_goods = True
    rows = (await session.execute(select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id, Line.account_code == data.account,
    ).order_by(Entry.posting_date, Entry.id, Line.id))).all()
    from modules.accounting.onec_inventory_scope import valuation_rows

    rows = await valuation_rows(session, org_id, data.sku, rows)
    if not include_return_values:
        from modules.accounting.quantity_expense_disposition import separate_return_freight_lines

        rows, _ = await separate_return_freight_lines(session, org_id, rows)
    verified_output_lines = frozenset()
    if finished_goods:
        from modules.accounting.production_output_inventory import verified_output_lines

        verified_output_lines = await verified_output_lines(
            session, org_id, policy, data.account, data.posting_date,
            {"warehouse": data.warehouse, "sku": data.sku, "lot": getattr(data, "lot", "")},
        )
    return policy, rows, verified_output_lines, finished_goods


def _distribute_pool_value(layers, amount):
    """Keep the actual ledger value on the remaining physical quantities."""
    active = [layer for layer in layers if layer["quantity"] > 0]
    cents = Fraction(amount) * 100
    if cents < 0 or cents.denominator != 1:
        raise AccountingError("Weighted-average history has an invalid remaining book value")
    if not active:
        if cents:
            raise AccountingError("Empty inventory pool retains book value")
        for layer in layers:
            layer["amount"] = Decimal(0)
        return
    quantity = sum((Fraction(layer["quantity"]) for layer in active), Fraction())
    quotas = [cents * Fraction(layer["quantity"]) / quantity for layer in active]
    values = [quota.numerator // quota.denominator for quota in quotas]
    residual = cents.numerator - sum(values)
    ranked = sorted(range(len(active)), key=lambda index: (-(quotas[index] - values[index]), index))
    for index in ranked[:residual]:
        values[index] += 1
    for layer, value in zip(active, values, strict=True):
        layer["amount"] = Decimal(value) / 100
    for layer in layers:
        if layer["quantity"] == 0:
            layer["amount"] = Decimal(0)


def _inventory_layer_identity(layer):
    admission_id = layer.get("return_admission_line_id")
    if admission_id is not None:
        return "weighted-zero-return", admission_id
    return "ledger", layer["entry_id"], layer["line_id"]


def _weighted_source_key(layer):
    admission_id = layer.get("return_admission_line_id")
    if admission_id is not None:
        return "weighted_zero_return", admission_id
    if "source_entry_id" in layer:
        return layer["source_entry_id"], layer["source_line_id"]
    return layer["entry_id"], layer["line_id"]


def _merge_replayed_layers(layers, updated, weighted_return_layers):
    by_identity = {_inventory_layer_identity(layer): layer for layer in updated}
    if len(by_identity) != len(updated):
        raise AccountingError("Inventory history repeats a layer identity")
    merged = [by_identity.get(_inventory_layer_identity(layer), layer) for layer in layers]
    for source_id, (event, _) in tuple(weighted_return_layers.items()):
        replacement = by_identity.get(("weighted-zero-return", source_id))
        if replacement is not None:
            weighted_return_layers[source_id] = (event, replacement)
    return merged


def _valuation_layers(rows, target, posting_date, *, verified_value_lines=frozenset(),
                      verified_output_lines=frozenset(), finished_goods=False, method="fifo",
                      zero_value_disposals=(), authenticated_dispositions=(), organization_id=None,
                      before_registration_token=None, inventory_account=None, shipment_quantity_credits=(),
                      weighted_zero_return_events=()):
    """Build chronological available inventory layers for FIFO/average methods.

    The physical identity remains explicit (warehouse/SKU/lot).  A debit adds
    a layer and a credit consumes earlier layers.  Late value-only adjustments
    are admitted only through an existing verified late-cost receipt.  The
    adjustment must match exactly one still-open physical layer; ambiguous
    same-lot layers are rejected instead of silently changing the wrong layer.
    """
    from modules.accounting.inventory_allocation_loader import AuthenticatedInventoryDisposition

    layers = []
    requested_lot = target.get("lot")
    if shipment_quantity_credits or authenticated_dispositions or weighted_zero_return_events or any(
        isinstance(receipt, AuthenticatedZeroValueDisposal)
        and isinstance(receipt.command, AllocatedZeroValueDisposalCommand)
        for receipt in zero_value_disposals
    ):
        # Replay complete source packets before projecting a requested lot.
        target = {**target, "lot": ""}
    evidence = []
    matched = False
    checked_zero_receipts = set()
    weighted_return_layers = {}
    pool_value_origins = getattr(verified_value_lines, "pool_origins", {})
    if organization_id is None and zero_value_disposals:
        raise AccountingError("Zero-value disposal replay needs an organization identity")
    for _, _, _, entry, line, zero_event in _chronological_events(
        rows, organization_id, posting_date, zero_value_disposals, before_registration_token,
            authenticated_dispositions, inventory_account, shipment_quantity_credits,
            weighted_zero_return_events,
    ):
        if isinstance(zero_event, WeightedZeroReturnEvent):
            if method != "weighted_average":
                raise AccountingError("Weighted zero-return events require weighted-average valuation")
            dimensions = dict(zero_event.dimensions)
            if dimensions["warehouse"] != target["warehouse"] or dimensions["sku"] != target["sku"]:
                continue
            if zero_event.posting_date > posting_date:
                raise AccountingError("Weighted zero-return event is later than the valuation date")
            if zero_event.side == "debit":
                if zero_event.source_id in weighted_return_layers:
                    raise AccountingError("Weighted zero-return admission is registered more than once")
                layer = {
                    "lot": dimensions["lot"], "quantity": zero_event.quantity, "amount": Decimal(0),
                    "dimensions": dimensions, "entry_id": None, "line_id": None,
                    "posting_date": zero_event.posting_date.isoformat(),
                    "return_admission_line_id": zero_event.source_id,
                    "registration_token": zero_event.registration_token,
                }
                layers.append(layer)
                weighted_return_layers[zero_event.source_id] = (zero_event, layer)
                _distribute_pool_value(layers, sum((item["amount"] for item in layers), Decimal(0)))
            else:
                prior = weighted_return_layers.get(zero_event.source_id)
                if prior is None:
                    raise AccountingError("Weighted zero-return consumption has no earlier admission")
                admission, layer = prior
                if (zero_event.registration_token <= admission.registration_token
                        or zero_event.posting_date < admission.posting_date
                        or dimensions != layer["dimensions"] or zero_event.quantity > layer["quantity"]):
                    raise AccountingError("Weighted zero-return consumption exceeds or changes its admission")
                pool_value = sum((item["amount"] for item in layers), Decimal(0))
                layer["quantity"] -= zero_event.quantity
                _distribute_pool_value(layers, pool_value)
            evidence.append(zero_event.evidence())
            matched = True
            continue
        if isinstance(zero_event, AuthenticatedInventoryDisposition):
            allocation = zero_event.allocation
            first = allocation.layers[0].inventory_dimensions
            if first.get("warehouse") != target["warehouse"] or first.get("sku") != target["sku"]:
                continue
            if zero_event.posting_date > posting_date:
                raise AccountingError("Selected SKU has later movements; chronological costing is required")
            if method == "specific":
                raise AccountingError("Explicit source allocation replay requires FIFO or weighted-average policy")
            if method != allocation.valuation_method:
                raise AccountingError("Inventory allocation policy differs from replay policy")
            scope = zero_event.selection_lot if method == "fifo" else ""
            selected_layers = [layer for layer in layers if not scope or layer["lot"] == scope]
            updated = replay_source_allocation(selected_layers, allocation)
            layers = _merge_replayed_layers(layers, updated, weighted_return_layers)
            evidence.append({"entry_id": zero_event.entry_id, "line_id": None, "source": zero_event.source,
                             "source_version": zero_event.source_version, "side": "credit",
                             "quantity": format(allocation.quantity, ".6f"), "amount_byn": format(allocation.amount_byn, ".2f"),
                             "explicit_allocation": True})
            matched = True
            continue
        if (isinstance(zero_event, AuthenticatedZeroValueDisposal)
                and isinstance(zero_event.command, AllocatedZeroValueDisposalCommand)):
            command = zero_event.command
            allocation = command.allocation
            first = allocation.layers[0].inventory_dimensions
            if ((inventory_account is not None and allocation.layers[0].inventory_account != inventory_account)
                    or first.get("warehouse") != target["warehouse"] or first.get("sku") != target["sku"]):
                continue
            if zero_event.posting_date > posting_date:
                raise AccountingError("Selected SKU has later movements; chronological costing is required")
            if method != command.valuation_method:
                raise AccountingError("Allocation zero-value policy differs from replay policy")
            scope = command.document["lot"] if method == "fifo" else ""
            selected_layers = [layer for layer in layers if not scope or layer["lot"] == scope]
            updated = replay_source_allocation(selected_layers, allocation)
            layers = _merge_replayed_layers(layers, updated, weighted_return_layers)
            evidence.append({"receipt_id": zero_event.receipt_id, "registration_token": zero_event.registration_token,
                             "entry_id": None, "line_id": None, "source": command.source,
                             "source_version": command.source_version, "side": "credit",
                             "quantity": format(allocation.quantity, ".6f"), "amount_byn": "0.00",
                             "zero_value_disposal": True, "explicit_allocation": True})
            matched = True
            continue
        if isinstance(zero_event, ShipmentQuantityCredit):
            source_layer = zero_event.layer
            dimensions = source_layer.inventory_dimensions
            if dimensions["warehouse"] != target["warehouse"] or dimensions["sku"] != target["sku"]:
                continue
            if zero_event.posting_date > posting_date:
                raise AccountingError("Selected SKU has later movements; chronological costing is required")
            if method != "fifo":
                raise AccountingError("Shipment quantity credit requires FIFO costing")
            matches = [layer for layer in layers if layer["entry_id"] == source_layer.source_entry_id
                       and layer["line_id"] == source_layer.source_line_id]
            if len(matches) != 1:
                raise AccountingError("Shipment quantity credit does not match an available FIFO source")
            layer = matches[0]
            layer["quantity"] = zero_event.consume(layer["quantity"], layer["amount"])
            evidence.append(zero_event.evidence())
            matched = True
            continue
        if zero_event is not None:
            receipt, source_layer = zero_event
            dimensions = source_layer.inventory_dimensions
            if dimensions.get("warehouse") != target["warehouse"] or dimensions.get("sku") != target["sku"]:
                continue
            if method != "weighted_average" and target.get("lot") and dimensions.get("lot") != target["lot"]:
                continue
            if receipt.posting_date > posting_date:
                raise AccountingError("Selected SKU has later movements; chronological costing is required")
            matches = [layer for layer in layers if layer["entry_id"] == source_layer.source_entry_id
                       and layer["line_id"] == source_layer.source_line_id and layer["quantity"] >= source_layer.quantity]
            if len(matches) != 1:
                raise AccountingError("Zero-value disposal exceeds or misses its source inventory layer")
            pool_value = sum((layer["amount"] for layer in layers), Decimal(0))
            pool_quantity = sum((layer["quantity"] for layer in layers), Decimal(0))
            layer = matches[0]
            if method == "weighted_average" and receipt.receipt_id not in checked_zero_receipts:
                command_quantity = sum((item.quantity for item in receipt.command.inventory_layers
                                        if item.inventory_dimensions.get("warehouse") == target["warehouse"]
                                        and item.inventory_dimensions.get("sku") == target["sku"]), Decimal(0))
                expected_cost = (pool_value * command_quantity / pool_quantity).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP)
                if expected_cost != 0:
                    raise AccountingError("Zero-value disposal command still carries rounded pool value")
                checked_zero_receipts.add(receipt.receipt_id)
            expected_cost = (layer["amount"] if source_layer.quantity == layer["quantity"]
                             else (layer["amount"] * source_layer.quantity / layer["quantity"]).quantize(
                                 Decimal("0.01"), rounding=ROUND_HALF_UP)) if method != "weighted_average" else Decimal(0)
            if expected_cost != 0:
                raise AccountingError("Zero-value disposal source layer still carries book value")
            layer["quantity"] -= source_layer.quantity
            if method != "weighted_average":
                layer["amount"] -= expected_cost
            if method == "weighted_average":
                _distribute_pool_value(layers, pool_value)
            evidence.append({"receipt_id": receipt.receipt_id, "entry_id": None, "line_id": None,
                             "source": receipt.command.source, "source_version": receipt.command.source_version,
                             "side": "credit", "quantity": format(source_layer.quantity, ".6f"),
                             "amount_byn": "0.00", "lot": dimensions["lot"], "zero_value_disposal": True})
            matched = True
            continue
        dimensions = line.dimensions or {}
        required = ("warehouse", "sku", "lot")
        if any(not dimensions.get(key) for key in required):
            raise AccountingError("Inventory account contains movements without warehouse, SKU or lot; reconcile first")
        if line.category != "asset" or line.cash:
            raise AccountingError("Lot movement is not owned inventory")
        if line.currency != "BYN":
            raise AccountingError("Foreign-currency inventory requires a separate issue rule")
        if entry.posting_date > posting_date:
            if dimensions.get("warehouse") == target["warehouse"] and dimensions.get("sku") == target["sku"]:
                raise AccountingError("Selected SKU has later movements; chronological costing is required")
            continue
        if dimensions.get("warehouse") != target["warehouse"] or dimensions.get("sku") != target["sku"]:
            continue
        if method != "weighted_average" and target.get("lot") and dimensions.get("lot") != target["lot"]:
            continue
        if finished_goods and line.side == "debit" and (entry.id, line.id) not in verified_output_lines and (entry.id, line.id) not in verified_value_lines:
            raise AccountingError("Finished-goods layer has no verified production output receipt")
        matched = True
        value_key = (entry.id, line.id)
        value_only = value_key in verified_value_lines
        if value_only:
            origin = pool_value_origins.get(value_key)
            if origin is not None:
                supported = (entry.operation, entry.rule_version) in {
                    ("inventory_late_cost", "late-cost-pool-v3"),
                    (POOL_EXPENSE_REVERSAL, POOL_EXPENSE_REVERSAL_RULE),
                    (POOL_EXPENSE_REVERSAL, PAID_POOL_EXPENSE_REVERSAL_RULE),
                }
                if (not supported
                        or line.quantity is not None or line.amount <= 0
                        or line.category != "asset" or line.cash or line.currency != "BYN"
                        or not isinstance(origin, tuple) or len(origin) != 2
                        or any(type(item) is not int or item <= 0 for item in origin)):
                    raise AccountingError("Invalid V3 inventory value adjustment")
                matches = [layer for layer in layers
                           if (layer["entry_id"], layer["line_id"]) == origin and layer["quantity"] > 0]
                if len(matches) != 1 or matches[0]["dimensions"] != dimensions:
                    raise AccountingError("V3 late cost does not identify one open acquisition layer")
                signed_amount = Decimal(line.amount) if line.side == "debit" else -Decimal(line.amount)
                if matches[0]["amount"] + signed_amount < 0:
                    raise AccountingError("V3 late cost makes its acquisition layer value negative")
                matches[0]["amount"] += signed_amount
                evidence.append({"entry_id": entry.id, "line_id": line.id, "source": entry.source,
                                 "source_version": entry.source_version, "side": line.side,
                                 "quantity": None, "amount_byn": format(Decimal(line.amount), ".2f"),
                                 "lot": dimensions["lot"], "late_cost": True,
                                 "acquisition_entry_id": origin[0], "acquisition_line_id": origin[1]})
                continue
            if (entry.operation not in {"inventory_late_cost", "production_output_cost_correction"}
                or entry.operation == "inventory_late_cost" and line.side != "debit"
                or line.quantity is not None or line.amount <= 0):
                raise AccountingError("Invalid verified inventory value adjustment")
            matches = [layer for layer in layers
                       if layer["dimensions"] == dimensions and layer["quantity"] > 0]
            if len(matches) != 1:
                raise AccountingError("Late cost must identify exactly one open inventory layer")
            amount = Decimal(line.amount)
            matches[0]["amount"] += amount if line.side == "debit" else -amount
            if method == "weighted_average":
                _distribute_pool_value(layers, sum((layer["amount"] for layer in layers), Decimal(0)))
            elif matches[0]["amount"] < 0:
                raise AccountingError("Output cost revision makes the layer value negative")
            evidence.append({"entry_id": entry.id, "line_id": line.id, "source": entry.source,
                             "source_version": entry.source_version, "side": line.side,
                             "quantity": None, "amount_byn": format(amount, ".2f"),
                             "lot": dimensions["lot"], "late_cost": True})
            continue
        if line.quantity is None:
            raise AccountingError("Inventory movement needs quantity for FIFO or weighted-average costing")
        quantity = Decimal(line.quantity)
        amount = Decimal(line.amount)
        if quantity <= 0 or amount <= 0:
            raise AccountingError("Inventory layer quantity and value must be positive")
        evidence.append({"entry_id": entry.id, "line_id": line.id, "source": entry.source,
                         "source_version": entry.source_version, "side": line.side,
                         "quantity": format(quantity, ".6f"), "amount_byn": format(amount, ".2f"),
                         "lot": dimensions["lot"]})
        if line.side == "debit":
            layers.append({"lot": dimensions["lot"], "quantity": quantity, "amount": amount,
                           "dimensions": dict(dimensions), "entry_id": entry.id, "line_id": line.id,
                           "posting_date": entry.posting_date.isoformat()})
            continue
        origin = getattr(verified_value_lines, "shipment_origins", {}).get((entry.id, line.id))
        if origin is not None:
            matches = [layer for layer in layers if (layer["entry_id"], layer["line_id"]) == origin]
            if (method != "fifo" or len(matches) != 1 or matches[0]["dimensions"] != dimensions
                    or matches[0]["quantity"] < quantity or matches[0]["amount"] < amount):
                raise AccountingError("Списание FIFO не соответствует подтверждённому слою отгрузки.")
            matches[0]["quantity"] -= quantity
            matches[0]["amount"] -= amount
            if matches[0]["quantity"] == 0 and matches[0]["amount"] != 0:
                raise AccountingError("Полная отгрузка FIFO оставила стоимость в исчерпанной партии.")
            continue
        pool_value = sum((layer["amount"] for layer in layers), Decimal(0))
        remaining = quantity
        for layer in layers:
            if remaining <= 0:
                break
            if layer["quantity"] <= 0 or layer["dimensions"] != dimensions:
                continue
            take = min(layer["quantity"], remaining)
            unit = layer["amount"] / layer["quantity"]
            layer["quantity"] -= take
            if method != "weighted_average":
                layer["amount"] -= unit * take
            remaining -= take
        if remaining > 0:
            raise AccountingError("Inventory history has insufficient quantity in the credited lot")
        if method == "weighted_average":
            _distribute_pool_value(layers, pool_value - amount)
    if not matched:
        return [], evidence
    if method == "weighted_average":
        _distribute_pool_value(layers, sum((layer["amount"] for layer in layers), Decimal(0)))
    available = [layer for layer in layers if layer["quantity"] > 0 and layer["amount"] >= 0
                 and (not requested_lot or layer["lot"] == requested_lot)]
    return available, evidence


def _layer_payload(layer, quantity, amount, *, include_source_identity=False):
    quantity_text = format(quantity.normalize(), "f") if quantity else "0"
    payload = {"lot": layer["lot"], "quantity": quantity_text,
            "amount_byn": format(amount, ".2f"), "dimensions": layer["dimensions"]}
    if layer.get("return_admission_line_id") is not None:
        payload.update(
            origin_kind="weighted_zero_return",
            return_admission_line_id=layer["return_admission_line_id"],
            registration_token=layer["registration_token"],
            posting_date=layer["posting_date"],
            source_entry_id=None,
            source_line_id=None,
        )
    elif include_source_identity:
        payload.update(source_entry_id=layer["entry_id"], source_line_id=layer["line_id"])
    return payload


def _select_policy_layers(layers, quantity, method):
    """Return the deterministic FIFO/weighted allocation without mutating layers."""
    live = [layer for layer in layers if layer["quantity"] > 0]
    total_quantity = sum((layer["quantity"] for layer in live), Decimal(0))
    total_amount = sum((layer["amount"] for layer in live), Decimal(0))
    if quantity > total_quantity:
        raise AccountingError("Disposition allocation exceeds the available quantity or cost")
    remaining, allocated, selected = quantity, Decimal(0), []
    average = total_amount / total_quantity if method == "weighted_average" else None
    for layer in live:
        if remaining <= 0:
            break
        take = min(layer["quantity"], remaining)
        if method == "fifo":
            cost = layer["amount"] if take == layer["quantity"] else (layer["amount"] * take / layer["quantity"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            cost = (take * average).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if take == remaining:
                cost = (quantity * average).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) - allocated
        selected.append((layer, take, cost))
        allocated += cost
        remaining -= take
    if method == "weighted_average" and any(cost < 0 for _, _, cost in selected):
        # The legacy final-residual formula is preserved unless its per-layer
        # rounding would create an impossible negative monetary portion.
        total_cents = int((quantity * average).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100)
        quotas = [Fraction(total_cents) * Fraction(take) / Fraction(quantity) for _, take, _ in selected]
        cents = [quota.numerator // quota.denominator for quota in quotas]
        residual = total_cents - sum(cents)
        for index in sorted(range(len(cents)), key=lambda item: (-(quotas[item] - cents[item]), item))[:residual]:
            cents[index] += 1
        selected = [(layer, take, Decimal(value) / 100)
                    for (layer, take, _), value in zip(selected, cents, strict=True)]
    return live, total_quantity, total_amount, selected


def replay_source_allocation(layers, allocation):
    """Validate a complete versioned selection and return new layer balances.

    This pure calculation does not authenticate persisted commands. A durable
    caller must verify organization, source and registration boundary first.
    Legacy ledger replay is deliberately unchanged.
    """
    from modules.accounting.zero_value_disposals import InventoryDispositionAllocation

    selection = InventoryDispositionAllocation.model_validate(allocation)
    with localcontext() as context:
        context.prec = 64
        live, quantity, amount, selected = _select_policy_layers(layers, selection.quantity, selection.valuation_method)
        if selection.quantity > quantity or selection.amount_byn > amount:
            raise AccountingError("Disposition allocation exceeds the available quantity or cost")
        expected = [(layer["entry_id"], layer["line_id"], layer["dimensions"], take, cost)
                    for layer, take, cost in selected]
        actual = [(item.source_entry_id, item.source_line_id, item.inventory_dimensions,
                   item.quantity, item.amount_byn) for item in selection.layers]
        if actual != expected:
            raise AccountingError("Disposition allocation differs from the policy-selected sources or cost")
        result = [{**layer, "dimensions": dict(layer["dimensions"])} for layer in layers]
        ledger_layers = [layer for layer in result if layer.get("return_admission_line_id") is None]
        by_source = {(layer["entry_id"], layer["line_id"]): layer for layer in ledger_layers}
        if len(by_source) != len(ledger_layers):
            raise AccountingError("Inventory history repeats an origin")
        for item in selection.layers:
            layer = by_source[item.source_entry_id, item.source_line_id]
            layer["quantity"] -= item.quantity
            if selection.valuation_method == "fifo":
                layer["amount"] -= item.amount_byn
        if selection.valuation_method == "weighted_average":
            _distribute_pool_value(result, amount - selection.amount_byn)
        return result


def project_source_allocation(baseline_layers, prospective_layers, allocation):
    """Revalue one authenticated disposition without rewriting its saved cost.

    The caller authenticates the complete chronological history and applies cost
    overlays to prospective layers. Both pools must retain identical physical
    origins and quantities. The original allocation still passes strict replay;
    only the separate prospective allocation may carry different money.
    This pure step does not authorize posting or authenticate source documents.
    """
    from modules.accounting.zero_value_disposals import InventoryDispositionAllocation

    selection = InventoryDispositionAllocation.model_validate(allocation)
    with localcontext() as context:
        context.prec = 64
        def physical(layers):
            return [{key: value for key, value in layer.items() if key != "amount"} for layer in layers]
        if physical(baseline_layers) != physical(prospective_layers):
            raise AccountingError("Prospective cost must preserve the complete physical inventory pool")
        for layer in [*baseline_layers, *prospective_layers]:
            amount = layer["amount"]
            if (not isinstance(amount, Decimal) or not amount.is_finite() or amount < 0
                    or (Fraction(amount) * 100).denominator != 1):
                raise AccountingError("Prospective inventory cost must be nonnegative whole cents")
            if layer["quantity"] < 0 or (layer["quantity"] == 0 and amount != 0):
                raise AccountingError("An exhausted inventory layer cannot retain value")
        baseline = replay_source_allocation(baseline_layers, selection)
        _, _, _, selected = _select_policy_layers(
            prospective_layers, selection.quantity, selection.valuation_method)
        # The selector depends on quantities, not the prospective value overlay.
        # Keep its exact origin ordering and dimensions, including zero portions.
        expected = [(item.source_entry_id, item.source_line_id, item.inventory_dimensions, item.quantity)
                    for item in selection.layers]
        if [(layer["entry_id"], layer["line_id"], layer["dimensions"], take)
                for layer, take, _ in selected] != expected:
            raise AccountingError("Prospective cost changed the reviewed physical source selection")
        projected = InventoryDispositionAllocation.model_validate({
            **selection.model_dump(),
            "amount_byn": sum((cost for _, _, cost in selected), Decimal(0)),
            "layers": [{**item.model_dump(), "amount_byn": cost}
                       for item, (_, _, cost) in zip(selection.layers, selected, strict=True)],
        })
        prospective = replay_source_allocation(prospective_layers, projected)
        for before, after, disposed in ((baseline_layers, baseline, selection.amount_byn),
                                        (prospective_layers, prospective, projected.amount_byn)):
            if (sum(Fraction(layer["amount"]) for layer in before)
                    != sum(Fraction(layer["amount"]) for layer in after) + Fraction(disposed)):
                raise AccountingError("Inventory cost projection does not conserve pool value")
        return {"baseline_layers": baseline, "prospective_layers": prospective,
                "allocation": projected, "delta_byn": projected.amount_byn - selection.amount_byn}


def _lot_balance(rows, target, posting_date, *, verified_value_lines=frozenset(),
                  verified_output_lines=frozenset(), finished_goods=False, zero_value_disposals=(),
                 organization_id=None, before_registration_token=None, inventory_account=None, shipment_quantity_credits=()):
    """Caller must authenticate each admitted (entry_id, line_id) cost adjustment.

    Public callers admit none until the durable late-cost verifier is wired.
    """
    evidence = []
    inventory_dimensions = None
    acquisition = None
    adjusted = False
    pool_value_origins = getattr(verified_value_lines, "pool_origins", {})
    with localcontext() as context:
        context.prec = 64
        quantity, amount = Decimal(0), Decimal(0)
        checked_zero_receipts = set()
        if organization_id is None and zero_value_disposals:
            raise AccountingError("Zero-value disposal replay needs an organization identity")
        for _, _, _, entry, line, zero_event in _chronological_events(
            rows, organization_id, posting_date, zero_value_disposals, before_registration_token,
            inventory_account=inventory_account, shipment_quantity_credits=shipment_quantity_credits
        ):
            if isinstance(zero_event, ShipmentQuantityCredit):
                dimensions = zero_event.layer.inventory_dimensions
                if any(dimensions[key] != value for key, value in target.items()):
                    continue
                if zero_event.posting_date > posting_date or dimensions != inventory_dimensions:
                    raise AccountingError("Shipment quantity credit requires chronological ownership of its lot")
                quantity = zero_event.consume(quantity, amount)
                evidence.append(zero_event.evidence())
                continue
            if zero_event is not None:
                if (isinstance(zero_event, AuthenticatedZeroValueDisposal)
                        and isinstance(zero_event.command, AllocatedZeroValueDisposalCommand)):
                    raise AccountingError("Allocation zero-value replay requires FIFO or weighted-average policy")
                receipt, source_layer = zero_event
                dimensions = source_layer.inventory_dimensions
                if any(dimensions[key] != value for key, value in target.items()):
                    continue
                if receipt.posting_date > posting_date:
                    raise AccountingError("Selected lot has later movements; chronological costing is required")
                if receipt.receipt_id not in checked_zero_receipts:
                    command_quantity = sum((item.quantity for item in receipt.command.inventory_layers
                                            if item.inventory_dimensions == dimensions), Decimal(0))
                    if command_quantity > quantity or quantity <= 0:
                        raise AccountingError("Zero-value disposal cannot reduce a valued or exhausted specific lot")
                    command_cost = amount if command_quantity == quantity else (amount * command_quantity / quantity).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP)
                    if command_cost != 0:
                        raise AccountingError("Zero-value disposal cannot reduce a valued or exhausted specific lot: rounded command cost is positive")
                    checked_zero_receipts.add(receipt.receipt_id)
                if quantity < source_layer.quantity:
                    raise AccountingError("Zero-value disposal cannot reduce a valued or exhausted specific lot")
                expected_cost = amount if quantity == source_layer.quantity else (amount * source_layer.quantity / quantity).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP)
                if expected_cost != 0:
                    raise AccountingError("Zero-value disposal cannot reduce a valued or exhausted specific lot")
                quantity -= source_layer.quantity
                amount -= expected_cost
                evidence.append({"receipt_id": receipt.receipt_id, "entry_id": None, "line_id": None,
                                 "source": receipt.command.source, "source_version": receipt.command.source_version,
                                 "side": "credit", "quantity": format(source_layer.quantity, ".6f"),
                                 "amount_byn": "0.00", "zero_value_disposal": True})
                continue
            dimensions = line.dimensions or {}
            if any(not dimensions.get(key) for key in target):
                raise AccountingError("Inventory account contains movements without warehouse, SKU or lot; reconcile first")
            if any(dimensions[key] != value for key, value in target.items()):
                continue
            if entry.posting_date > posting_date:
                raise AccountingError("Selected lot has later movements; chronological costing is required")
            if finished_goods and line.side == "debit" and (entry.id, line.id) not in verified_output_lines and (entry.id, line.id) not in verified_value_lines:
                raise AccountingError("Finished-goods layer has no verified production output receipt")
            value_key = (entry.id, line.id)
            value_only = value_key in verified_value_lines
            if value_only and value_key in pool_value_origins:
                raise AccountingError("V3 pool value adjustments require FIFO or weighted-average costing")
            if value_only and (entry.operation not in {"inventory_late_cost", "production_output_cost_correction"}
                               or line.quantity is not None
                               or entry.operation == "inventory_late_cost" and line.side != "debit"
                               or quantity <= 0 or line.amount <= 0):
                raise AccountingError("Invalid verified inventory value adjustment")
            if line.category != "asset" or line.cash or (line.quantity is None and not value_only):
                raise AccountingError("Lot movement has no quantity or is not owned inventory")
            if line.currency != "BYN":
                raise AccountingError("Foreign-currency inventory requires a separate issue rule")
            if inventory_dimensions is None:
                inventory_dimensions = dimensions
            elif inventory_dimensions != dimensions:
                raise AccountingError("Mixed lot analytics require explicit inventory layers before costing")
            if value_only:
                adjusted = True
            elif line.side == "debit":
                if adjusted:
                    raise AccountingError("Acquisition after cost adjustment requires separate lot layers")
                if acquisition is None:
                    acquisition = (line.amount, line.quantity)
                elif acquisition[0] * line.quantity != line.amount * acquisition[1]:
                    raise AccountingError("Different acquisition costs require separate lot identification")
            sign = 1 if line.side == "debit" else -1
            if not value_only:
                quantity += sign * line.quantity
            amount += sign * line.amount
            if quantity < 0 or amount < 0 or (quantity == 0 and amount != 0):
                raise AccountingError("Lot history has an invalid quantity/value balance; reconcile first")
            evidence.append({"entry_id": entry.id, "line_id": line.id, "source": entry.source,
                             "source_version": entry.source_version, "side": line.side,
                             "quantity": None if value_only else format(line.quantity, ".6f"), "amount_byn": format(line.amount, ".2f")})
        return quantity, amount, inventory_dimensions, evidence


async def preview_issue(session, org_id, data, *, procurement=None, source_allocations=False, physical_origins=None):
    from modules.accounting.late_cost_receipts import verified_value_lines

    policy, rows, output_lines, finished_goods = await _inventory_rows(session, org_id, data)
    verified = await verified_value_lines(session, org_id, rows, procurement)
    from modules.accounting.zero_value_disposals import available_authenticated_zero_value_disposals

    receipts = await available_authenticated_zero_value_disposals(session, org_id, procurement=procurement)
    from modules.accounting.inventory_allocation_loader import (
        load_authenticated_inventory_dispositions,
    )

    allocations = await load_authenticated_inventory_dispositions(session, org_id, procurement=procurement,
                                                                  inventory_account=data.account)
    shipment_credits = await load_shipment_quantity_credits(session, org_id, data.account)
    weighted_zero_returns = ()
    if policy.inventory_method == "weighted_average":
        weighted_zero_returns = await load_weighted_zero_return_events(
            session, org_id, data.account, data.warehouse, data.sku, data.posting_date,
        )
    explicit = physical_origins is None and source_allocations and policy.inventory_method in {"fifo", "weighted_average"}
    cost = issue_result(policy, rows, org_id, data, verified_value_lines=verified,
                        verified_output_lines=output_lines, finished_goods=finished_goods,
                        zero_value_disposals=receipts, authenticated_dispositions=allocations,
                        include_source_identity=explicit or physical_origins is not None,
                        shipment_quantity_credits=shipment_credits, physical_origins=physical_origins,
                        weighted_zero_return_events=weighted_zero_returns)
    if explicit:
        cost["source_allocation_version"] = 1
    return cost


async def replay_issue_result(session, policy, rows, org_id, data, *, verified_value_lines=frozenset(),
                              verified_output_lines=frozenset(), finished_goods=False,
                              before_registration_token=None, procurement=None):
    """Internal-only replay using DB-authenticated entryless zero-value receipts.

    This deliberately is not wired into public preview routes until their
    correction and late-cost contracts can carry the registration cutoff.
    """
    from modules.accounting.onec_inventory_scope import valuation_rows
    from modules.accounting.zero_value_disposals import load_authenticated_zero_value_disposals

    rows = await valuation_rows(session, org_id, data.sku, rows, before_entry_id=before_registration_token)
    receipts = await load_authenticated_zero_value_disposals(
        session, org_id, before_registration_token=before_registration_token, procurement=procurement)
    shipment_credits = await load_shipment_quantity_credits(session, org_id, data.account)
    weighted_zero_returns = ()
    if policy.inventory_method == "weighted_average":
        weighted_zero_returns = await load_weighted_zero_return_events(
            session, org_id, data.account, data.warehouse, data.sku, data.posting_date,
            before_registration_token=before_registration_token,
        )
    return issue_result(policy, rows, org_id, data, verified_value_lines=verified_value_lines,
                        verified_output_lines=verified_output_lines, finished_goods=finished_goods,
                        zero_value_disposals=receipts, before_registration_token=before_registration_token,
                        shipment_quantity_credits=shipment_credits,
                        weighted_zero_return_events=weighted_zero_returns)


def issue_result(policy, rows, org_id, data, *, verified_value_lines=frozenset(),
                 verified_output_lines=frozenset(), finished_goods=False, zero_value_disposals=(),
                 authenticated_dispositions=(), before_registration_token=None, include_source_identity=False,
                 shipment_quantity_credits=(), physical_origins=None, weighted_zero_return_events=()):
    """Same calculation for live preview and verification of original history."""
    target = {"warehouse": data.warehouse, "sku": data.sku, "lot": data.lot}
    # Older internal reconstruction callers do not carry the policy method;
    # their historical contracts are the original specific-lot calculation.
    method = getattr(policy, "inventory_method", "specific")
    if authenticated_dispositions and method == "specific":
        raise AccountingError("Explicit source allocation replay requires FIFO or weighted-average policy")
    if include_source_identity and method not in {"fifo", "weighted_average"}:
        raise AccountingError("Explicit source allocation requires FIFO or weighted-average layer selection")
    if physical_origins is not None and (method != "weighted_average" or data.lot or not include_source_identity):
        raise AccountingError("Shipment cost requires a complete weighted-average inventory pool")
    with localcontext() as context:
        context.prec = 64
        inventory_layers = []
        if method == "specific":
            if not data.lot:
                raise AccountingError("Specific costing requires an explicit lot")
            quantity, amount, inventory_dimensions, evidence = _lot_balance(
                rows, target, data.posting_date, verified_value_lines=verified_value_lines,
                verified_output_lines=verified_output_lines, finished_goods=finished_goods,
                zero_value_disposals=zero_value_disposals, organization_id=org_id,
                before_registration_token=before_registration_token, inventory_account=data.account,
                shipment_quantity_credits=shipment_quantity_credits)
            if data.quantity > quantity:
                raise AccountingError("Insufficient book quantity in the selected lot")
            cost = amount if data.quantity == quantity else (amount * data.quantity / quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            inventory_layers = [_layer_payload({"lot": data.lot, "dimensions": inventory_dimensions}, data.quantity, cost)]
            method_target = target
        else:
            layers, evidence = _valuation_layers(rows, target, data.posting_date,
                                                 verified_value_lines=verified_value_lines,
                                                 verified_output_lines=verified_output_lines,
                                                 finished_goods=finished_goods, method=method,
                                                 zero_value_disposals=zero_value_disposals, organization_id=org_id,
                                                 authenticated_dispositions=authenticated_dispositions,
                                                 before_registration_token=before_registration_token,
                                                 inventory_account=data.account, shipment_quantity_credits=shipment_quantity_credits,
                                                 weighted_zero_return_events=weighted_zero_return_events)
            quantity = sum((layer["quantity"] for layer in layers), Decimal("0"))
            amount = sum((layer["amount"] for layer in layers), Decimal("0"))
            if not layers or data.quantity > quantity:
                raise AccountingError("Insufficient book quantity for the selected SKU")
            method_target = {"warehouse": data.warehouse, "sku": data.sku}
            if method not in {"fifo", "weighted_average"}:
                raise AccountingError("The selected inventory valuation method is not supported")
            if physical_origins is None:
                _, _, _, selected = _select_policy_layers(layers, data.quantity, method)
                if any(layer.get("return_admission_line_id") for layer, _, _ in selected):
                    raise AccountingError("Weighted zero-return source selection requires a separate posting rule")
            else:
                selected = _select_weighted_shipment_layers(layers, physical_origins, data.quantity, quantity, amount)
            inventory_layers = [_layer_payload(layer, take, layer_cost,
                                               include_source_identity=include_source_identity)
                                for layer, take, layer_cost in selected]
            cost = sum((Decimal(layer["amount_byn"]) for layer in inventory_layers), Decimal("0"))
            inventory_dimensions = method_target
        basis = {"organization_id": org_id, "request": data.model_dump(mode="json"), "evidence": evidence}
        basis["valuation_method"] = method
        basis["inventory_layers"] = inventory_layers
        if physical_origins is not None:
            basis["selection"] = "confirmed_shipment_origins"
        elif include_source_identity:
            basis["source_allocation_version"] = 1
        basis_digest = hashlib.sha256(json.dumps(basis, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        return {"organization_id": org_id, "policy_id": policy.id, "method": method, "basis_digest": basis_digest,
                "posting_date": data.posting_date, "account": data.account, "dimensions": method_target,
                "inventory_dimensions": inventory_dimensions,
                "book_quantity": format(quantity, ".6f"), "book_value_byn": format(amount, ".2f"),
                "issue_quantity": format(data.quantity, ".6f"), "issue_cost_byn": format(cost, ".2f"),
                "remaining_quantity": format(quantity - data.quantity, ".6f"),
                "remaining_value_byn": format(amount - cost, ".2f"), "inventory_layers": inventory_layers, "evidence": evidence,
                "status": "preview", "stock_reserved": False, "posted": False,
                "final_cost_certified": False, "normative_verified": policy.normative_verified}


def _select_weighted_shipment_layers(layers, physical_origins, quantity, pool_quantity, pool_amount):
    from modules.accounting.shipment_preview import shipment_cost_shares

    selected = []
    for layer in layers:
        key = _weighted_source_key(layer)
        if key in physical_origins:
            selected.append((layer, physical_origins[key]))
    if (len(selected) != len(physical_origins) or sum(taken for _, taken in selected) != quantity
            or any(taken <= 0 or taken > layer["quantity"] for layer, taken in selected)):
        raise AccountingError("Confirmed shipment quantities exceed or differ from the inventory origins")
    amount = (pool_amount * quantity / pool_quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    shares = shipment_cost_shares(int(amount * 100), [taken for _, taken in selected])
    return [(layer, taken, Decimal(cents) / 100) for (layer, taken), cents in zip(selected, shares, strict=True)]


async def available_lots(session, org_id, data, *, procurement=None):
    from modules.accounting.inventory_quantity_reporting import report_events
    from modules.accounting.late_cost_receipts import verified_value_lines
    from modules.accounting.quantity_expense_disposition import separate_return_freight_lines

    policy, rows, output_lines, finished_goods = await _inventory_rows(session, org_id, data, include_return_values=True)
    rows, return_value_lines = await separate_return_freight_lines(session, org_id, rows)
    verified = await verified_value_lines(session, org_id, rows, procurement)
    from modules.accounting.zero_value_disposals import available_authenticated_zero_value_disposals

    receipts = await available_authenticated_zero_value_disposals(session, org_id, procurement=procurement)
    from modules.accounting.inventory_allocation_loader import (
        load_authenticated_inventory_dispositions,
    )

    allocations = await load_authenticated_inventory_dispositions(session, org_id, procurement=procurement,
                                                                  inventory_account=data.account)
    shipment_credits = await load_shipment_quantity_credits(session, org_id, data.account)
    weighted_zero_returns = ()
    weighted_pool_layers = None
    if policy.inventory_method == "weighted_average":
        weighted_zero_returns = await load_weighted_zero_return_events(
            session, org_id, data.account, data.warehouse, data.sku, data.posting_date,
        )
        if weighted_zero_returns:
            weighted_pool_layers, _ = _valuation_layers(
                rows, {"warehouse": data.warehouse, "sku": data.sku, "lot": ""}, data.posting_date,
                verified_value_lines=verified, verified_output_lines=output_lines, finished_goods=finished_goods,
                method=policy.inventory_method, zero_value_disposals=receipts, organization_id=org_id,
                inventory_account=data.account, authenticated_dispositions=allocations,
                shipment_quantity_credits=shipment_credits, weighted_zero_return_events=weighted_zero_returns,
            )
    # Unproven incomplete analytics block costing even when a lot is selected.
    if any(any(not (line.dimensions or {}).get(key) for key in ("warehouse", "sku", "lot")) for _, line in rows):
        raise AccountingError("Inventory account contains movements without warehouse, SKU or lot; reconcile first")
    return_quantities = {}
    for event in await report_events(session, org_id, data.posting_date, account=data.account,
                                     warehouse=data.warehouse, sku=data.sku):
        if event["kind"] == "purchase_shipment":
            continue
        lot = event["dimensions"]["lot"]
        sign = 1 if event["side"] == "debit" else -1
        return_quantities[lot] = return_quantities.get(lot, Decimal(0)) + sign * event["quantity"]
    weighted_return_quantities = {}
    if weighted_zero_returns:
        for event in weighted_zero_returns:
            lot = event.dimensions["lot"]
            sign = 1 if event.side == "debit" else -1
            weighted_return_quantities[lot] = weighted_return_quantities.get(lot, Decimal(0)) + sign * event.quantity
        return_quantities.update(weighted_return_quantities)
    ledger_lots = {line.dimensions["lot"] for _, line in rows
                   if line.dimensions["warehouse"] == data.warehouse and line.dimensions["sku"] == data.sku}
    lots = sorted(lot for lot in ledger_lots | return_quantities.keys() if data.search.casefold() in lot.casefold())
    result = []
    for lot in lots[:100]:
        if lot in return_quantities:
            if lot in weighted_return_quantities and weighted_pool_layers is not None:
                lot_layers = [layer for layer in weighted_pool_layers if layer["dimensions"].get("lot") == lot]
                quantity = sum((layer["quantity"] for layer in lot_layers), Decimal(0))
                value = sum((layer["amount"] for layer in lot_layers), Decimal(0))
            else:
                quantity = return_quantities[lot]
                value = Decimal(0)
                for entry, line in return_value_lines:
                    if (entry.posting_date <= data.posting_date and
                            line.dimensions == {"warehouse": data.warehouse, "sku": data.sku, "lot": lot}):
                        delta = line.amount if line.side == "debit" else -line.amount
                        value += delta
                        if line.side == "credit" and line.quantity is not None:
                            quantity -= line.quantity
            if quantity < 0 or value < 0 or not quantity and value:
                raise AccountingError("Остаток возвратной партии не сходится с проведёнными движениями")
            if lot in weighted_return_quantities and quantity:
                reason = "Возврат включён в среднюю себестоимость; выбрать эту партию отдельно нельзя."
            else:
                reason = "Отгрузка этой возвратной партии оформляется из счёта." if quantity else "Партия списана полностью."
            result.append({
                "lot": lot, "book_quantity": format(quantity, ".6f"), "book_value_byn": format(value, ".2f"),
                "selectable": False,
                "reason": reason,
            })
            continue
        target = {"warehouse": data.warehouse, "sku": data.sku, "lot": lot}
        try:
            if policy.inventory_method == "specific":
                if allocations:
                    raise AccountingError("Explicit source allocation replay requires FIFO or weighted-average policy")
                quantity, amount, _, _ = _lot_balance(rows, target, data.posting_date, verified_value_lines=verified,
                                                       verified_output_lines=output_lines, finished_goods=finished_goods,
                                                       zero_value_disposals=receipts, organization_id=org_id,
                                                       inventory_account=data.account,
                                                       shipment_quantity_credits=shipment_credits)
            elif weighted_pool_layers is not None:
                layers = [layer for layer in weighted_pool_layers if layer["dimensions"].get("lot") == lot]
                quantity = sum((layer["quantity"] for layer in layers), Decimal("0"))
                amount = sum((layer["amount"] for layer in layers), Decimal("0"))
            else:
                layers, _ = _valuation_layers(rows, target, data.posting_date, verified_value_lines=verified,
                                               verified_output_lines=output_lines, finished_goods=finished_goods,
                                               zero_value_disposals=receipts, organization_id=org_id,
                                               method=policy.inventory_method, inventory_account=data.account,
                                               authenticated_dispositions=allocations,
                                               shipment_quantity_credits=shipment_credits,
                                               weighted_zero_return_events=weighted_zero_returns)
                quantity = sum((layer["quantity"] for layer in layers), Decimal("0"))
                amount = sum((layer["amount"] for layer in layers), Decimal("0"))
            verified_origins = [(entry.id, line.id) for entry, line in rows
                                if (entry.id, line.id) in output_lines
                                and (line.dimensions or {}) == target]
            zero_supported = policy.inventory_method == "specific" and len(verified_origins) == 1
            selectable = quantity > 0 and (amount > 0 or zero_supported)
            result.append({"lot": lot, "book_quantity": format(quantity, ".6f"),
                           "book_value_byn": format(amount, ".2f"),
                           "selectable": selectable,
                           "reason": None if selectable else "No supported positive quantity/value remaining"})
        except AccountingError as exc:
            result.append({"lot": lot, "book_quantity": None, "book_value_byn": None,
                           "selectable": False, "reason": str(exc)})
    return {"organization_id": org_id, "policy_id": policy.id, "posting_date": data.posting_date,
            "account": data.account, "warehouse": data.warehouse, "sku": data.sku,
            "lots": result, "has_more": len(lots) > 100, "stock_reserved": False,
            "final_cost_certified": False}
