"""Post trusted physical shipments in the outbox transaction, using saved sources."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import exists, func, literal, or_, select, text
from sqlalchemy.orm import aliased

from core.domain.models import OutboxEvent
from core.services import nbrb
from modules.accounting import (
    automatic_shipments,
    service,
    shipment_commands,
    shipment_preview,
    shipment_source_cost,
    shipment_source_valuation,
)
from modules.accounting.models import Audit, Entry, Policy, ShipmentAccountingReceipt, SourceControl

EVENT_TYPE = "wms.invoice.physical_shipped"
ACTOR = "system:shipment-auto"
RETRY_EVENT = "accounting.shipment.retry"
PACKAGE_EVENT = "sales.package.prepared"
ENTRY_EVENT = "accounting.entry.posted"
QUOTE_HOLD = "official_rate_missing"
SOURCE_EVIDENCE_HOLD = "shipment_evidence_unverified"
ACCOUNTS_HOLD = "shipment_accounts_unavailable"
DEPENDENCY_EVENTS = (PACKAGE_EVENT, ENTRY_EVENT, nbrb.QUOTE_AVAILABLE)


class ShipmentHeld(ValueError):
    def __init__(self, code, **links):
        super().__init__(code)
        self.links = links


async def require_lot_predecessors_posted(session, org_id, receipt, allocations, wms):
    previous = await wms.accounting_shipment_lot_predecessors(session, org_id, receipt, allocations)
    await require_predecessors_posted(session, org_id, previous)


async def require_predecessors_posted(session, org_id, previous):
    if not previous:
        return
    expected = [(f"wms:physical-shipment:{org_id}:{act['source_key']}", act) for act in previous]
    rows = (await session.execute(select(ShipmentAccountingReceipt.source, ShipmentAccountingReceipt.act_digest)
        .join(SourceControl, (SourceControl.organization_id == org_id)
              & (SourceControl.source == ShipmentAccountingReceipt.source)
              & (SourceControl.version == 1)
              & (SourceControl.entry_id == ShipmentAccountingReceipt.anchor_entry_id))
        .where(ShipmentAccountingReceipt.organization_id == org_id,
               ShipmentAccountingReceipt.source.in_([source for source, _ in expected])))).all()
    posted = dict(rows)
    for source, act in expected:
        if posted.get(source) != act["digest"]:
            raise ShipmentHeld("earlier_shipment_pending", predecessor_source=source, predecessor_act_id=act["act_id"])


def command_from_sources(receipt, invoice, value, cost, policy, settings):
    transaction = invoice["transaction_basis"]
    snap = receipt["snapshot"]
    allocation_totals = defaultdict(Decimal)
    for lot in cost["lots"]:
        for row in lot["allocations"]:
            allocation_totals[row["line_source"], lot["account"], lot["lot"]] += Decimal(row["qty"])
    buyer = {"counterparty": transaction["buyer_name"], "counterparty_id": str(transaction["buyer_id"]),
             "contract": transaction["contract_number"], "contract_id": str(transaction["contract_id"]),
             "contract_version": str(transaction["contract_version"]), "contract_source": "sales",
             "contract_title": "Договор продажи", "settlement_document": f"sales:document:{invoice['document_id']}"}
    if transaction.get("buyer_unp"):
        buyer["counterparty_unp"] = transaction["buyer_unp"]
    sales_accounts = settings.commercial_accounts()
    invoice_lines = {row["line_no"]: row for row in invoice["lines"]}
    return shipment_preview.FrozenShipmentPlan.model_validate({
        "expected_act_digest": receipt["digest"], "policy_id": policy.id,
        "document_date": snap["operation_date"], "posting_date": snap["operation_date"],
        "explanation": f"Признание реализации по складскому акту № {receipt['act_id']}",
        "recognition": "sale_on_shipment", "recognition_basis": f"sales:package:{transaction['package_id']}",
        "unit_basis": "Количество из подтверждённого складского акта",
        "cost_allocation": "cumulative_floor_last", "vat_rounding": "frozen_invoice_cumulative_gross_v1",
        "allocations": [{"line_source": src, "account": account, "lot": lot, "quantity": format(qty, ".2f"),
                         "expense_account": settings.expense_account}
                        for (src, account, lot), qty in sorted(allocation_totals.items())],
        "commercial_lines": [{"line_no": row["line_no"], "net_amount": row["net"], "vat_amount": row["tax"],
                              "vat_rate": invoice_lines[row["line_no"]]["vat_rate"], "vat_basis": "Выпущенный счёт",
                              "buyer_dimensions": buyer, **sales_accounts} for row in value["lines"]],
    })


def _weighted_lot_costs(cost):
    return {(lot["account"], lot["warehouse"], lot["sku_code"], lot["lot"]): lot["valuation"] for lot in cost["lots"]}


async def prepare_weighted_preview(session, org_id, receipt, invoice, value, cost):
    on = date.fromisoformat(receipt["snapshot"]["operation_date"])
    policy, settings = await automatic_shipments.effective_settings(session, org_id, on)
    if policy.id != cost["policy_id"] or policy.inventory_method != "weighted_average":
        raise service.AccountingError("Изменилась учётная политика отгрузки.")
    command = command_from_sources(receipt, invoice, value, cost, policy, settings)
    return await shipment_preview.prepare(session, org_id, receipt, command, weighted_costs=_weighted_lot_costs(cost))


async def _post(session, org_id, receipt, services, applicable_policy, *, allow_quantity_credits=None,
                allow_quantity_return_credits=False):
    snap = receipt["snapshot"]
    invoice = await services.sales_source.invoice_shipment_valuation_source(
        session, snap["document_id"], organization_id=org_id,
        expected_version=snap["document_version"], expected_content_sha256=snap["content_sha256"],
    )
    if not invoice["collectible"] or invoice["currency"] not in {"BYN", "USD", "EUR"}:
        raise ShipmentHeld("invoice_not_eligible")
    transaction = invoice["transaction_basis"]
    if transaction["status"] != "verified":
        raise ShipmentHeld(transaction["code"])
    if invoice["currency"] != "BYN":
        if allow_quantity_return_credits:
            raise ShipmentHeld("quantity_return_byn_required")
        from modules.accounting.fx_shipment_commands import confirm

        return await confirm(session, org_id, receipt, None, ACTOR, services)
    facts = await services.wms_reservations.accounting_shipment_valuation_facts(session, org_id, receipt)
    if applicable_policy.inventory_method != "weighted_average":
        await require_lot_predecessors_posted(session, org_id, receipt, facts["allocations"], services.wms_reservations)
    value = shipment_source_valuation.calculate(invoice, snap["lines"], facts["previous_lines"])
    procurement = getattr(services, "procurement_source", None)
    cost = await shipment_source_cost.calculate(session, org_id, receipt, facts["allocations"], procurement,
                                               allow_fifo=True, allow_quantity_credits=allow_quantity_credits,
                                               allow_quantity_return_credits=allow_quantity_return_credits,
                                               weighted_average="post")
    policy, settings = await automatic_shipments.effective_settings(session, org_id, date.fromisoformat(snap["operation_date"]))
    if cost["policy_id"] != policy.id or policy.id != applicable_policy.id:
        raise ShipmentHeld("accounting_policy_changed")
    command = command_from_sources(receipt, invoice, value, cost, policy, settings)
    quantity_origins = {
        (lot["account"], lot["warehouse"], lot["sku_code"], lot["lot"]): proof
        for lot in cost["lots"] if (proof := lot.get("quantity_origin") or lot.get("return_quantity_origin"))
    }
    weighted_inputs = {"weighted_costs": _weighted_lot_costs(cost)} if cost.get("method") == "weighted_average" else {}
    plan = await shipment_preview.prepare(
        session, org_id, receipt, command, procurement=procurement, quantity_origins=quantity_origins, **weighted_inputs,
    )
    if sorted(x["basis_digest"] for x in cost["lots"]) != sorted(x["basis_digest"] for x in plan["costs"]):
        raise ShipmentHeld("lot_cost_changed")
    return await shipment_commands.confirm(session, org_id, receipt, command, plan["basis_digest"],
        ACTOR, services.event_bus, procurement=procurement, quantity_origins=quantity_origins, **weighted_inputs)


async def post_at_confirmed_issue(session, organization_id, receipt, services, *, quantity_return=False):
    """For the confirmed-waybill workflow, let the caller commit stock and ledger together."""
    await service.lock_organization(session, organization_id)
    on = date.fromisoformat(receipt["snapshot"]["operation_date"])
    policy = await session.scalar(select(Policy).where(
        Policy.organization_id == organization_id, Policy.effective_from <= on,
    ).order_by(Policy.effective_from.desc()).limit(1))
    if policy is None or (policy.document_posting or {}).get("auto_post_shipments") is not True:
        if quantity_return:
            raise HTTPException(409, {"code": "shipment_posting_blocked", "reason": "automatic_posting_required"})
        return
    try:
        posting_options = {"allow_quantity_return_credits": True} if quantity_return else {}
        saved = await _post(session, organization_id, receipt, services, policy, **posting_options)
    except (ShipmentHeld, shipment_source_cost.CostBasisBlocked) as exc:
        raise HTTPException(409, {"code": "shipment_posting_blocked", "reason": str(exc)}) from exc
    except HTTPException as exc:
        if exc.status_code >= 500:
            raise
        raise HTTPException(409, {"code": "shipment_posting_blocked", "reason": "accounting_basis_unverified"}) from exc
    except ValueError as exc:
        raise HTTPException(409, {"code": "shipment_posting_blocked", "reason": "accounting_basis_unverified"}) from exc
    service.audit(session, organization_id, ACTOR, "shipment_auto_posted", {
        "source": saved.source, "entry_id": saved.anchor_entry_id,
        "shipment_actor": receipt["snapshot"]["actor"], "trigger": "confirmed_waybill_issue",
    })


async def _queued_event(payload, ctx, event_types):
    if ctx is None or type(ctx.event_id) is not int or ctx.session.get_bind().dialect.name != "postgresql":
        return None
    event = await ctx.session.get(OutboxEvent, ctx.event_id)
    if (event is None or event.processed_at is not None or event.event_type not in event_types
            or event.version != 1 or event.payload != payload or not isinstance(payload, dict)):
        return None
    return event


async def automation_for_closing(session, org_id, source_key, *, sales_source=None):
    """Read the live automatic job or a verified dependency of this exact act."""
    if session.get_bind().dialect.name != "postgresql":
        return None

    from modules.wms.invoice_shipments import PhysicalShipmentAct

    act = (await session.execute(select(
        PhysicalShipmentAct.id, PhysicalShipmentAct.document_id,
        PhysicalShipmentAct.digest, PhysicalShipmentAct.operation_date,
        PhysicalShipmentAct.document_version, PhysicalShipmentAct.content_sha256,
    ).where(PhysicalShipmentAct.organization_id == org_id,
            PhysicalShipmentAct.source_key == source_key))).one_or_none()
    if act is None:
        return None
    automatic = await session.scalar(select(Policy.document_posting["auto_post_shipments"].as_boolean()).where(
        Policy.organization_id == org_id, Policy.effective_from <= act.operation_date,
    ).order_by(Policy.effective_from.desc()).limit(1))
    if automatic is not True:
        return None

    origin = select(OutboxEvent.id).where(
        OutboxEvent.event_type == EVENT_TYPE, OutboxEvent.version == 1,
        OutboxEvent.payload["organization_id"].as_integer() == org_id,
        OutboxEvent.payload["act_id"].as_integer() == act.id,
        OutboxEvent.payload["document_id"].as_integer() == act.document_id,
        OutboxEvent.payload["source_key"].as_string() == source_key,
        OutboxEvent.payload["digest"].as_string() == act.digest,
    )
    if await session.scalar(origin.where(OutboxEvent.processed_at.is_(None)).limit(1)) is not None:
        return {"state": "queued"}

    hold = (await session.execute(select(Audit.id, Audit.detail).where(
        Audit.organization_id == org_id, Audit.actor == ACTOR, Audit.action == "shipment_auto_held",
        Audit.detail["source"].as_string() == f"wms:physical-shipment:{org_id}:{source_key}",
        Audit.detail["origin_event_id"].as_integer().in_(origin.where(OutboxEvent.processed_at.is_not(None))),
    ).order_by(Audit.id.desc()).limit(1))).one_or_none()
    if hold is None:
        return None
    dependency = aliased(OutboxEvent)
    retry = select(OutboxEvent.id).join(
        dependency, dependency.id == OutboxEvent.payload["dependency_event_id"].as_integer(),
    ).where(
        OutboxEvent.event_type == RETRY_EVENT, OutboxEvent.version == 1,
        OutboxEvent.processed_at.is_(None), OutboxEvent.payload["hold_id"].as_integer() == hold.id,
        dependency.version == 1, dependency.event_type.in_(DEPENDENCY_EVENTS),
        dependency.processed_at.is_not(None),
    ).limit(1)
    if await session.scalar(retry) is not None:
        return {"state": "queued"}

    if (sales_source is not None and hold.detail.get("code") == "missing_package"
            and hold.detail.get("document_id") == act.document_id):
        return await _package_automation_for_closing(session, org_id, act, sales_source)

    currency = hold.detail.get("currency")
    rate_date = act.operation_date.isoformat()
    if (hold.detail.get("code") != QUOTE_HOLD or currency not in ("USD", "EUR")
            or hold.detail.get("rate_date") != rate_date):
        return None
    try:
        quote = await nbrb.cached_quote(session, currency, act.operation_date)
    except nbrb.RateUnavailable:
        return None
    if quote is None:
        return {"state": "awaiting_quote", "currency": currency, "rate_date": act.operation_date}
    pending_quote = select(OutboxEvent.id).where(
        OutboxEvent.event_type == nbrb.QUOTE_AVAILABLE, OutboxEvent.version == 1,
        OutboxEvent.processed_at.is_(None),
        OutboxEvent.payload["currency"].as_string() == currency,
        OutboxEvent.payload["rate_date"].as_string() == rate_date,
        OutboxEvent.payload["audit_id"].as_string() == str(quote["audit_id"]),
    ).limit(1)
    return {"state": "queued"} if await session.scalar(pending_quote) is not None else None


async def _package_automation_for_closing(session, org_id, act, sales_source):
    try:
        invoice = await sales_source.invoice_shipment_valuation_source(
            session, act.document_id, organization_id=org_id,
            expected_version=act.document_version, expected_content_sha256=act.content_sha256, read_only=True,
        )
    except (ValueError, HTTPException):
        return None
    if not invoice["collectible"]:
        return None
    basis = invoice["transaction_basis"]
    number = invoice["number"]
    if basis.get("code") == "missing_package" and isinstance(number, str) and number.strip():
        return {"state": "awaiting_sales_package", "invoice_number": number}
    if basis["status"] != "verified":
        return None
    pending = select(OutboxEvent.id).where(
        OutboxEvent.event_type == PACKAGE_EVENT, OutboxEvent.version == 1,
        OutboxEvent.processed_at.is_(None),
        OutboxEvent.payload["invoice_id"].as_integer() == act.document_id,
        OutboxEvent.payload["invoice_sha256"].as_string() == act.content_sha256,
        OutboxEvent.payload["deal_id"].as_integer() == invoice["deal_id"],
        OutboxEvent.payload["package_id"].as_integer() == basis["package_id"],
        OutboxEvent.payload["content_sha256"].as_string() == basis["package_sha256"],
        OutboxEvent.payload["contract_id"].as_integer() == basis["contract_id"],
        OutboxEvent.payload["contract_sha256"].as_string() == basis["contract_sha256"],
    ).limit(1)
    return {"state": "queued"} if await session.scalar(pending) is not None else None


async def on_shipped(payload, ctx):
    """No financial effect without a real producer event and explicit policy opt-in."""
    event = await _queued_event(payload, ctx, {EVENT_TYPE})
    if event is not None:
        await _process_shipment(ctx.session, ctx.services, event, event.id)


async def _process_shipment(session, services, origin, attempt_id):
    from modules.accounting.fx_shipment_valuation import ShipmentRatePending

    payload = origin.payload
    org_id, act_id, document, key = (payload.get(name) for name in ("organization_id", "act_id", "document_id", "source_key"))
    if any(type(x) is not int or not 0 < x <= 2147483647 for x in (org_id, act_id, document)):
        return
    try:
        if str(UUID(key)) != key:
            return
    except (ValueError, TypeError, AttributeError):
        return
    if not await session.scalar(text("""
        SELECT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON p.pronamespace=n.oid
        WHERE n.nspname='accounting' AND p.proname IN ('validate_shipment_receipt','validate_legacy_shipment_receipt')
          AND position('frozen_invoice_cumulative_gross_v1' in p.prosrc)>0)
    """)):
        return
    # Ignore legacy books without an opt-in before loading WMS originals.
    opted_in = await session.scalar(select(Policy.id).where(
        Policy.organization_id == org_id, Policy.document_posting["auto_post_shipments"].as_boolean().is_(True),
    ).limit(1))
    if opted_in is None:
        return
    await service.lock_organization(session, org_id)
    wms = getattr(services, "wms_reservations", None)
    sales = getattr(services, "sales_source", None)
    if wms is None or sales is None:
        raise service.AccountingError("Shipment source services unavailable")
    source = f"wms:physical-shipment:{org_id}:{key}"
    replay = await session.scalar(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == org_id, ShipmentAccountingReceipt.source == source,
    ))
    if replay is not None:
        await shipment_commands.verify_saved(session, replay)
        return
    try:
        result = await wms.accounting_shipment_source(session, org_id, key, sales)
    except HTTPException:
        result = None
    receipt = (result or {}).get("receipt")
    if (not receipt or receipt["act_id"] != act_id or receipt["snapshot"]["document_id"] != document
            or receipt["digest"] != payload.get("digest")):
        service.audit(session, org_id, ACTOR, "shipment_auto_held", {"source": source, "event_id": attempt_id, "origin_event_id": origin.id,
                      "code": SOURCE_EVIDENCE_HOLD})
        return
    on = date.fromisoformat(receipt["snapshot"]["operation_date"])
    policy = await session.scalar(select(Policy).where(Policy.organization_id == org_id, Policy.effective_from <= on)
                                  .order_by(Policy.effective_from.desc()).limit(1))
    if policy is None or (policy.document_posting or {}).get("auto_post_shipments") is not True:
        return
    audit_context = {"source": source, "event_id": attempt_id, "origin_event_id": origin.id, "document_id": document}
    try:
        # A surviving verified act may be missing its original registry row.
        # Keep the restored row if posting waits for a separately posted cost.
        await services.accounting.record_source_change(session, org_id, ACTOR, source, 1, on.isoformat())
        async with session.begin_nested():
            saved = await _post(session, org_id, receipt, services, policy)
    except ShipmentRatePending as pending:
        await _wait_for_quote(session, services, org_id, audit_context, pending)
    except shipment_source_cost.CostBasisBlocked as exc:
        service.audit(session, org_id, ACTOR, "shipment_auto_held", {**audit_context, "code": str(exc),
                      "purchase_id": exc.receipt_id, "purchase_version": exc.version})
    except ShipmentHeld as exc:
        service.audit(session, org_id, ACTOR, "shipment_auto_held", {**audit_context, "code": str(exc), **exc.links})
    except automatic_shipments.ShipmentAccountError as exc:
        service.audit(session, org_id, ACTOR, "shipment_auto_held", {
            **audit_context, "code": ACCOUNTS_HOLD, "account_code": exc.account_code, "account_role": exc.role,
        })
    except (ValueError, HTTPException):
        service.audit(session, org_id, ACTOR, "shipment_auto_held", {**audit_context, "code": "accounting_basis_unverified"})
    else:
        service.audit(session, org_id, ACTOR, "shipment_auto_posted", {**audit_context,
                     "entry_id": saved.anchor_entry_id, "shipment_actor": receipt["snapshot"]["actor"]})


async def _wait_for_quote(session, services, org, context, pending):
    currency, on = pending.currency, pending.rate_date
    await nbrb.lock_quote(session, currency, on)
    try:
        quote = await nbrb.cached_quote(session, currency, on)
    except nbrb.RateUnavailable:
        service.audit(session, org, ACTOR, "shipment_auto_held", {**context, "code": "accounting_basis_unverified"})
        return
    service.audit(session, org, ACTOR, "shipment_auto_held", {
        **context, "code": QUOTE_HOLD, "currency": currency, "rate_date": on.isoformat(),
    })
    if quote is None:
        await nbrb.request_missing_quote(session, currency, on)
    else:
        # The original notification may already have run before this hold was visible.
        services.event_bus.emit(session, nbrb.QUOTE_AVAILABLE, {
            "currency": currency, "rate_date": on.isoformat(), "audit_id": quote["audit_id"],
        })


async def _quote_dependency(session, event):
    if event.version != 1 or not isinstance(event.payload, dict):
        return None
    currency = event.payload.get("currency")
    raw_date = event.payload.get("rate_date")
    audit_id = event.payload.get("audit_id")
    if currency not in ("USD", "EUR") or type(audit_id) is not int or audit_id <= 0:
        return None
    try:
        on = date.fromisoformat(raw_date)
        if on.isoformat() != raw_date:
            return None
        quote = await nbrb.cached_quote(session, currency, on)
    except (ValueError, TypeError):
        return None
    if quote is not None and quote["audit_id"] == audit_id:
        return {"code": QUOTE_HOLD, "currency": quote["currency"], "rate_date": quote["date"]}


async def _dependency(session, services, event):
    """Resolve a wake signal from the owner's saved document, not the event alone."""
    if event.version != 1 or not isinstance(event.payload, dict):
        return None
    payload = event.payload
    if event.event_type == PACKAGE_EVENT:
        sales = getattr(services, "sales_source", None)
        if sales is None:
            return None
        try:
            org_id = await sales.shipment_package_event_owner(session, payload)
        except ValueError:
            return None
        return (org_id, {"code": "missing_package", "document_id": payload["invoice_id"]}) if org_id else None
    if event.event_type != ENTRY_EVENT:
        return None
    source = payload.get("source")
    if not isinstance(source, str):
        return None
    if source.startswith("wms:physical-shipment:"):
        return await _verified_predecessor_signal(session, payload, source)
    if not source.startswith("procurement:receipt:"):
        return None
    purchase = source.removeprefix("procurement:receipt:")
    if not purchase.isascii() or not purchase.isdecimal() or len(purchase) > 10 or not 0 < int(purchase) <= 2147483647:
        return None
    org_id, entry_id, version = (payload.get(k) for k in ("organization_id", "entry_id", "source_version"))
    if any(type(n) is not int or not 0 < n <= 2147483647 for n in (org_id, entry_id, version)):
        return None
    entry = await session.get(Entry, entry_id)
    if (entry is None or entry.organization_id != org_id or entry.operation != "inventory_purchase"
            or entry.source != f"procurement:receipt:{int(purchase)}" or entry.source_version != version
            or entry.digest != payload.get("digest")):
        return None
    procurement = getattr(services, "procurement_source", None)
    if procurement is None:
        return None
    try:
        receipt = await procurement.receipt_source(session, org_id, int(purchase))
    except ValueError:
        return None
    if (receipt is None or receipt["status"] != "posted" or receipt.get("correction_of") is not None
            or receipt["version"] != version or receipt["entry_id"] != entry_id):
        return None
    return org_id, {"code": "purchase_not_posted", "purchase_id": int(purchase), "purchase_version": version}


