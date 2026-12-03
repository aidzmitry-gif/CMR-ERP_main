"""PostgreSQL lock-wait proof for invoice reserve access across allocations."""

from __future__ import annotations

import asyncio
import re
from copy import deepcopy
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text, update

from core.domain.models import OutboxEvent, User
from core.runtime.deps import get_session
from modules.hr.models import Employee
from modules.sales.invoice_issuance import InvoiceIssuanceReceipt
from modules.sales.models import Deal, DealDocument, DealItem
from modules.wms.invoice_reservations import InvoiceReservation
from modules.wms.models import (
    Receipt,
    ReceiptLine,
    ReservationVersion,
    StockMovement,
    WarehouseDirectory,
    WarehouseEmployeeAccess,
)
from tests.accounting.test_postgres import pg_factory as pg_factory  # noqa: F401
from tests.integration.test_invoice_issuance_postgres import (
    issuance_pg as issuance_pg,  # noqa: F401
)
from tests.test_invoice_issuance import command, seed
from tests.test_invoice_issuance import create as create_invoice

pytestmark = pytest.mark.integration


async def _grant_reserve_for_names(session, organization_id, names):
    user = await session.scalar(select(User).where(User.username == "issuer"))
    if user is None:
        employee = Employee(full_name="Synthetic invoice ACL issuer", status="active")
        session.add(employee)
        await session.flush()
        user = User(
            username="issuer", full_name="Synthetic invoice ACL issuer",
            employee_id=employee.id, role="director", status="active",
        )
        session.add(user)
        await session.flush()
    assert user.status == "active" and type(user.employee_id) is int
    employee = await session.get(Employee, user.employee_id)
    assert employee is not None and employee.status == "active"
    warehouses = (await session.scalars(select(WarehouseDirectory).where(
        WarehouseDirectory.organization_id == organization_id,
        WarehouseDirectory.name.in_(names),
        WarehouseDirectory.is_active.is_(True),
    ).order_by(WarehouseDirectory.id))).all()
    assert {row.name for row in warehouses} == set(names)
    for warehouse in warehouses:
        grant = await session.scalar(select(WarehouseEmployeeAccess).where(
            WarehouseEmployeeAccess.employee_id == user.employee_id,
            WarehouseEmployeeAccess.warehouse_id == warehouse.id,
        ))
        if grant is None:
            session.add(WarehouseEmployeeAccess(
                employee_id=user.employee_id,
                warehouse_id=warehouse.id,
                can_read=True,
                can_select=False,
                can_reserve=True,
            ))
        else:
            assert grant.can_read is True and grant.can_reserve is True, (
                "Explicit invoice fixture must not restore a revoked warehouse grant"
            )
    await session.commit()
    return user.employee_id


async def _bounded_rows(session, statement, *, limit=200):
    rows = (await session.execute(statement.limit(limit + 1))).all()
    assert len(rows) <= limit, "Synthetic invoice ACL snapshot exceeded its declared bound"
    return tuple(tuple(deepcopy(value) for value in row) for row in rows)


