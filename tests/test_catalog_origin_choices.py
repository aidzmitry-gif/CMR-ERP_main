"""Read-only opt-in receipt-origin projection for the existing catalog endpoint."""

import re
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import event, func, select, update

from core.domain.models import Counterparty, Sku, User
from modules.hr.models import Employee
from modules.procurement.models import Supplier
from modules.wms.invoice_reservations import _digest
from modules.wms.models import (
    Receipt,
    ReceiptLine,
    StockMovement,
    WarehouseDirectory,
    WarehouseEmployeeAccess,
)
from modules.wms.primary_receipts import PrimaryReceiptBinding
from tests.accounting.test_procurement_receipt_drafts import document as procurement_document
from tests.test_crm_fin_catalog_contract import _availability_body, _native_seed
from tests.test_wms_organization import grant_warehouse_access


async def _strict_warehouse(session, organization_id, name="NATIVE", *, wms_enabled=False):
    row = await session.scalar(select(WarehouseDirectory).where(
        WarehouseDirectory.organization_id == organization_id,
        WarehouseDirectory.name == name,
    ).execution_options(populate_existing=True))
    if row is None:
        title = "Учебный strict-склад" if name == "NATIVE" else f"Учебный strict-склад {name}"
        row = WarehouseDirectory(
            organization_id=organization_id, name=name, title=title,
            created_by="seller", origin_tracking_required=True, wms_enabled=wms_enabled,
        )
        session.add(row)
        await session.flush()
    else:
        assert row.origin_tracking_required is True
        if wms_enabled:
            row.wms_enabled = True
    identity = {"id": row.id, "name": row.name, "title": row.title}
    await session.commit()
    return identity


async def _grant_catalog_access(
    session, organization_id, warehouse_ids, *, username="seller", can_select=True,
):
    user = await session.scalar(select(User).where(User.username == username))
    if user is None:
        employee = Employee(full_name=f"Synthetic catalog {username}", status="active")
        session.add(employee)
        await session.flush()
        user = User(
            username=username,
            full_name=f"Synthetic catalog {username}",
            email=None,
            employee_id=employee.id,
            role="director",
            status="active",
        )
        session.add(user)
        await session.flush()
    for warehouse_id in warehouse_ids:
        assert await session.scalar(select(WarehouseDirectory.id).where(
            WarehouseDirectory.id == warehouse_id,
            WarehouseDirectory.organization_id == organization_id,
            WarehouseDirectory.is_active.is_(True),
        )) == warehouse_id
        access = await session.scalar(select(WarehouseEmployeeAccess).where(
            WarehouseEmployeeAccess.warehouse_id == warehouse_id,
            WarehouseEmployeeAccess.employee_id == user.employee_id,
        ))
        if access is None:
            session.add(WarehouseEmployeeAccess(
                warehouse_id=warehouse_id,
                employee_id=user.employee_id,
                can_read=True,
                can_select=can_select,
                can_reserve=False,
            ))
        else:
            access.can_read = True
            access.can_select = access.can_select or can_select
    await session.commit()


