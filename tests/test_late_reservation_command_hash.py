import hashlib
import json
from decimal import Decimal

import pytest
from fastapi import HTTPException

from modules.sales.invoice_late_reservation import (
    LateReservationInput,
    _verify_late_wms_command,
    late_reservation_request,
)
from modules.wms.invoice_reservations import (
    InvoiceReservation,
    _allocation_rows_for_origin_policy,
    _digest,
    _origin_command,
    _reservation_identity,
    reservation_snapshot_digest,
)
from modules.wms.origin_tracking import frozen_origin_policy, origin_policy_payload

ORG_ID = 410
DOCUMENT_ID = 812
DOCUMENT_VERSION = 1
CONTENT_SHA256 = "a" * 64


def test_late_reservation_hash_is_stable_for_reordered_allocations_and_bound_to_identity():
    raw = {
        "organization_id": 7, "expected_document_version": 2,
        "expected_content_sha256": "a" * 64, "request_key": "test-key",
        "allocations": [{"line_no": 2, "warehouse": "B", "qty": "1"},
                        {"line_no": 1, "warehouse": "A", "qty": "2"}],
        "evidence": "Склад проверен", "journal_complete": True,
    }
    body, digest = late_reservation_request(11, 13, LateReservationInput.model_validate(raw))
    expected = {**raw, "allocations": [{"line_no": 1, "warehouse": "A", "qty": "2.00"},
                                         {"line_no": 2, "warehouse": "B", "qty": "1.00"}]}
    expected_hash = hashlib.sha256(json.dumps({"deal_id": 11, "document_id": 13, **expected},
                                            sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    assert body == expected
    assert digest == expected_hash
    assert late_reservation_request(11, 13, LateReservationInput.model_validate({**raw, "allocations": list(reversed(raw["allocations"]))}))[1] == digest
    assert late_reservation_request(11, 14, LateReservationInput.model_validate(raw))[1] != digest
    assert late_reservation_request(11, 13, LateReservationInput.model_validate({**raw, "evidence": "Другое"}))[1] != digest


def test_late_reservation_hash_preserves_receipt_bound_sources():
    raw = {
        "organization_id": 7, "expected_document_version": 2, "expected_content_sha256": "a" * 64,
        "request_key": "test-key", "evidence": "Проверено", "journal_complete": True,
        "allocations": [{"line_no": 1, "warehouse": "A", "qty": "2.00", "origin_slices": [
            {"source_movement_id": 41, "receipt_line_id": 51, "qty": "2.00"}]}],
    }
    body, digest = late_reservation_request(11, 13, LateReservationInput.model_validate(raw))
    assert body == raw
    changed = {**raw, "allocations": [{**raw["allocations"][0], "origin_slices": [
        {"source_movement_id": 42, "receipt_line_id": 52, "qty": "2.00"}]}]}
    assert late_reservation_request(11, 13, LateReservationInput.model_validate(changed))[1] != digest


def _late_receipt_case():
    source = {
        "organization_id": ORG_ID,
        "document_id": DOCUMENT_ID,
        "version": DOCUMENT_VERSION,
        "content_sha256": CONTENT_SHA256,
        "lines": [{"line_no": 1, "sku_code": "SKU-A", "qty": "2.00"}],
    }
    data = LateReservationInput.model_validate({
        "organization_id": ORG_ID,
        "request_key": "late-reservation-integrity-test",
        "expected_document_version": DOCUMENT_VERSION,
        "expected_content_sha256": CONTENT_SHA256,
        "allocations": [
            {"line_no": 1, "warehouse": "W-A", "qty": "1.25", "origin_slices": [
                {"source_movement_id": 11, "receipt_line_id": 21, "qty": "0.50"},
                {"source_movement_id": 12, "receipt_line_id": 22, "qty": "0.75"},
            ]},
            {"line_no": 1, "warehouse": "W-B", "qty": "0.75"},
        ],
        "evidence": "Journal checked",
        "journal_complete": True,
    })
    base_rows = []
    for allocation in sorted(data.allocations, key=lambda row: (row.line_no, row.warehouse)):
        warehouse_hash = hashlib.sha256(allocation.warehouse.encode()).hexdigest()[:32]
        base_rows.append({
            "line_no": allocation.line_no,
            "sku_code": "SKU-A",
            "warehouse": allocation.warehouse,
            "qty": format(Decimal(allocation.qty), ".2f"),
            "source": f"invoice:{DOCUMENT_ID}:1:{warehouse_hash}",
        })

    policy = frozen_origin_policy({
        "version": 1,
        "warehouses": [
            {"warehouse_id": 701, "name": "W-A", "mode": "receipt_bound_v1"},
            {"warehouse_id": 702, "name": "W-B", "mode": "legacy"},
        ],
    }, {row["warehouse"] for row in base_rows})
    allocations = _allocation_rows_for_origin_policy(data, base_rows, policy)
    command = _origin_command(data, source, ORG_ID, allocations, policy)
    snapshot = {
        "document_id": DOCUMENT_ID,
        "organization_id": ORG_ID,
        "version": DOCUMENT_VERSION,
        "content_sha256": CONTENT_SHA256,
        "allocations": allocations,
        "evidence": data.evidence,
        "origin_policy": origin_policy_payload(policy),
        "command": command,
        "command_digest": _digest(command),
    }
    reservation = InvoiceReservation(
        document_id=DOCUMENT_ID,
        organization_id=ORG_ID,
        digest=reservation_snapshot_digest(snapshot),
        snapshot=snapshot,
        execution_modes={row["warehouse"]: True for row in base_rows},
        actor="late-reservation-test",
    )
    return source, data, reservation


def test_late_reservation_reconcile_rejects_self_consistent_basis_and_warehouse_drift():
    source, data, reservation = _late_receipt_case()

    assert _verify_late_wms_command(reservation, ORG_ID, source, data) is None

    changed_basis = _late_receipt_case()[2]
    changed_basis.snapshot["evidence"] = "Changed stored evidence"
    changed_basis.snapshot["command"]["evidence"] = "Changed stored evidence"
    changed_basis.snapshot["command_digest"] = _digest(changed_basis.snapshot["command"])
    changed_basis.digest = reservation_snapshot_digest(changed_basis.snapshot)
    assert changed_basis.snapshot["command_digest"] == _digest(changed_basis.snapshot["command"])
    assert changed_basis.digest == reservation_snapshot_digest(changed_basis.snapshot)
    with pytest.raises(HTTPException) as basis_error:
        _verify_late_wms_command(changed_basis, ORG_ID, source, data)
    assert basis_error.value.status_code == 409

    changed_policy = _late_receipt_case()[2]
    policy_row = next(
        row for row in changed_policy.snapshot["origin_policy"]["warehouses"]
        if row["name"] == "W-A"
    )
    policy_row["warehouse_id"] += 1
    changed_policy.snapshot["command"]["origin_policy"] = changed_policy.snapshot["origin_policy"]
    changed_policy.snapshot["command_digest"] = _digest(changed_policy.snapshot["command"])
    changed_policy.digest = reservation_snapshot_digest(changed_policy.snapshot)

    physical_allocation = changed_policy.snapshot["allocations"][0]
    assert physical_allocation["warehouse_id"] == 701
    assert policy_row["warehouse_id"] != physical_allocation["warehouse_id"]
    assert changed_policy.snapshot["command_digest"] == _digest(changed_policy.snapshot["command"])
    assert changed_policy.digest == reservation_snapshot_digest(changed_policy.snapshot)

    with pytest.raises(HTTPException) as wms_error:
        _reservation_identity(changed_policy, ORG_ID, source)
    assert wms_error.value.status_code == 409
    assert wms_error.value.detail == "reservation_origin_allocation_corrupt"

    with pytest.raises(HTTPException) as sales_error:
        _verify_late_wms_command(changed_policy, ORG_ID, source, data)
    assert sales_error.value.status_code == 409
    assert isinstance(sales_error.value.__cause__, HTTPException)
    assert sales_error.value.__cause__.detail == "reservation_origin_allocation_corrupt"