async def _invoice_effects(factory, ids):
    async with factory() as session:
        document_ids = select(DealDocument.id).where(DealDocument.deal_id == ids["deal"])
        return {
            "items": await _bounded_rows(session, select(
                DealItem.id, DealItem.deal_id, DealItem.sku_id, DealItem.qty,
                DealItem.unit_price, DealItem.catalog_price_version_id,
                DealItem.catalog_price_selected_on, DealItem.origin_selection,
            ).where(DealItem.deal_id == ids["deal"]).order_by(DealItem.id)),
            "documents": await _bounded_rows(session, select(
                DealDocument.id, DealDocument.deal_id, DealDocument.kind, DealDocument.status,
                DealDocument.number, DealDocument.amount, DealDocument.version,
                DealDocument.snapshot_json, DealDocument.original_html, DealDocument.content_sha256,
            ).where(DealDocument.deal_id == ids["deal"]).order_by(DealDocument.id)),
            "issuance_receipts": await _bounded_rows(session, select(
                InvoiceIssuanceReceipt.document_id, InvoiceIssuanceReceipt.deal_id,
                InvoiceIssuanceReceipt.organization_id, InvoiceIssuanceReceipt.request_key,
                InvoiceIssuanceReceipt.request_hash, InvoiceIssuanceReceipt.snapshot_digest,
                InvoiceIssuanceReceipt.reservation_digest, InvoiceIssuanceReceipt.response,
                InvoiceIssuanceReceipt.actor,
            ).where(InvoiceIssuanceReceipt.document_id.in_(document_ids))
             .order_by(InvoiceIssuanceReceipt.document_id)),
            "reservations": await _bounded_rows(session, select(
                InvoiceReservation.document_id, InvoiceReservation.organization_id,
                InvoiceReservation.digest, InvoiceReservation.snapshot,
                InvoiceReservation.execution_modes, InvoiceReservation.actor,
            ).where(InvoiceReservation.document_id.in_(document_ids))
             .order_by(InvoiceReservation.document_id)),
            "reservation_versions": await _bounded_rows(session, select(
                ReservationVersion.id, ReservationVersion.organization_id,
                ReservationVersion.source, ReservationVersion.version,
                ReservationVersion.sku_code, ReservationVersion.warehouse,
                ReservationVersion.qty, ReservationVersion.evidence, ReservationVersion.actor,
            ).where(
                ReservationVersion.organization_id == ids["org"],
                ReservationVersion.sku_code == ids["code"],
            ).order_by(ReservationVersion.id)),
            "movements": await _bounded_rows(session, select(
                StockMovement.id, StockMovement.organization_id, StockMovement.receipt_line_id,
                StockMovement.sku_code, StockMovement.warehouse, StockMovement.kind,
                StockMovement.qty, StockMovement.reason, StockMovement.batch_ref, StockMovement.doc_ref,
            ).where(
                StockMovement.organization_id == ids["org"],
                StockMovement.sku_code == ids["code"],
            ).order_by(StockMovement.id)),
            "receipts": await _bounded_rows(session, select(
                Receipt.id, Receipt.organization_id, Receipt.number, Receipt.warehouse,
                Receipt.status, Receipt.decided_at,
            ).where(Receipt.organization_id == ids["org"]).order_by(Receipt.id)),
            "receipt_lines": await _bounded_rows(session, select(
                ReceiptLine.id, ReceiptLine.receipt_id, ReceiptLine.sku_code,
                ReceiptLine.expected_qty, ReceiptLine.accepted_qty, ReceiptLine.rejected_qty,
                ReceiptLine.batch_ref,
            ).join(Receipt, Receipt.id == ReceiptLine.receipt_id).where(
                Receipt.organization_id == ids["org"], ReceiptLine.sku_code == ids["code"],
            ).order_by(ReceiptLine.id)),
            "events": await _bounded_rows(session, select(
                OutboxEvent.id, OutboxEvent.event_type, OutboxEvent.version,
                OutboxEvent.payload, OutboxEvent.created_at, OutboxEvent.processed_at,
            ).where(OutboxEvent.event_type.in_(
                ["sales.invoice.issued", "sales.stock.reserved"],
            )).order_by(OutboxEvent.id)),
        }


def _normalize_sql(statement):
    return " ".join(statement.split()).lower()


def _observe_invoice_request(app, factory, deal_id):
    probes = []
    pids = asyncio.Queue()
    previous_override = app.dependency_overrides.get(get_session)
    dialect = factory.kw["bind"].dialect
    expected_lock = update(Deal).where(Deal.id == deal_id).values(id=Deal.id).compile(dialect=dialect)
    expected_lock_sql = _normalize_sql(expected_lock.string)
    expected_lock_parameters = expected_lock.params

    async def observed_request_session():
        async with factory() as session:
            connection = await session.connection()
            probe = {
                "pid": None,
                "statements": [],
                "technical_dml": [],
                "connection_commits": 0,
                "commit": AsyncMock(wraps=session.commit),
            }

            def capture(_conn, _cursor, statement, parameters, _context, executemany):
                sql = statement.lstrip()
                normalized = _normalize_sql(sql)
                assert ";" not in sql, f"Multiple SQL statements are outside the request oracle: {statement!r}"
                if normalized == "show transaction_isolation":
                    pass
                elif (normalized == expected_lock_sql and parameters == expected_lock_parameters
                      and executemany is False):
                    probe["technical_dml"].append((statement, deepcopy(parameters), executemany))
                else:
                    token = sql.split(None, 1)[0].lower() if sql else ""
                    assert token == "select", f"Unexpected request SQL: {statement!r}"
                probe["statements"].append((statement, deepcopy(parameters), executemany))

            def connection_committed(_connection):
                probe["connection_commits"] += 1

            sync_connection = connection.sync_connection
            event.listen(sync_connection, "before_cursor_execute", capture)
            event.listen(sync_connection, "commit", connection_committed)
            session.commit = probe["commit"]
            probes.append(probe)
            try:
                probe["pid"] = await session.scalar(text("SELECT pg_backend_pid()"))
                pids.put_nowait(probe["pid"])
                yield session
            finally:
                event.remove(sync_connection, "before_cursor_execute", capture)
                event.remove(sync_connection, "commit", connection_committed)

    app.dependency_overrides[get_session] = observed_request_session
    return probes, pids, previous_override