async def _verified_predecessor_signal(session, payload, source):
    org, entry_id = payload.get("organization_id"), payload.get("entry_id")
    if (any(type(n) is not int or not 0 < n <= 2147483647 for n in (org, entry_id))
            or type(payload.get("source_version")) is not int or payload["source_version"] != 1):
        return None
    prefix = f"wms:physical-shipment:{org}:"
    try:
        if not source.startswith(prefix) or str(UUID(source.removeprefix(prefix))) != source.removeprefix(prefix):
            return None
    except ValueError:
        return None
    entry = await session.get(Entry, entry_id)
    if (entry is None or entry.organization_id != org or entry.operation != "inventory_sale"
            or entry.source != source or entry.source_version != 1 or entry.digest != payload.get("digest")):
        return None
    saved = await session.scalar(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == org, ShipmentAccountingReceipt.source == source,
        ShipmentAccountingReceipt.anchor_entry_id == entry_id,
    ))
    if saved is None:
        return None
    try:
        await shipment_commands.verify_saved(session, saved)
    except (ValueError, KeyError, TypeError):
        return None
    return org, {"code": "earlier_shipment_pending", "predecessor_source": source}


async def _latest_pending(session, org_id, dependency, *, hold_id=None):
    keys = Audit.detail["source"].as_string()
    latest = select(func.max(Audit.id)).where(
        Audit.organization_id == org_id, Audit.actor == ACTOR, Audit.action == "shipment_auto_held",
    ).group_by(keys)
    origin_source = literal(f"wms:physical-shipment:{org_id}:") + OutboxEvent.payload["source_key"].as_string()
    original_event = exists(select(OutboxEvent.id).where(
        OutboxEvent.id == Audit.detail["origin_event_id"].as_integer(),
        OutboxEvent.event_type == EVENT_TYPE, OutboxEvent.version == 1, OutboxEvent.processed_at.is_not(None),
        OutboxEvent.payload["organization_id"].as_string() == str(org_id), origin_source == keys,
    ))
    saved_receipt = exists(select(ShipmentAccountingReceipt.id).where(
        ShipmentAccountingReceipt.organization_id == org_id, ShipmentAccountingReceipt.source == keys,
    ))
    # Older holds can retain the original event without a source registry row.
    query = select(Audit).outerjoin(
        SourceControl, (SourceControl.organization_id == org_id) & (SourceControl.source == keys),
    ).where(
        Audit.id.in_(latest), SourceControl.entry_id.is_(None),
        or_(SourceControl.version == 1, SourceControl.id.is_(None)), original_event, ~saved_receipt,
    )
    for key, value in dependency.items():
        column = Audit.detail[key]
        query = query.where((column.as_integer() if type(value) is int else column.as_string()) == value)
    if hold_id is not None:
        return await session.scalar(query.where(Audit.id == hold_id))
    queued = exists(select(OutboxEvent.id).where(
        OutboxEvent.processed_at.is_(None), OutboxEvent.event_type == RETRY_EVENT,
        OutboxEvent.payload["hold_id"].as_integer() == Audit.id,
    ))
    return (await session.scalars(query.where(~queued).order_by(Audit.id))).all()


