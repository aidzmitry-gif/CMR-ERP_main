"""Confirm a reviewed foreign shipment in the same whole-act ledger register."""

from collections import defaultdict
from decimal import Decimal

from sqlalchemy import func, or_, select

from modules.accounting import fx_shipment_posting, service, shipment_commands, shipment_preview
from modules.accounting.models import Entry, ShipmentAccountingReceipt, SourceControl
from modules.accounting.schemas import PostingInput
from modules.accounting.shipment_source_valuation import _text, _units


def _cost_mapping(book, expense):
    rows = []
    for lot in book["lots"]:
        by_source = defaultdict(Decimal)
        for raw in lot["allocations"]:
            by_source[raw["line_source"]] += Decimal(raw["qty"])
        inputs = [{
            "line_source": line_source, "lot": lot["lot"], "account": lot["account"],
            "quantity": format(qty, ".2f"), "expense_account": expense, "expense_dimensions": {},
        } for line_source, qty in by_source.items()]
        cents = _units(lot["cost_byn"])
        total = _units(lot["quantity"])
        cumulative = assigned = 0
        for row in sorted(inputs, key=shipment_preview.canonical):
            cumulative += _units(row["quantity"])
            target = cents * cumulative // total
            rows.append({**row, "cost_byn": _text(target - assigned)})
            assigned = target
    return rows


async def confirm(session, org_id, receipt, expected, actor, services):
    if session.bind.dialect.name != "postgresql":
        raise service.AccountingError("Валютное проведение требует PostgreSQL")
    await service.lock_organization(session, org_id)
    source = f"wms:physical-shipment:{org_id}:{receipt['source_key']}"
    saved = await session.scalar(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == org_id, ShipmentAccountingReceipt.source == source,
    ))
    if saved is not None:
        if (saved.act_digest != receipt["digest"] or (expected is not None and saved.basis_digest != expected)
                or saved.command.get("format") != "fx-shipment-v1"):
            raise service.AccountingError("Акт уже проведён на другом основании")
        return await shipment_commands.verify_saved(session, saved)

    review = await fx_shipment_posting.prepare(
        session, org_id, receipt, services, explain_blocks=expected is not None,
    )
    if expected is not None and review["basis_digest"] != expected:
        raise service.AccountingError("Основание отгрузки изменилось. Повторите расчёт")
    if not review["confirmation_available"]:
        raise service.AccountingError("Для валютного округления требуется проверка отражения в отчётах")
    control = await session.scalar(select(SourceControl).where(
        SourceControl.organization_id == org_id, SourceControl.source == source, SourceControl.version == 1,
    ))
    if control is None or control.entry_id is not None or await session.scalar(select(Entry.id).where(
        Entry.organization_id == org_id,
        or_(Entry.source == source, func.substr(Entry.source, 1, len(source + ":part:")) == source + ":part:"),
    ).limit(1)) is not None:
        raise service.AccountingError("Сверьте источник и существующие строки отгрузки")

    expected = review["basis_digest"]
    value = review["valuation"]
    expense = next(row["account"] for row in review["draft_lines"] if row["role"] == "cost_of_sales")
    cost = review["inventory_cost"]
    mapping = _cost_mapping(cost, expense)
    basis = {key: item for key, item in review.items()
             if key not in {"basis_digest", "posted", "confirmation_available"}}
    command = {
        "format": "fx-shipment-v1", "expected_act_digest": receipt["digest"],
        "policy_id": value["policy_id"], "posting_date": value["operation_date"],
        "recognition": "sale_on_shipment", "cost_allocation": "cumulative_floor_last",
        "vat_rounding": "frozen_invoice_cumulative_gross_v1",
        "allocations": [{key: item for key, item in row.items() if key != "cost_byn"} for row in mapping],
    }
    pages = []
    for page in review["journal_pages"]:
        entry = await service.post(
            session, org_id, PostingInput(**page["posting"]), actor, services.event_bus,
            inventory_sale=True, foreign_shipment=True,
        )
        pages.append({**page, "entry_id": entry.id})
    saved = ShipmentAccountingReceipt(
        organization_id=org_id, source=source, act_digest=receipt["digest"], actor=actor,
        command=command, basis_digest=expected, anchor_entry_id=pages[0]["entry_id"],
        snapshot={
            "act": {key: item for key, item in receipt.items() if key != "execution_mode"},
            "fx_basis": basis, "pages": pages, "mapping": mapping,
            "costs": [bucket["valuation"] for bucket in cost["lots"]],
            "commercial": [{key: row[key] for key in ("line_no", "net_byn", "vat_byn", "gross_byn")}
                           for row in value["lines"]],
        },
    )
    session.add(saved)
    await session.flush()
    control.entry_id = saved.anchor_entry_id
    service.audit(session, org_id, actor, "shipment_posted", {
        "source": source, "basis_digest": expected, "entry_ids": [page["entry_id"] for page in pages],
    })
    await session.flush()
    return saved