async def _accepted_qc_origin(
    api, session, organization_id, sku_id, quantity, *, warehouse_name="NATIVE", wms_enabled=False,
    arrival_date="2026-11-01",
):
    warehouse = await _strict_warehouse(
        session, organization_id, warehouse_name, wms_enabled=wms_enabled,
    )
    await grant_warehouse_access(session, organization_id, warehouse_name, username=api.headers.get("X-User", "seller"), receive=True)
    sku = await session.get(Sku, sku_id)
    assert sku is not None and sku.is_active
    sku_code, sku_title, sku_unit = sku.code, sku.title, sku.unit

    suffix = uuid4().hex[:8]
    supplier_name = f"Учебный поставщик {suffix}"
    supplier_unp = str(600000000 + int(suffix[:7], 16) % 300000000)
    party = Counterparty(name=supplier_name, unp=supplier_unp, requisites={"address": "Учебные данные"})
    session.add(party)
    await session.flush()
    supplier = Supplier(counterparty_id=party.id, name=supplier_name, unp=supplier_unp, status="active")
    session.add(supplier)
    await session.flush()
    supplier_id = supplier.id
    await session.commit()

    source = procurement_document()
    source.update(
        supplier=supplier_name, supplier_id=supplier_id, supplier_unp=supplier_unp,
        warehouse=warehouse["name"], warehouse_id=warehouse["id"],
        warehouse_title=warehouse["title"],
    )
    source["items"][0].update(
        sku_id=sku_id, sku_title=sku_title, sku=sku_code, unit=sku_unit,
        quantity=quantity, lot=f"ORIGIN-{suffix}", net_amount="100.00",
        vat_rate="20.00", vat_amount="20.00",
    )
    response = await api.post(
        f"/procurement/organizations/{organization_id}/receipt-documents",
        json={"key": f"origin-source-{suffix}", "document": source},
    )
    assert response.status_code == 201, response.text
    prepared = await api.post(
        f"/wms/organizations/{organization_id}/primary-receipts/{response.json()['id']}",
        json={
            "request_key": str(uuid4()), "expected_version": 1,
            "warehouse_id": warehouse["id"], "warehouse": warehouse["name"],
            "arrival_date": arrival_date,
            "evidence": "Учебная привязка закупки к складу и контролю качества",
            "lines": [{"position": 1, "sku_code": sku_code, "quantity": quantity}],
        },
    )
    assert prepared.status_code == 201, prepared.text
    receipt_id = prepared.json()["receipt_id"]
    receipt_line_id = prepared.json()["lines"][0]["receipt_line_id"]
    line = await session.get(ReceiptLine, receipt_line_id)
    assert line is not None
    line.accepted_qty = Decimal(quantity)
    line.rejected_qty = Decimal("0.00")
    await session.commit()
    accepted = await api.post(f"/wms/receipts/{receipt_id}/accept")
    assert accepted.status_code == 200, accepted.text
    movement = await session.scalar(select(StockMovement).where(
        StockMovement.receipt_line_id == receipt_line_id,
    ).execution_options(populate_existing=True))
    assert movement is not None and movement.qty == Decimal(quantity)
    return {
        "warehouse": warehouse,
        "sku_id": sku_id,
        "sku_code": sku_code,
        "receipt_id": receipt_id,
        "source_movement_id": movement.id,
        "receipt_line_id": receipt_line_id,
        "quantity": quantity,
        "batch_ref": f"ORIGIN-{suffix}",
    }


async def _source_selection_group(
    api, session, organization_id, sku_id, quantity, *, warehouse_name, wms_enabled=False,
    origin=None,
):
    if origin is None:
        origin = await _accepted_qc_origin(
            api, session, organization_id, sku_id, quantity, warehouse_name=warehouse_name,
            wms_enabled=wms_enabled,
        )
    response = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, origin["warehouse"], include=True, include_metadata=False),
    )
    assert response.status_code == 200, response.text
    choices = response.json()["origin_choices"]
    assert choices["policy"] == "receipt_bound_v1" and choices["certified"] is True
    matching = next(
        row for row in choices["choices"]
        if row["source_movement_id"] == origin["source_movement_id"]
        and row["receipt_line_id"] == origin["receipt_line_id"]
    )
    assert Decimal(matching["free"]) >= Decimal(quantity)
    return {
        "warehouse_id": origin["warehouse"]["id"],
        "warehouse": origin["warehouse"]["name"],
        "warehouse_title": origin["warehouse"]["title"],
        "qty": quantity,
        "origin_choices_digest": choices["digest"],
        "origin_slices": [{
            "source_movement_id": origin["source_movement_id"],
            "receipt_line_id": origin["receipt_line_id"],
            "qty": quantity,
        }],
        "origin": origin,
    }


def _choice_body(organization_id, sku_id, warehouse, *, include=True, include_metadata=None, revision=1):
    body = _availability_body(organization_id, [sku_id], warehouse, revision=revision)
    if include is not None:
        body["include_origin_choices"] = include
    if include_metadata is not None:
        body["include_origin_metadata"] = include_metadata
    return body


def _assert_choice_digest(value):
    payload = {key: item for key, item in value.items() if key != "digest"}
    assert value["digest"] == _digest(payload)


