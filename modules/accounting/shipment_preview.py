"""Whole-act read-only planner. Confirm requires a separate verified receipt gate."""

import hashlib
import json
from collections import defaultdict
from datetime import date
from decimal import Decimal, localcontext
from typing import Literal

from pydantic import Field
from sqlalchemy import select, text

from modules.accounting import sales, service
from modules.accounting.models import Entry, Line, Policy, SourceControl
from modules.accounting.schemas import (
    Code,
    Input,
    InventoryIssuePreviewInput,
    LineInput,
    Money,
    PostingInput,
    Quantity,
)
from modules.sales.models import DealDocument


class Allocation(Input):
    line_source: str = Field(min_length=1, max_length=200)
    account: Code
    lot: str = Field(min_length=1, max_length=200)
    quantity: Quantity
    expense_account: Code
    expense_dimensions: dict[str, str] = Field(default_factory=dict)


class CommercialLine(sales.SaleTerms):
    line_no: int = Field(gt=0, strict=True)


class ShipmentPlanInput(Input):
    expected_act_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    policy_id: int = Field(gt=0)
    document_date: date
    posting_date: date
    explanation: str = Field(min_length=1, max_length=700)
    recognition: Literal["sale_on_shipment"]
    recognition_basis: str = Field(min_length=1, max_length=200)
    unit_basis: str = Field(min_length=1, max_length=200)
    cost_allocation: Literal["cumulative_floor_last"]
    vat_rounding: Literal["commercial_line_half_up"]
    allocations: list[Allocation] = Field(min_length=1, max_length=10000)
    commercial_lines: list[CommercialLine] = Field(min_length=1, max_length=1000)


class FrozenCommercialLine(CommercialLine):
    vat_amount: Money


class FrozenShipmentPlan(ShipmentPlanInput):
    """Internal only. The ledger independently derives these amounts from stored sources."""

    vat_rounding: Literal["frozen_invoice_cumulative_gross_v1"]
    commercial_lines: list[FrozenCommercialLine] = Field(min_length=1, max_length=1000)


async def _verify_frozen_commercial(session, org_id, act_id, commercial):
    if session.bind.dialect.name != "postgresql":
        raise service.AccountingError("Frozen shipment posting requires PostgreSQL source verification")
    rows = (await session.execute(text("""
        SELECT line_no, net_byn, vat_byn, gross_byn, vat_rate
        FROM accounting.frozen_shipment_commercial(:organization_id, :act_id)
    """), {"organization_id": org_id, "act_id": act_id})).all()
    actual = {row.line_no: (row.net_byn, row.vat_byn, row.gross_byn, row.vat_rate) for row in rows}
    expected = {n: (row.net_amount, row.vat_amount, row.net_amount + row.vat_amount, row.vat_rate)
                for n, row in commercial.items()}
    if actual != expected:
        raise service.AccountingError("Shipment amounts differ from the exact amounts of the issued invoice")


class ShipmentBasisConfirm(Input):
    expected_basis_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class ShipmentConfirmInput(ShipmentPlanInput):
    expected_basis_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def shipment_cost_shares(cents: int, quantities: list[Decimal]) -> list[int]:
    """Split one rounded lot cost in the order of the physical allocation."""
    units = [int(quantity * 1_000_000) for quantity in quantities]
    total = sum(units)
    cumulative = assigned = 0
    shares = []
    for quantity in units:
        cumulative += quantity
        target = cents * cumulative // total
        shares.append(target - assigned)
        assigned = target
    return shares


def shipment_cost_groups(allocations: list[Allocation], shares: list[int]):
    """Group the physical shares by the exact expense account and dimensions."""
    groups = {}
    for allocation, share in zip(allocations, shares, strict=True):
        key = allocation.expense_account, canonical(allocation.expense_dimensions)
        group = groups.setdefault(key, {
            "cents": 0, "quantity": Decimal(0), "dimensions": allocation.expense_dimensions,
        })
        group["cents"] += share
        group["quantity"] += allocation.quantity
    return groups


