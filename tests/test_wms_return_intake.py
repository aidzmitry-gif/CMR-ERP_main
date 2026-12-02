from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from modules.wms.return_intake import (
    ReturnIntakeCommand,
    _baseline_map,
    _basis_lots,
    _readable_identities,
    _validate_cutover,
)


def _command(**changes):
    body = {
        "request_key": str(uuid4()),
        "expected_previous_intake_id": None,
        "warehouse_id": 9,
        "act_digest": "a" * 64,
        "custody_reference": "  контрольная бирка RMA-1  ",
        "evidence_refs": ["  intake-photo:RMA-1  "],
        "baseline_record_id": 8,
        "baseline_record_digest": "b" * 64,
        "lots": [{
            "line_source": "invoice:line:1",
            "lot": "BATCH-A",
            "receipt_line_id": 41,
            "accepted_quantity": "1.25",
        }],
    }
    return {**body, **changes}


def test_command_requires_positive_exact_quantity_and_references():
    parsed = ReturnIntakeCommand.model_validate(_command())
    assert parsed.custody_reference == "контрольная бирка RMA-1"
    assert parsed.evidence_refs == ["intake-photo:RMA-1"]

    with pytest.raises(ValidationError):
        ReturnIntakeCommand.model_validate(_command(lots=[{
            "line_source": "invoice:line:1", "lot": "BATCH-A",
            "receipt_line_id": 41, "accepted_quantity": "0",
        }]))
    with pytest.raises(ValidationError):
        ReturnIntakeCommand.model_validate(_command(lots=[{
            "line_source": "invoice:line:1", "lot": "BATCH-A",
            "receipt_line_id": 41, "accepted_quantity": "1.001",
        }]))
    with pytest.raises(ValidationError):
        ReturnIntakeCommand.model_validate(_command(baseline_record_digest=None))
    with pytest.raises(ValidationError):
        ReturnIntakeCommand.model_validate(_command(custody_reference="   "))


def test_basis_uses_authoritative_original_return_basis_shape():
    # `sku` belongs to the enclosing line in shipment_return_basis.original_basis.
    basis = {
        "lines": [{
            "sku": "SKU-1",
            "unit": "шт",
            "lots": [{
                "line_source": "invoice:line:1",
                "lot": "BATCH-A",
                "receipt_line_id": 41,
                "source_movement_id": 57,
                "warehouse_id": 9,
                "warehouse": "NATIVE",
                "shipped_quantity": "4",
            }],
        }],
    }
    expected, facts = _basis_lots(basis)
    identity = ("invoice:line:1", "BATCH-A", 41)
    assert expected[identity]["sku_code"] == "SKU-1"
    assert facts["shipped"][identity] == 4_000_000
    assert facts["unit"][identity] == "шт"


def test_mixed_warehouse_basis_hides_lots_outside_current_read_scope():
    basis = {
        "lines": [{
            "sku": "SKU-1",
            "unit": "шт",
            "lots": [
                {
                    "line_source": "invoice:line:1", "lot": "VISIBLE", "receipt_line_id": 41,
                    "source_movement_id": 57, "warehouse_id": 9, "warehouse": "VISIBLE-WH",
                    "shipped_quantity": "4",
                },
                {
                    "line_source": "invoice:line:2", "lot": "HIDDEN", "receipt_line_id": 42,
                    "source_movement_id": 58, "warehouse_id": 10, "warehouse": "HIDDEN-WH",
                    "shipped_quantity": "3",
                },
            ],
        }],
    }
    expected, _ = _basis_lots(basis)
    visible = _readable_identities(expected, {"VISIBLE-WH"})
    assert visible == [("invoice:line:1", "VISIBLE", 41)]
    with pytest.raises(HTTPException) as denied:
        _readable_identities(expected, set())
    assert denied.value.status_code == 403


def test_baseline_requires_explicit_complete_zero_and_positive_coverage():
    identities = [
        ("invoice:line:1", "BATCH-A", 41),
        ("invoice:line:2", "BATCH-B", 42),
    ]
    expected = {identity: {} for identity in identities}
    shipped = {identities[0]: 4_000_000, identities[1]: 2_000_000}
    row = SimpleNamespace(snapshot={"coverage": [
        {"line_source": identities[0][0], "lot": identities[0][1], "receipt_line_id": identities[0][2],
         "quantity_status": "confirmed", "shipped_quantity": "4", "confirmed_return_quantity": "0",
         "documentary_remaining_quantity": "4"},
        {"line_source": identities[1][0], "lot": identities[1][1], "receipt_line_id": identities[1][2],
         "quantity_status": "confirmed", "shipped_quantity": "2", "confirmed_return_quantity": "1",
         "documentary_remaining_quantity": "1"},
    ]})
    result = _baseline_map(row, expected, shipped)
    assert result == {identities[0]: 0, identities[1]: 1_000_000}

    row.snapshot["coverage"].pop()
    with pytest.raises(HTTPException, match="каждую исходную партию"):
        _baseline_map(row, expected, shipped)


def test_baseline_cutover_remains_first_intake_date_after_later_receipts():
    first_day = date(2026, 11, 18)
    second_day = date(2026, 11, 19)
    first = SimpleNamespace(accepted_on=first_day, baseline_cutoff_date=first_day)
    second = SimpleNamespace(accepted_on=second_day, baseline_cutoff_date=first_day)
    baseline = SimpleNamespace(cutoff_date=first_day)

    # This is the next (third) intake check: the baseline stays tied to day one.
    assert _validate_cutover(first, second, baseline) == first_day