def _is_receipt_metadata_join(statement):
    normalized = " ".join(statement.lower().replace('"', "").split())
    schema = r"(?:(?:wms|main)\.)?"
    return bool(
        re.search(rf"\bjoin\s+{schema}receipt_line\b", normalized)
        and re.search(rf"\bjoin\s+{schema}receipt\b", normalized)
    )


async def test_catalog_origin_choices_absent_or_false_preserves_legacy_response(api, session, monkeypatch):
    organization_id, sku_id, _, warehouse, _ = await _native_seed(api, session)
    await _grant_catalog_access(session, organization_id, [warehouse["id"]], can_select=False)
    gateway = api._transport.app.state.core.services.wms_reservations
    from unittest.mock import AsyncMock

    spy = AsyncMock()
    monkeypatch.setattr(gateway, "catalog_origin_choices", spy)
    absent = await api.post(
        "/sales/catalog-availability", json=_choice_body(organization_id, sku_id, warehouse, include=None),
    )
    explicit_false = await api.post(
        "/sales/catalog-availability", json=_choice_body(organization_id, sku_id, warehouse, include=False),
    )
    metadata_false = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, warehouse, include=False, include_metadata=False),
    )
    assert absent.status_code == explicit_false.status_code == metadata_false.status_code == 200
    assert absent.json() == explicit_false.json() == metadata_false.json()
    assert "origin_choices" not in absent.json()
    assert "origin_metadata" not in absent.json()
    spy.assert_not_awaited()


async def test_catalog_origin_choices_opt_in_requires_strict_single_sku_and_warehouse(api, session, monkeypatch):
    organization_id, sku_id, archived_id, warehouse, _ = await _native_seed(api, session)
    await _grant_catalog_access(session, organization_id, [warehouse["id"]])
    gateway = api._transport.app.state.core.services.wms_reservations
    from unittest.mock import AsyncMock

    spy = AsyncMock()
    monkeypatch.setattr(gateway, "catalog_origin_choices", spy)
    cases = [
        ({"expected_organization_id": organization_id, "expected_organization_revision": 1,
          "sku_ids": [sku_id], "include_origin_choices": True}, 422),
        (_choice_body(organization_id, sku_id, None, include=True), 422),
        (_choice_body(organization_id, sku_id, warehouse, include=False, include_metadata=True), 422),
        (_choice_body(organization_id, sku_id, None, include=True, include_metadata=True), 422),
        ({**_choice_body(organization_id, sku_id, warehouse, include=True),
          "sku_ids": [sku_id, archived_id]}, 422),
        ({**_choice_body(organization_id, sku_id, warehouse, include=True, include_metadata=True),
          "sku_ids": [sku_id, archived_id]}, 422),
        ({**_choice_body(organization_id, sku_id, warehouse), "include_origin_choices": 1}, 422),
        ({**_choice_body(organization_id, sku_id, warehouse), "include_origin_choices": "true"}, 422),
        ({**_choice_body(organization_id, sku_id, warehouse, include=True), "include_origin_metadata": 1}, 422),
        ({**_choice_body(organization_id, sku_id, warehouse, include=True), "include_origin_metadata": "true"}, 422),
    ]
    for body, expected_status in cases:
        response = await api.post("/sales/catalog-availability", json=body)
        assert response.status_code == expected_status, response.text
    spy.assert_not_awaited()


async def test_catalog_origin_choices_legacy_warehouse_is_explicitly_uncertified(api, session):
    organization_id, sku_id, _, warehouse, _ = await _native_seed(api, session)
    await _grant_catalog_access(session, organization_id, [warehouse["id"]])
    response = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, warehouse, include=True, include_metadata=True),
    )
    assert response.status_code == 200, response.text
    choices = response.json()["origin_choices"]
    assert set(choices) == {
        "schema_version", "organization_id", "warehouse_id", "warehouse", "sku_id", "sku_code",
        "policy", "certified", "choices", "digest",
    }
    assert choices["schema_version"] == 1
    assert choices["policy"] == "legacy" and choices["certified"] is False
    assert choices["choices"] == []
    _assert_choice_digest(choices)
    metadata = response.json()["origin_metadata"]
    assert set(metadata) == {"schema_version", "origin_choices_digest", "rows"}
    assert metadata["schema_version"] == 1
    assert metadata["origin_choices_digest"] == choices["digest"]
    assert metadata["rows"] == []
    assert await session.scalar(select(func.count()).select_from(StockMovement)) == 2