async def on_dependency_available(payload, ctx):
    event = await _queued_event(payload, ctx, DEPENDENCY_EVENTS)
    if event is None:
        return
    if event.event_type == nbrb.QUOTE_AVAILABLE:
        select_by = await _quote_dependency(ctx.session, event)
        if select_by is None:
            return
        organizations = (await ctx.session.scalars(select(Audit.organization_id).where(
            Audit.actor == ACTOR, Audit.action == "shipment_auto_held",
            *(Audit.detail[key].as_string() == value for key, value in select_by.items()),
        ).distinct().order_by(Audit.organization_id))).all()
    else:
        match = await _dependency(ctx.session, ctx.services, event)
        if match is None:
            return
        org_id, select_by = match
        organizations = [org_id]
    for org_id in organizations:
        await service.lock_organization(ctx.session, org_id)
        for hold in await _latest_pending(ctx.session, org_id, select_by):
            # One new transaction per act; never combine ledger packages in a wake signal.
            ctx.services.event_bus.emit(ctx.session, RETRY_EVENT, {"hold_id": hold.id, "dependency_event_id": event.id})


async def on_retry(payload, ctx):
    attempt = await _queued_event(payload, ctx, {RETRY_EVENT})
    if attempt is None:
        return
    trigger_id, hold_id = payload.get("dependency_event_id"), payload.get("hold_id")
    if any(type(n) is not int or not 0 < n <= 2147483647 for n in (trigger_id, hold_id)):
        return
    trigger = await ctx.session.get(OutboxEvent, trigger_id)
    if trigger is None or trigger.processed_at is None:
        return
    if trigger.event_type == nbrb.QUOTE_AVAILABLE:
        select_by = await _quote_dependency(ctx.session, trigger)
        org_id = await ctx.session.scalar(select(Audit.organization_id).where(Audit.id == hold_id))
        if select_by is None or org_id is None:
            return
    else:
        match = await _dependency(ctx.session, ctx.services, trigger)
        if match is None:
            return
        org_id, select_by = match
    await service.lock_organization(ctx.session, org_id)
    hold = await _latest_pending(ctx.session, org_id, select_by, hold_id=hold_id)
    if hold is None:
        return
    origin_id = hold.detail.get("origin_event_id")
    if type(origin_id) is not int:
        return
    origin = await ctx.session.get(OutboxEvent, origin_id)
    if (origin is None or origin.event_type != EVENT_TYPE or origin.version != 1 or origin.processed_at is None
            or not isinstance(origin.payload, dict) or origin.payload.get("organization_id") != org_id
            or hold.detail.get("source") != f"wms:physical-shipment:{org_id}:{origin.payload.get('source_key')}"):
        return
    await _process_shipment(ctx.session, ctx.services, origin, attempt.id)