def _restore_invoice_request_observer(app, previous_override):
    if previous_override is None:
        app.dependency_overrides.pop(get_session, None)
    else:
        app.dependency_overrides[get_session] = previous_override


def _assert_request_has_no_business_writes(probe):
    probe["commit"].assert_not_awaited()
    assert probe["connection_commits"] == 0
    dml = [row for row in probe["statements"] if row[0].lstrip().split(None, 1)[0].lower() in {
        "insert", "update", "delete", "merge", "call", "do", "with",
    }]
    assert dml == probe["technical_dml"]
    assert len(probe["technical_dml"]) == 1


def _reads_wms_source_table(statement):
    source_names = {
        StockMovement.__tablename__.lower(), ReservationVersion.__tablename__.lower(),
        Receipt.__tablename__.lower(), ReceiptLine.__tablename__.lower(),
    }
    normalized = statement.lower().replace('"', "")
    referenced = re.findall(r"\b(?:from|join)\s+(?:[a-z_][a-z0-9_]*\.)?([a-z_][a-z0-9_]*)", normalized)
    return any(table in source_names for table in referenced)


async def _wait_for_invoice_warehouse_lock(factory, probe, request_pid, blocker_pid, warehouse_name):
    deadline = asyncio.get_running_loop().time() + 12
    last = None
    while asyncio.get_running_loop().time() < deadline:
        async with factory() as observer:
            last = (await observer.execute(text(
                "SELECT wait_event_type, query, pg_blocking_pids(pid) "
                "FROM pg_stat_activity WHERE pid=:pid"
            ), {"pid": request_pid})).one_or_none()
        captured_target_lock = any(
            "pg_advisory_xact_lock" in statement.lower()
            and isinstance(parameters, dict)
            and parameters.get("name") == warehouse_name
            for statement, parameters, _executemany in probe["statements"]
        )
        if (
            last is not None
            and last.wait_event_type == "Lock"
            and blocker_pid in (last[2] or [])
            and "pg_advisory_xact_lock" in last[1].lower()
            and "wms.origin-name.v1:" in last[1].lower()
            and captured_target_lock
        ):
            return last[1]
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"Request PID {request_pid} did not wait on {warehouse_name!r} behind PID {blocker_pid}: {last!r}"
    )