async def test_catalog_origin_choices_uses_real_qc_source_and_returns_canonical_free(api, session):
    organization_id, sku_id, _, _, _ = await _native_seed(api, session)
    origin = await _accepted_qc_origin(api, session, organization_id, sku_id, "6.00")
    await _grant_catalog_access(session, organization_id, [origin["warehouse"]["id"]])
    response = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, origin["warehouse"], include=True),
    )
    assert response.status_code == 200, response.text
    choices = response.json()["origin_choices"]
    assert choices["policy"] == "receipt_bound_v1" and choices["certified"] is True
    assert "origin_metadata" not in response.json()
    assert choices["choices"] == [{
        "source_movement_id": origin["source_movement_id"],
        "receipt_line_id": origin["receipt_line_id"], "free": "6.00",
    }]
    legacy_projection = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, origin["warehouse"], include=True, include_metadata=False),
    )
    assert legacy_projection.status_code == 200, legacy_projection.text
    assert legacy_projection.json()["origin_choices"] == choices
    assert "origin_metadata" not in legacy_projection.json()
    assert all("supplier" not in key and "cost" not in key for key in choices)
    _assert_choice_digest(choices)


async def test_catalog_arrival_metadata_v2_preserves_v1_and_does_not_guess_history(api, session):
    organization_id, sku_id, _, _, _ = await _native_seed(api, session)
    first = await _accepted_qc_origin(api, session, organization_id, sku_id, "2.00")
    second = await _accepted_qc_origin(api, session, organization_id, sku_id, "3.00")
    await _grant_catalog_access(session, organization_id, [first["warehouse"]["id"]])
    binding = await session.get(PrimaryReceiptBinding, second["receipt_id"])
    legacy = dict(binding.command)
    legacy.pop("arrival_date")
    await session.execute(update(PrimaryReceiptBinding).where(
        PrimaryReceiptBinding.receipt_id == second["receipt_id"]).values(command=legacy))
    await session.commit()
    body = _choice_body(organization_id, sku_id, first["warehouse"], include=True, include_metadata=True)
    v1 = await api.post("/sales/catalog-availability", json=body)
    v2 = await api.post("/sales/catalog-availability", json={**body, "origin_metadata_version": 2})
    assert v1.status_code == v2.status_code == 200, (v1.text, v2.text)
    assert v1.json()["origin_choices"] == v2.json()["origin_choices"]
    old, new = v1.json()["origin_metadata"], v2.json()["origin_metadata"]
    assert old["schema_version"] == 1 and new["schema_version"] == 2
    assert old["origin_choices_digest"] == new["origin_choices_digest"]
    assert [{k: v for k, v in row.items() if k != "arrival_date"} for row in new["rows"]] == old["rows"]
    by_id = {row["receipt_id"]: row["arrival_date"] for row in new["rows"]}
    assert by_id == {first["receipt_id"]: "2026-11-01", second["receipt_id"]: None}
    legacy["arrival_date"] = "2026-02-30"
    await session.execute(update(PrimaryReceiptBinding).where(
        PrimaryReceiptBinding.receipt_id == second["receipt_id"]).values(command=legacy))
    await session.commit()
    invalid = await api.post("/sales/catalog-availability", json={**body, "origin_metadata_version": 2})
    assert invalid.status_code == 409
    assert (await api.post("/sales/catalog-availability", json=body)).json()["origin_metadata"] == old
    legacy["arrival_date"] = "2026-11-01"
    legacy["warehouse"] = "OTHER"
    await session.execute(update(PrimaryReceiptBinding).where(
        PrimaryReceiptBinding.receipt_id == second["receipt_id"]).values(command=legacy))
    await session.commit()
    wrong_warehouse = await api.post("/sales/catalog-availability", json={**body, "origin_metadata_version": 2})
    assert wrong_warehouse.status_code == 409


