"""New receipt facts and legacy replay; synthetic data only."""
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select, update

from modules.wms.models import WarehouseDirectory, WarehouseEmployeeAccess
from modules.wms.primary_receipts import (
    PrimaryReceiptBinding,
    PrimaryReceiptCommand,
    create_from_primary,
)
from tests.test_wms_primary_receipts import setup


def command(**changes):
    payload = {"request_key": str(uuid4()), "expected_version": 1, "warehouse_id": 1,
               "warehouse": "Main", "evidence": "Synthetic mapping",
               "arrival_date": "2026-11-10", "lines": [{"position": 1, "sku_code": "WAREHOUSE-SKU", "quantity": "1.00"}]}
    payload.update(changes)
    return PrimaryReceiptCommand.model_validate(payload)


@pytest.mark.parametrize("value", ["2026-02-30", "20261110", "2026-11-10T09:00:00", 20261110])
def test_invalid_arrival_dates_are_rejected(value):
    with pytest.raises(ValidationError):
        command(arrival_date=value)


async def test_new_receipt_requires_date_and_reason_for_different_warehouse(api, session, services):
    org, source, core, user, _ = await setup(api, session, services)
    with pytest.raises(ValueError, match="arrival date"):
        await create_from_primary(session, core, user, org, source, command(arrival_date=None))
    with pytest.raises(ValueError, match="Explain the change"):
        await create_from_primary(session, core, user, org, source, command())
    saved = await create_from_primary(session, core, user, org, source, command(warehouse_change_reason="Фактическая разгрузка"))
    assert saved.command["arrival_date"] == "2026-11-10"
    assert saved.command["warehouse_change_reason"] == "Фактическая разгрузка"


async def test_legacy_command_replays_without_invented_date(api, session, services):
    org, source, core, user, _ = await setup(api, session, services, source_warehouse="Main")
    new = command()
    saved = await create_from_primary(session, core, user, org, source, new)
    await session.commit()
    receipt_id = saved.receipt_id
    legacy = saved.command.copy()
    legacy.pop("arrival_date")
    await session.execute(update(PrimaryReceiptBinding).where(PrimaryReceiptBinding.receipt_id == receipt_id).values(command=legacy))
    await session.commit()
    session.expire_all()
    repeated = await create_from_primary(session, core, user, org, source, PrimaryReceiptCommand.model_validate(legacy))
    assert repeated.command == legacy
    assert "arrival_date" not in repeated.command
    assert repeated.receipt_id == receipt_id


async def test_http_response_confirms_date_and_new_receipt_rejects_missing_date(api, session, services):
    org, source, _, _, _ = await setup(api, session, services, source_warehouse="Main")
    path = f"/wms/organizations/{org}/primary-receipts/{source}"
    without_date = command(arrival_date=None).model_dump(mode="json")
    rejected = await api.post(path, json=without_date)
    assert rejected.status_code == 409
    assert "arrival date" in rejected.json()["detail"]
    chosen = command().model_dump(mode="json")
    created = await api.post(path, json=chosen)
    assert created.status_code == 201, created.text
    assert created.json()["arrival_date"] == "2026-11-10"
    assert created.json()["warehouse_change_reason"] is None
    replay = await api.post(path, json=chosen)
    assert replay.json() == created.json()


async def test_revoked_receive_grant_blocks_new_and_replayed_receipt(api, session, services):
    org, source, core, user, _ = await setup(api, session, services, source_warehouse="Main")
    chosen = command()
    saved = await create_from_primary(session, core, user, org, source, chosen)
    receipt_id = saved.receipt_id
    await session.commit()
    grant = await session.scalar(select(WarehouseEmployeeAccess).where(WarehouseEmployeeAccess.warehouse_id == 1))
    grant.can_receive = False
    grant.can_select = True
    grant.can_reserve = True
    grant.can_ship = True
    await session.commit()
    for attempted in (chosen, command()):
        with pytest.raises(HTTPException) as denied:
            await create_from_primary(session, core, user, org, source, attempted)
        assert denied.value.status_code == 403
    qc = await api.post(f"/wms/receipts/{receipt_id}/qc", json={"expected_revision": "0" * 64, "decisions": []})
    accepted = await api.post(f"/wms/receipts/{receipt_id}/accept")
    assert qc.status_code == 403
    assert accepted.status_code == 403
    grant.can_receive = True
    await session.commit()
    repeated = await create_from_primary(session, core, user, org, source, chosen)
    assert repeated.receipt_id == receipt_id


async def test_receiving_permission_is_specific_to_the_actual_warehouse(api, session, services):
    org, source, core, user, _ = await setup(api, session, services, source_warehouse="Main")
    other = WarehouseDirectory(organization_id=org, name="Other", title="Other", created_by=user.username)
    session.add(other)
    await session.flush()
    other_id = other.id
    main_grant = await session.scalar(select(WarehouseEmployeeAccess).where(WarehouseEmployeeAccess.warehouse_id == 1))
    session.add(WarehouseEmployeeAccess(employee_id=main_grant.employee_id, warehouse_id=other_id,
                                        can_read=True, can_ship=True, can_receive=False))
    await session.commit()
    chosen = command(warehouse="Other", warehouse_id=other_id, warehouse_change_reason="Другая разгрузка")
    with pytest.raises(HTTPException) as denied:
        await create_from_primary(session, core, user, org, source, chosen)
    assert denied.value.status_code == 403
    grant = await session.scalar(select(WarehouseEmployeeAccess).where(WarehouseEmployeeAccess.warehouse_id == other_id))
    grant.can_receive = True
    await session.commit()
    saved = await create_from_primary(session, core, user, org, source, chosen)
    assert saved.command["warehouse_id"] == other_id
