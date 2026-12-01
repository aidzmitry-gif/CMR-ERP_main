"""Accounting-owned discovery of immutable invoices for document stock issue."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select

from core.runtime.deps import get_core, get_session
from core.services.auth import get_current_user
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.models import DealDocument
from modules.wms.invoice_reservations import InvoiceReservation
from modules.wms.invoice_shipments import CargoConfirmation
from modules.wms.paper_waybill_access import paper_book_scope, paper_waybill_member

router = APIRouter()


@router.get("/organizations/{org}/stock-issue-invoices")
async def stock_issue_invoices(org: int, after_id: int = Query(0, ge=0),
                               session=Depends(get_session), core=Depends(get_core),
                               user=Depends(get_current_user)):
    try:
        await core.services.accounting.document_shipment_member(session, org, user)
        rows = (await session.scalars(select(DealDocument).join(
            DealOwnership, DealOwnership.deal_id == DealDocument.deal_id).join(
            InvoiceReservation, InvoiceReservation.document_id == DealDocument.id).where(
                DealOwnership.organization_id == org,
                InvoiceReservation.organization_id == org,
                DealDocument.kind == "invoice", DealDocument.id > after_id,
            ).order_by(DealDocument.id).limit(51))).all()
        return {"organization_id": org, "items": [
            {"document_id": row.id, "deal_id": row.deal_id, "number": row.number,
             "status": row.status} for row in rows[:50]],
            "next_after_id": rows[49].id if len(rows) > 50 else None}
    finally:
        await session.rollback()


@router.get("/organizations/{org}/deals/{deal}/stock-issue-invoices/{document}")
async def stock_issue_identity(org: int, deal: int, document: int, response: Response, source_key: UUID | None = None,
                               session=Depends(get_session), core=Depends(get_core),
                               user=Depends(get_current_user)):
    try:
        office = await paper_book_scope(session, org, user)
        await paper_waybill_member(core, session, org, user, office=office)
        response.headers["Cache-Control"] = "private, no-store"
        if office and (source_key is None or await session.scalar(select(CargoConfirmation.id).where(
            CargoConfirmation.organization_id == org, CargoConfirmation.document_id == document,
            CargoConfirmation.source_key == str(source_key),
        ).limit(1)) is None):
            raise HTTPException(404, "Подтверждённый груз не найден в выбранном счёте.")
        source = core.services.sales_source
        try:
            if await source.invoice_organization(session, document) != org:
                raise ValueError("Foreign source")
            facts = await source.invoice_reservation(session, document)
        except ValueError as exc:
            raise HTTPException(404, "Invoice source unavailable in this organization") from exc
        if facts["organization_id"] != org or facts["deal_id"] != deal:
            raise HTTPException(404, "Invoice source unavailable in this deal")
        invoice = await session.get(DealDocument, document)
        frozen_items = invoice.snapshot_json["items"]
        labels = []
        for row in facts["lines"]:
            item = frozen_items[row["line_no"] - 1]
            display = {
                field: item[field] for field in ("name", "unit")
                if isinstance(item.get(field), str) and item[field].strip()
            }
            if source_key is not None:
                display.update({
                    field: item[field] for field in ("price", "gross_unit", "currency")
                    if isinstance(item.get(field), str) and item[field].strip()
                })
            if display:
                labels.append({"line_no": row["line_no"], "sku_code": row["sku_code"], **display})
        return {"organization_id": org, "document_id": document,
                "deal_id": deal, "document_version": facts["version"],
                "content_sha256": facts["content_sha256"], "product_labels": labels}
    finally:
        await session.rollback()