async def prepare(session, org_id, receipt, data: ShipmentPlanInput, *, procurement=None, quantity_origins=None,
                  weighted_costs=None):
    """receipt must come from WMS act_result after source authorization, never HTTP JSON."""
    await service.lock_organization(session, org_id)
    snap = receipt["snapshot"]
    if receipt["digest"] != data.expected_act_digest or snap["organization_id"] != org_id:
        raise service.AccountingError("Physical shipment identity changed")
    currency = await session.scalar(select(DealDocument.snapshot_json["currency"].as_string()).where(
        DealDocument.id == snap["document_id"], DealDocument.kind == "invoice",
    ))
    if currency not in {None, "BYN"}:
        raise service.AccountingError("Для валютного счёта нужен отдельный расчёт отгрузки и зачёт аванса")
    linked_manual_sale = await session.scalar(select(Entry.id).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id,
        Entry.operation == "inventory_sale",
        ~Entry.source.startswith("wms:physical-shipment:"),
        Line.dimensions["settlement_document"].as_string() == f"sales:document:{snap['document_id']}",
    ).limit(1))
    if linked_manual_sale is not None:
        raise service.AccountingError("Invoice has a manual sale posting; reconcile it before shipment posting")
    source = f"wms:physical-shipment:{org_id}:{receipt['source_key']}"
    control = await session.scalar(
        select(SourceControl).where(
            SourceControl.organization_id == org_id,
            SourceControl.source == source,
        )
    )
    operation_date = date.fromisoformat(snap["operation_date"])
    if (
        control is None
        or control.version != 1
        or control.entry_id is not None
        or control.month != operation_date.strftime("%Y-%m")
    ):
        raise service.AccountingError("A matching pending whole-act source is required")
    if data.posting_date.strftime("%Y-%m") != control.month:
        raise service.AccountingError(
            "Cross-period shipment posting requires a separate correction rule"
        )
    physical = {row["source"]: row for row in snap["lines"]}
    if len(physical) != len(snap["lines"]) or not physical:
        raise service.AccountingError("Physical shipment has duplicate or missing lines")
    commercial = {row.line_no: row for row in data.commercial_lines}
    if len(commercial) != len(data.commercial_lines) or set(commercial) != {
        r["line_no"] for r in physical.values()
    }:
        raise service.AccountingError(
            "Commercial treatment must cover every invoice line exactly once"
        )
    frozen = isinstance(data, FrozenShipmentPlan)
    if weighted_costs is not None and (not frozen or quantity_origins):
        raise service.AccountingError("Weighted-average shipment preview requires verified source amounts")
    if frozen:
        await _verify_frozen_commercial(session, org_id, receipt["act_id"], commercial)
    allocations = sorted(data.allocations, key=lambda row: canonical(row.model_dump(mode="json")))
    if len(
        {canonical(row.model_dump(mode="json", exclude={"quantity"})) for row in allocations}
    ) != len(allocations):
        raise service.AccountingError("Duplicate lot allocation")
    buckets = defaultdict(list)
    by_source = defaultdict(Decimal)
    effective_accounts = await service.accounts_on(session, org_id, data.posting_date)
    with localcontext() as context:
        context.prec = 64
        for allocation in allocations:
            # Validate all mappings, including shares that later round to zero.
            # This schema object is not included in any posting.
            expense_line = LineInput(
                account=allocation.expense_account,
                side="debit",
                amount="0.00",
                dimensions=allocation.expense_dimensions,
            )
            expense = effective_accounts.get(allocation.expense_account)
            if (
                expense is None
                or expense.category != "expense"
                or expense.cash
                or expense.quantity_tracking
            ):
                raise service.AccountingError(
                    "Every shipment cost allocation requires an effective expense account"
                )
            if set(expense.required_dimensions) - expense_line.dimensions.keys():
                raise service.AccountingError(
                    "Shipment cost allocation is missing required analytics"
                )
            row = physical.get(allocation.line_source)
            if row is None:
                raise service.AccountingError("Allocation references a foreign physical line")
            owned_goods = sales.belongs(allocation.account, "41")
            if not owned_goods and sales.belongs(allocation.account, "43"):
                from modules.accounting.production_output_inventory import is_finished_goods_account

                policy = await session.scalar(select(Policy).where(
                    Policy.organization_id == org_id, Policy.effective_from <= data.posting_date,
                ).order_by(Policy.effective_from.desc()).limit(1))
                owned_goods = (policy is not None and policy.id == data.policy_id
                               and is_finished_goods_account(policy, allocation.account))
            if not owned_goods or not sales.belongs(
                allocation.expense_account, "90.4"
            ):
                raise service.AccountingError("Shipment sale requires goods 41 or exact policy finished goods 43 and cost 90.4")
            by_source[allocation.line_source] += allocation.quantity
            buckets[(allocation.account, row["warehouse"], row["sku_code"], allocation.lot)].append(
                allocation
            )
        if set(by_source) != set(physical) or any(
            by_source[key] != Decimal(row["qty"]) for key, row in physical.items()
        ):
            raise service.AccountingError(
                "Lot allocations must exactly cover every physical quantity"
            )
        if weighted_costs is not None and weighted_costs.keys() != buckets.keys():
            raise service.AccountingError("Weighted-average shipment preview differs from the accepted lots")
        blocks, costs, mapping = [], [], []
        for (account, warehouse, sku, lot), items in sorted(buckets.items()):
            quantity = sum((a.quantity for a in items), Decimal(0))
            if frozen:
                warehouse_quantity = quantity.quantize(Decimal("0.01"))
                if warehouse_quantity == quantity:
                    # A distribution can carry more decimal places than the confirmed WMS lot.
                    quantity = warehouse_quantity
            from modules.accounting.shipment_source_cost import (
                physical_lot_cost,
                quantity_return_shipment_cost,
            )

            proof = (quantity_origins or {}).get((account, warehouse, sku, lot))
            returned = proof is not None and proof.get("kind") == "quantity_customer_return"
            if weighted_costs is not None:
                cost = weighted_costs[(account, warehouse, sku, lot)]
                dimensions = cost["inventory_dimensions"]
                if (Decimal(cost["issue_quantity"]) != quantity or cost["policy_id"] != data.policy_id
                        or (dimensions.get("warehouse"), dimensions.get("sku"), dimensions.get("lot"))
                        != (warehouse, sku, lot)):
                    raise service.AccountingError("Weighted-average shipment lot quantities or analytics differ")
            elif returned:
                cost = await quantity_return_shipment_cost(session, org_id, receipt["act_id"],
                                                           proof["admission_line_id"], quantity)
                if (cost is None or cost["return_quantity_origin"] != proof or cost["account"] != account
                        or cost["inventory_dimensions"] != {"warehouse": warehouse, "sku": sku, "lot": lot}
                        or cost["policy_id"] != data.policy_id or cost["posting_date"] != data.posting_date.isoformat()):
                    raise service.AccountingError("Shipment return lot evidence has changed")
            else:
                cost = await physical_lot_cost(
                    session,
                    org_id,
                    InventoryIssuePreviewInput(
                        policy_id=data.policy_id,
                        posting_date=data.posting_date,
                        account=account,
                        warehouse=warehouse,
                        sku=sku,
                        lot=lot,
                        quantity=quantity,
                    ),
                    procurement=procurement,
                    allow_fifo=True,
                )
            cents = int(Decimal(cost["issue_cost_byn"]) * 100)
            if cents < 0 or (cents == 0 and (not frozen or proof is None)):
                raise service.AccountingError(
                    "Zero-cost shipment bucket requires a separate accounting rule"
                )
            shares = shipment_cost_shares(cents, [item.quantity for item in items])
            for allocation, share in zip(items, shares, strict=True):
                mapping.append(
                    {
                        **allocation.model_dump(mode="json"),
                        "cost_byn": format(Decimal(share) / 100, ".2f"),
                    }
                )
            if not cents:
                if not returned:
                    cost["quantity_origin"] = proof
                costs.append(cost)
                continue
            groups = shipment_cost_groups(items, shares)
            positive = [(key, group) for key, group in sorted(groups.items()) if group["cents"]]
            zero_quantity = sum(
                (group["quantity"] for group in groups.values() if not group["cents"]), Decimal(0)
            )
            # All physical quantities leave the same book bucket. Zero-cent
            # analytical shares stay in the manifest; no zero-money line is posted.
            positive[0][1]["quantity"] += zero_quantity
            for (expense, _), group in positive:
                value = Decimal(group["cents"]) / 100
                blocks.append(
                    [
                        LineInput(
                            account=expense,
                            side="debit",
                            amount=value,
                            dimensions=group["dimensions"],
                        ),
                        LineInput(
                            account=account,
                            side="credit",
                            amount=value,
                            quantity=group["quantity"],
                            dimensions=cost["inventory_dimensions"],
                        ),
                    ]
                )
            costs.append(cost)
        net, vat_total, gross_total = Decimal(0), Decimal(0), Decimal(0)
        commercial_evidence = []
        for line_no, row in sorted(commercial.items()):
            if (
                row.buyer_dimensions.get("settlement_document")
                != f"sales:document:{snap['document_id']}"
            ):
                raise service.AccountingError(
                    "Buyer settlement must reference the exact shipment invoice"
                )
            lines, vat, gross = sales.commercial_lines(row, frozen_vat=row.vat_amount if frozen else None)
            if lines:
                blocks.append(lines)
            net += row.net_amount
            vat_total += vat
            gross_total += gross
            commercial_evidence.append(
                {
                    "line_no": line_no,
                    "net_byn": format(row.net_amount, ".2f"),
                    "vat_byn": format(vat, ".2f"),
                    "gross_byn": format(gross, ".2f"),
                }
            )
        pages, page = [], []
        for block in blocks:
            if len(page) + len(block) > 1000:
                pages.append(page)
                page = []
            page.extend(block)
        if page:
            pages.append(page)
        basis = {
            "act_digest": receipt["digest"],
            "inputs": data.model_dump(mode="json"),
            "costs": costs,
            "mapping": mapping,
            "commercial": commercial_evidence,
        }
        # Dates in cost evidence are serialized explicitly; amounts remain strings.
        basis_text = json.dumps(
            basis, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":")
        )
        digest = hashlib.sha256(basis_text.encode()).hexdigest()
        postings = []
        roles = {allocation.expense_account: "expense" for allocation in allocations}
        for row in commercial.values():
            roles.update(
                {
                    row.buyer_account: "asset",
                    row.revenue_account: "income",
                    row.vat_revenue_account: "income",
                    row.vat_payable_account: "liability",
                }
            )
        for index, lines in enumerate(pages):
            posting = PostingInput(
                source=source if index == 0 else f"{source}:part:{index + 1}",
                source_version=1,
                operation="inventory_sale",
                document_date=data.document_date,
                operation_date=operation_date,
                posting_date=data.posting_date,
                policy_id=data.policy_id,
                rule_version=f"shipment-sale-v1:{digest}",
                explanation=data.explanation,
                lines=lines,
            )
            accounts, _ = await service.validate_posting(
                session, org_id, posting, inventory_sale=True
            )
            for line in lines:
                account = accounts[line.account]
                if line.quantity is not None:
                    if account.category != "asset" or account.cash or not account.quantity_tracking:
                        raise service.AccountingError(
                            "Shipment inventory account must track owned quantities"
                        )
                elif (
                    account.category != roles[line.account]
                    or account.cash
                    or account.quantity_tracking
                ):
                    raise service.AccountingError(
                        "Shipment commercial/cost account has an incompatible role"
                    )
            postings.append(
                {"posting": posting.model_dump(mode="json"), "digest": service.digest(posting)}
            )
        return {
            "organization_id": org_id,
            "source": source,
            "basis_digest": digest,
            "mapping": mapping,
            "costs": costs,
            "commercial": commercial_evidence,
            "postings": postings,
            "net_byn": format(net, ".2f"),
            "vat_byn": format(vat_total, ".2f"),
            "gross_byn": format(gross_total, ".2f"),
            "status": "preview",
            "posted": False,
            "confirmation_available": weighted_costs is None,
            "statutory_certified": False,
            "vat_treatment_verified": False,
        }