async def test_receipt_fixture_grants_actual_request_user(api, session):
    from modules.accounting.models import AccessGrant

    organization_id, sku_id, _, _, _ = await _native_seed(api, session)
    session.add(AccessGrant(organization_id=organization_id, subject="issuer", role="chief"))
    await session.commit()
    api.headers["X-User"] = "issuer"
    origin = await _accepted_qc_origin(api, session, organization_id, sku_id, "2.00")
    issuer = await session.scalar(select(User).where(User.username == "issuer"))
    grant = await session.get(WarehouseEmployeeAccess, (origin["warehouse"]["id"], issuer.employee_id))
    assert grant is not None and grant.can_read is True and grant.can_receive is True


async def test_catalog_origin_metadata_returns_verified_receipt_facts(api, session, monkeypatch):
    organization_id, sku_id, _, _, _ = await _native_seed(api, session)
    first = await _accepted_qc_origin(api, session, organization_id, sku_id, "2.00")
    second = await _accepted_qc_origin(api, session, organization_id, sku_id, "3.00")
    await _grant_catalog_access(session, organization_id, [first["warehouse"]["id"]])
    first_line = await session.get(ReceiptLine, first["receipt_line_id"], populate_existing=True)
    first_receipt = await session.get(Receipt, first["receipt_id"], populate_existing=True)
    first_movement = await session.get(StockMovement, first["source_movement_id"], populate_existing=True)
    second_line = await session.get(ReceiptLine, second["receipt_line_id"], populate_existing=True)
    second_receipt = await session.get(Receipt, second["receipt_id"], populate_existing=True)
    assert first_line is not None and first_receipt is not None and first_movement is not None
    assert second_line is not None and second_receipt is not None
    first_line.batch_ref = ""
    first_movement.batch_ref = ""
    first_receipt.decided_at = None
    expected_rows = {
        first["source_movement_id"]: {
            "source_movement_id": first["source_movement_id"],
            "receipt_line_id": first["receipt_line_id"],
            "receipt_id": first["receipt_id"],
            "receipt_number": first_receipt.number,
            "batch_ref": None,
            "qc_decided_at": None,
        },
        second["source_movement_id"]: {
            "source_movement_id": second["source_movement_id"],
            "receipt_line_id": second["receipt_line_id"],
            "receipt_id": second["receipt_id"],
            "receipt_number": second_receipt.number,
            "batch_ref": second_line.batch_ref or None,
            "qc_decided_at": second_receipt.decided_at.isoformat() if second_receipt.decided_at is not None else None,
        },
    }
    await session.commit()

    join_statements = []

    def capture_metadata_join(_connection, _cursor, statement, _parameters, _context, _executemany):
        if _is_receipt_metadata_join(statement):
            join_statements.append(statement)

    bind = session.get_bind()
    event.listen(bind, "before_cursor_execute", capture_metadata_join)
    try:
        response = await api.post(
            "/sales/catalog-availability",
            json=_choice_body(organization_id, sku_id, first["warehouse"], include=True, include_metadata=True),
        )
    finally:
        event.remove(bind, "before_cursor_execute", capture_metadata_join)
    assert response.status_code == 200, response.text
    assert len(join_statements) == 1
    result = response.json()
    choices = result["origin_choices"]
    metadata = result["origin_metadata"]
    assert choices["policy"] == "receipt_bound_v1" and choices["certified"] is True
    _assert_choice_digest(choices)
    assert set(metadata) == {"schema_version", "origin_choices_digest", "rows"}
    assert metadata["schema_version"] == 1
    assert metadata["origin_choices_digest"] == choices["digest"]

    assert [row["source_movement_id"] for row in metadata["rows"]] == sorted(expected_rows)
    assert metadata["rows"] == [expected_rows[source_id] for source_id in sorted(expected_rows)]
    assert all(set(row) == {
        "source_movement_id", "receipt_line_id", "receipt_id", "receipt_number", "batch_ref", "qc_decided_at",
    } for row in metadata["rows"])

    # Model a controlled foreign-scope source ID in the availability set.
    # The metadata query must apply its real organization join filter and fail closed.
    first_movement = await session.get(StockMovement, first["source_movement_id"], populate_existing=True)
    assert first_movement is not None
    first_movement.organization_id = organization_id + 1
    await session.commit()
    from modules.wms import origin_tracking

    async def availability_with_foreign_source(_session, **_kwargs):
        return {
            first["source_movement_id"]: Decimal("2.00"),
            second["source_movement_id"]: Decimal("3.00"),
        }

    monkeypatch.setattr(origin_tracking, "available_origin_quantities", availability_with_foreign_source)
    foreign_join_statements = []

    def capture_foreign_join(_connection, _cursor, statement, _parameters, _context, _executemany):
        if _is_receipt_metadata_join(statement):
            foreign_join_statements.append(statement)

    event.listen(bind, "before_cursor_execute", capture_foreign_join)
    try:
        foreign_scope = await api.post(
            "/sales/catalog-availability",
            json=_choice_body(organization_id, sku_id, first["warehouse"], include=True, include_metadata=True),
        )
    finally:
        event.remove(bind, "before_cursor_execute", capture_foreign_join)
    assert len(foreign_join_statements) == 1
    assert foreign_scope.status_code == 409, foreign_scope.text
    assert foreign_scope.json()["detail"] == "Связь источника и приёмки требует сверки"