@pytest.mark.asyncio
async def test_pg_invoice_reserve_rechecks_second_warehouse_after_exact_name_lock_wait(issuance_pg, monkeypatch):
    api, factory = issuance_pg
    async with factory() as session:
        ids, base = await seed(
            api, session, qty="6.00", physical="3.00", suffix=f"-invoice-acl-{uuid4().hex[:8]}",
        )
        session.add_all([
            WarehouseDirectory(
                organization_id=ids["org"], name="Z-REVOKED", title="Synthetic late-revoked warehouse",
                created_by="issuer", is_active=True,
            ),
            StockMovement(
                organization_id=ids["org"], sku_code=ids["code"], warehouse="Z-REVOKED",
                kind="in", qty=Decimal("3.00"), reason="receipt",
            ),
        ])
        await session.commit()
        employee_id = await _grant_reserve_for_names(session, ids["org"], {"W", "Z-REVOKED"})

    command_body, _preview = await command(api, ids, base, key=f"invoice-acl-{uuid4().hex}")
    command_body["allocations"] = [
        {"line_no": 1, "warehouse": "W", "qty": "3.00"},
        {"line_no": 1, "warehouse": "Z-REVOKED", "qty": "3.00"},
    ]
    before = await _invoice_effects(factory, ids)
    app = api._transport.app
    probes, pids, previous_override = _observe_invoice_request(app, factory, ids["deal"])
    from modules.sales import invoice_issuance
    from modules.wms import origin_tracking
    from modules.wms import routes as wms_routes
    from modules.wms.reservation_gateway import WmsReservationService

    original_candidate = invoice_issuance.candidate
    candidate_spy = AsyncMock(wraps=original_candidate)
    monkeypatch.setattr(invoice_issuance, "candidate", candidate_spy)
    policy_spy = AsyncMock(side_effect=AssertionError("origin policy was read after reserve denial"))
    free_source_spy = AsyncMock(side_effect=AssertionError("origin availability was read after reserve denial"))
    reserve_spy = AsyncMock(side_effect=AssertionError("reservation ran after reserve denial"))
    physical_spy = AsyncMock(side_effect=AssertionError("physical stock was read after reserve denial"))
    monkeypatch.setattr(origin_tracking, "current_origin_policy", policy_spy)
    monkeypatch.setattr(origin_tracking, "available_origin_quantities", free_source_spy)
    monkeypatch.setattr(WmsReservationService, "reserve_invoice", reserve_spy)
    monkeypatch.setattr(wms_routes, "_physical_inventory_snapshot", physical_spy)
    holder_task = None
    response = None
    try:
        async with factory() as holder:
            from modules.wms.origin_tracking import lock_warehouse_names

            await lock_warehouse_names(holder, ["Z-REVOKED"])
            blocker_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            holder_task = asyncio.create_task(create_invoice(api, ids, command_body))
            try:
                request_pid = await asyncio.wait_for(pids.get(), 10)
                assert request_pid != blocker_pid
                await _wait_for_invoice_warehouse_lock(
                    factory, probes[0], request_pid, blocker_pid, "Z-REVOKED",
                )
                assert not holder_task.done(), "The invoice request completed before the grant changed"
                revoked = await holder.execute(update(WarehouseEmployeeAccess).where(
                    WarehouseEmployeeAccess.employee_id == employee_id,
                    WarehouseEmployeeAccess.warehouse_id == (
                        await holder.scalar(select(WarehouseDirectory.id).where(
                            WarehouseDirectory.organization_id == ids["org"],
                            WarehouseDirectory.name == "Z-REVOKED",
                        ))
                    ),
                ).values(can_reserve=False))
                assert revoked.rowcount == 1
                await holder.commit()
                response = await asyncio.wait_for(holder_task, 15)
            finally:
                if holder_task is not None and not holder_task.done():
                    holder_task.cancel()
                if holder_task is not None:
                    await asyncio.wait_for(asyncio.gather(holder_task, return_exceptions=True), 5)
                await holder.rollback()
    finally:
        _restore_invoice_request_observer(app, previous_override)

    assert response is not None and response.status_code == 403, None if response is None else response.text
    candidate_spy.assert_awaited_once()
    policy_spy.assert_not_awaited()
    free_source_spy.assert_not_awaited()
    reserve_spy.assert_not_awaited()
    physical_spy.assert_not_awaited()
    assert len(probes) == 1
    probe = probes[0]
    _assert_request_has_no_business_writes(probe)
    assert not any(
        _reads_wms_source_table(statement)
        for statement, _parameters, _executemany in probe["statements"]
    )
    assert await _invoice_effects(factory, ids) == before
    async with factory() as session:
        grant = await session.scalar(select(WarehouseEmployeeAccess).join(
            WarehouseDirectory, WarehouseDirectory.id == WarehouseEmployeeAccess.warehouse_id,
        ).where(
            WarehouseEmployeeAccess.employee_id == employee_id,
            WarehouseDirectory.organization_id == ids["org"],
            WarehouseDirectory.name == "Z-REVOKED",
        ))
        assert grant is not None and grant.can_read is True and grant.can_reserve is False
