"""A seller reads exact BYN receipt/refund facts for one issued invoice."""

from uuid import uuid4

import pytest
from sqlalchemy import func, select

from core.domain.models import User
from modules.accounting.models import AccessGrant, Policy
from modules.hr.models import Employee
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.invoice_settlements import InvoiceSettlement
from modules.sales.models import Deal, DealDocument
from tests.accounting.test_invoice_settlements import bank
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401
from tests.test_invoice_issuance import erp_money_flow


@pytest.mark.parametrize("accounting_pg_revision", ["head"], indirect=True)
async def test_seller_reads_byn_invoice_after_bank_refund(issuance_pg):  # noqa: F811
    """Keep a refund tied to its source receipt and project it to the deal owner."""
    api, factory = issuance_pg
    async with factory() as session:
        await erp_money_flow(api, session, reserve_mode="on_order")
        document = await session.scalar(
            select(DealDocument).where(DealDocument.kind == "invoice").order_by(DealDocument.id.desc())
        )
        assert document is not None
        ownership = await session.scalar(
            select(DealOwnership).where(DealOwnership.deal_id == document.deal_id)
        )
        assert ownership is not None
        organization_id = ownership.organization_id
        policy = await session.scalar(
            select(Policy).where(Policy.organization_id == organization_id).order_by(Policy.id.desc())
        )
        assert policy is not None
        invoice_id, deal_id = document.id, document.deal_id
        version, number, content_sha = document.version, document.number, document.content_sha256
        assert str(document.amount) == "240.00"

        seller_username = f"refund-seller-{uuid4().hex[:12]}"
        other_username = f"refund-other-{uuid4().hex[:12]}"
        deal = await session.get(Deal, deal_id)
        assert deal is not None
        for username in (seller_username, other_username):
            employee = Employee(full_name=username, status="active")
            session.add(employee)
            await session.flush()
            session.add_all([
                User(
                    username=username,
                    full_name=username,
                    employee_id=employee.id,
                    role="sales",
                    deal_visibility="own",
                    status="active",
                ),
                AccessGrant(organization_id=organization_id, subject=username, role="reader"),
            ])
            if username == seller_username:
                deal.owner_id = employee.id
        await session.commit()

    settlement_path = f"/sales/organizations/{organization_id}/invoices/{invoice_id}/settlements"
    summary_path = f"/sales/organizations/{organization_id}/invoices/{invoice_id}/payment-summary"
    seller_headers = {"X-User": seller_username, "X-User-Roles": "sales"}
    other_seller_headers = {"X-User": other_username, "X-User-Roles": "sales"}

    initial = await api.get(settlement_path)
    assert initial.status_code == 200, initial.text
    [original_receipt] = [row for row in initial.json()["items"] if row["direction"] == "receipt"]
    assert any(
        row["direction"] == "refund" and row["refund_of"] == original_receipt["id"]
        for row in initial.json()["items"]
    )

    suffix = uuid4().hex
    receipt_bank_id = await bank(
        api, (organization_id, policy.id), invoice_id, f"refund-readback-in-{suffix}", amount="60.00",
    )
    receipt_command = {
        "bank_entry_id": receipt_bank_id,
        "source_key": f"refund-readback-receipt-{suffix}",
        "amount": "60.00",
        "evidence": "Synthetic second BYN receipt for refund readback",
    }
    receipt = await api.post(settlement_path, json=receipt_command)
    assert receipt.status_code == 201, receipt.text
    receipt_replay = await api.post(settlement_path, json=receipt_command)
    assert receipt_replay.status_code == 201 and receipt_replay.json() == receipt.json(), receipt_replay.text
    second_receipt_id = receipt.json()["id"]

    partial_bank_id = await bank(
        api, (organization_id, policy.id), invoice_id, f"refund-readback-partial-{suffix}",
        amount="20.00", direction="payment",
    )
    partial_command = {
        "bank_entry_id": partial_bank_id,
        "source_key": f"refund-readback-partial-allocation-{suffix}",
        "amount": "20.00",
        "refund_of": second_receipt_id,
        "evidence": "Synthetic partial refund from the second BYN receipt",
    }
    partial = await api.post(settlement_path, json=partial_command)
    assert partial.status_code == 201, partial.text
    partial_replay = await api.post(settlement_path, json=partial_command)
    assert partial_replay.status_code == 201 and partial_replay.json() == partial.json(), partial_replay.text

    before_final = await api.get(settlement_path)
    assert before_final.status_code == 200, before_final.text
    before_register = before_final.json()
    assert (before_register["received"], before_register["refunded"], before_register["net_received"]) == (
        "300.00", "260.00", "40.00",
    )
    assert before_register["cancellation_authorized"] is False
    second_receipt = next(row for row in before_register["items"] if row["id"] == second_receipt_id)
    assert (second_receipt["direction"], second_receipt["amount"], second_receipt["refund_of"]) == (
        "receipt", "60.00", None,
    )
    assert [
        (row["amount"], row["refund_of"], row["bank_entry_id"])
        for row in before_register["items"]
        if row["direction"] == "refund" and row["refund_of"] == second_receipt_id
    ] == [("20.00", second_receipt_id, partial_bank_id)]

    summary = await api.get(summary_path, headers=seller_headers)
    assert summary.status_code == 200, summary.text
    assert summary.json() == {
        "organization_id": organization_id,
        "document_id": invoice_id,
        "document_version": version,
        "currency": "BYN",
        "status": "confirmed",
        "received": "300.00",
        "refunded": "260.00",
        "net_received": "40.00",
    }
    denied = await api.get(summary_path, headers=other_seller_headers)
    assert denied.status_code == 404, denied.text

    final_bank_id = await bank(
        api, (organization_id, policy.id), invoice_id, f"refund-readback-final-{suffix}",
        amount="40.00", direction="payment",
    )
    final_command = {
        "bank_entry_id": final_bank_id,
        "source_key": f"refund-readback-final-allocation-{suffix}",
        "amount": "40.00",
        "refund_of": second_receipt_id,
        "evidence": "Synthetic final refund from the second BYN receipt",
    }
    final_refund = await api.post(settlement_path, json=final_command)
    assert final_refund.status_code == 201, final_refund.text
    final_replay = await api.post(settlement_path, json=final_command)
    assert final_replay.status_code == 201 and final_replay.json() == final_refund.json(), final_replay.text

    after_final = await api.get(settlement_path)
    assert after_final.status_code == 200, after_final.text
    final_register = after_final.json()
    assert (final_register["received"], final_register["refunded"], final_register["net_received"]) == (
        "300.00", "300.00", "0.00",
    )
    assert final_register["cancellation_authorized"] is False
    assert len(final_register["items"]) == 5
    second_receipt_refunds = [
        row for row in final_register["items"]
        if row["direction"] == "refund" and row["refund_of"] == second_receipt_id
    ]
    assert {(row["amount"], row["bank_entry_id"]) for row in second_receipt_refunds} == {
        ("20.00", partial_bank_id), ("40.00", final_bank_id),
    }
    [final_row] = [row for row in second_receipt_refunds if row["id"] == final_refund.json()["id"]]
    assert (final_row["amount"], final_row["refund_of"], final_row["bank_entry_id"]) == (
        "40.00", second_receipt_id, final_bank_id,
    )
    assert final_row["snapshot"]["invoice"] == {
        "version": version,
        "content_sha256": content_sha,
        "number": number,
        "amount": "240.00",
        "currency": "BYN",
    }
    assert final_row["snapshot"]["bank"]["settlement_dimensions"]["settlement_document"] == (
        f"sales:document:{invoice_id}"
    )

    async with factory() as session:
        stored = (await session.scalars(select(InvoiceSettlement).where(
            InvoiceSettlement.organization_id == organization_id,
            InvoiceSettlement.document_id == invoice_id,
        ).order_by(InvoiceSettlement.id))).all()
        assert len(stored) == 5
        assert len({row.source_key for row in stored}) == 5
        assert await session.scalar(select(func.count()).select_from(InvoiceSettlement).where(
            InvoiceSettlement.organization_id == organization_id,
            InvoiceSettlement.document_id == invoice_id,
            InvoiceSettlement.source_key == final_command["source_key"],
        )) == 1
        [stored_final] = [row for row in stored if row.id == final_refund.json()["id"]]
        assert (stored_final.document_id, stored_final.bank_entry_id, stored_final.direction,
                stored_final.amount, stored_final.refund_of, stored_final.evidence) == (
            invoice_id, final_bank_id, "refund", 40, second_receipt_id, final_command["evidence"],
        )
        assert stored_final.snapshot["invoice"]["number"] == number
        assert stored_final.snapshot["invoice"]["version"] == version
        assert stored_final.snapshot["invoice"]["amount"] == "240.00"
        assert stored_final.snapshot["invoice"]["currency"] == "BYN"
        assert stored_final.snapshot["bank"]["settlement_dimensions"]["settlement_document"] == (
            f"sales:document:{invoice_id}"
        )

    final_summary = await api.get(summary_path, headers=seller_headers)
    assert final_summary.status_code == 200, final_summary.text
    assert final_summary.json() == {
        "organization_id": organization_id,
        "document_id": invoice_id,
        "document_version": version,
        "currency": "BYN",
        "status": "confirmed",
        "received": "300.00",
        "refunded": "300.00",
        "net_received": "0.00",
    }