async def test_catalog_origin_metadata_rejects_inconsistent_batch_binding(api, session):
    organization_id, sku_id, _, _, _ = await _native_seed(api, session)
    origin = await _accepted_qc_origin(api, session, organization_id, sku_id, "4.00")
    await _grant_catalog_access(session, organization_id, [origin["warehouse"]["id"]])
    movement = await session.get(StockMovement, origin["source_movement_id"], populate_existing=True)
    assert movement is not None
    movement.batch_ref = "INCONSISTENT-SYNTHETIC-BATCH"
    await session.commit()

    response = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, origin["warehouse"], include=True, include_metadata=True),
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Метаданные приёмки требуют сверки"


async def test_catalog_origin_choices_keeps_proved_empty_zero_and_sorted_rows(api, session, monkeypatch):
    organization_id, sku_id, _, _, _ = await _native_seed(api, session)
    from modules.wms import origin_tracking

    warehouse = await _strict_warehouse(session, organization_id)
    await _grant_catalog_access(session, organization_id, [warehouse["id"]])
    empty = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, warehouse, include=True, include_metadata=True),
    )
    assert empty.status_code == 200, empty.text
    assert empty.json()["origin_choices"]["certified"] is True
    assert empty.json()["origin_choices"]["choices"] == []
    assert empty.json()["origin_metadata"]["rows"] == []
    assert empty.json()["origin_metadata"]["origin_choices_digest"] == empty.json()["origin_choices"]["digest"]
    _assert_choice_digest(empty.json()["origin_choices"])

    first = await _accepted_qc_origin(api, session, organization_id, sku_id, "2.00")
    second = await _accepted_qc_origin(api, session, organization_id, sku_id, "3.00")
    actual = await origin_tracking.available_origin_quantities(
        session, organization_id=organization_id, warehouse_id=warehouse["id"],
        warehouse=warehouse["name"], sku_code=first["sku_code"],
    )
    assert actual == {
        first["source_movement_id"]: Decimal("2.00"),
        second["source_movement_id"]: Decimal("3.00"),
    }

    async def after_reservation(_session, **_kwargs):
        return {
            second["source_movement_id"]: Decimal("0.00"),
            first["source_movement_id"]: Decimal("0.50"),
        }

    monkeypatch.setattr(origin_tracking, "available_origin_quantities", after_reservation)
    response = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, warehouse, include=True, include_metadata=True),
    )
    assert response.status_code == 200, response.text
    choices = response.json()["origin_choices"]["choices"]
    assert [row["source_movement_id"] for row in choices] == sorted([
        first["source_movement_id"], second["source_movement_id"],
    ])
    assert choices == [
        {"source_movement_id": first["source_movement_id"],
         "receipt_line_id": first["receipt_line_id"], "free": "0.50"},
        {"source_movement_id": second["source_movement_id"],
         "receipt_line_id": second["receipt_line_id"], "free": "0.00"},
    ]
    _assert_choice_digest(response.json()["origin_choices"])
    metadata = response.json()["origin_metadata"]
    assert metadata["origin_choices_digest"] == response.json()["origin_choices"]["digest"]
    assert [row["source_movement_id"] for row in metadata["rows"]] == sorted(actual)
    assert {row["source_movement_id"]: row["receipt_line_id"] for row in metadata["rows"]} == {
        first["source_movement_id"]: first["receipt_line_id"],
        second["source_movement_id"]: second["receipt_line_id"],
    }


async def test_catalog_origin_choices_preserves_acl_warehouse_and_context_gates(api, session, monkeypatch):
    organization_id, sku_id, _, warehouse, foreign = await _native_seed(api, session)
    await _grant_catalog_access(session, organization_id, [warehouse["id"]])
    denied = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, warehouse, include=True, include_metadata=True),
        headers={"X-User": "outsider", "X-User-Roles": "viewer"},
    )
    assert denied.status_code == 403
    stale = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, warehouse, include=True, include_metadata=True, revision=2),
    )
    assert stale.status_code == 409
    foreign_warehouse = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, foreign, include=True, include_metadata=True),
    )
    assert foreign_warehouse.status_code == 403

    strict_warehouse = await _strict_warehouse(session, organization_id)
    await _grant_catalog_access(session, organization_id, [strict_warehouse["id"]])
    import modules.sales.routes as sales_routes

    original = sales_routes.current_instance
    calls = 0

    async def stale_final_context(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = await original(*args, **kwargs)
        return {**result, "revision": 2} if calls == 3 else result

    monkeypatch.setattr(sales_routes, "current_instance", stale_final_context)
    response = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, strict_warehouse, include=True, include_metadata=True),
    )
    assert response.status_code == 409 and calls >= 3, response.text


async def test_catalog_origin_choices_unknown_history_fails_closed(api, session):
    organization_id, sku_id, _, _, _ = await _native_seed(api, session)
    origin = await _accepted_qc_origin(api, session, organization_id, sku_id, "4.00")
    await _grant_catalog_access(session, organization_id, [origin["warehouse"]["id"]])
    session.add(StockMovement(
        organization_id=None, sku_code=origin["sku_code"], warehouse=origin["warehouse"]["name"],
        kind="out", qty=Decimal("0.01"), reason="shipment",
    ))
    await session.commit()
    movement_count = await session.scalar(select(func.count()).select_from(StockMovement))
    response = await api.post(
        "/sales/catalog-availability",
        json=_choice_body(organization_id, sku_id, origin["warehouse"], include=True, include_metadata=True),
    )
    assert response.status_code == 409, response.text
    assert "origin_choices" not in response.json()
    assert await session.scalar(select(func.count()).select_from(StockMovement)) == movement_count


async def test_catalog_origin_choices_read_failure_rolls_back_caller_transaction(api, session, monkeypatch):
    organization_id, sku_id, _, _, _ = await _native_seed(api, session)
    warehouse = await _strict_warehouse(session, organization_id)
    await _grant_catalog_access(session, organization_id, [warehouse["id"]])
    gateway = api._transport.app.state.core.services.wms_reservations
    rollback_events = []
    listeners = []

    async def fail_read(read_session, *_args, **_kwargs):
        probe = StockMovement(
            organization_id=organization_id, sku_code="ROLLBACK-PROBE", warehouse="MAIN",
            kind="in", qty=Decimal("1.00"), reason="receipt", doc_ref="origin-read-rollback",
        )
        read_session.add(probe)
        await read_session.flush()
        assert await read_session.scalar(select(func.count()).select_from(StockMovement).where(
            StockMovement.doc_ref == "origin-read-rollback")) == 1

        def rolled_back(_sync_session):
            rollback_events.append(True)

        sync_session = read_session.sync_session
        event.listen(sync_session, "after_rollback", rolled_back)
        listeners.append((sync_session, rolled_back))
        raise HTTPException(409, "Origin proof requires reconciliation")

    monkeypatch.setattr(gateway, "catalog_origin_choices", fail_read)
    try:
        response = await api.post(
            "/sales/catalog-availability",
            json=_choice_body(organization_id, sku_id, warehouse, include=True, include_metadata=True),
        )
    finally:
        for sync_session, listener in listeners:
            event.remove(sync_session, "after_rollback", listener)
    assert response.status_code == 409, response.text
    assert rollback_events == [True]
    factory = api._transport.app.state.core.services.db.session_factory
    async with factory() as verifier:
        assert await verifier.scalar(select(func.count()).select_from(StockMovement).where(
            StockMovement.doc_ref == "origin-read-rollback")) == 0
