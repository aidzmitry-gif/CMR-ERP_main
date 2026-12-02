from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from modules.wms.return_quality import (
    ReturnQualityDecisionCommand,
    ReturnQualityLineCommand,
    _split_units,
)


def _line(**changes):
    value = {
        "intake_line_id": 11,
        "line_source": "invoice:line:1",
        "lot": "BATCH-A",
        "receipt_line_id": 41,
        "source_movement_id": 57,
        "expected_quantity": "1.00",
        "ready_for_available_stock_quantity": "0.50",
        "rework_quantity": "0.50",
        "return_to_supplier_quantity": "0",
        "writeoff_quantity": "0",
    }
    return {**value, **changes}


def _command(lines):
    return {
        "request_key": str(uuid4()),
        "warehouse_id": 9,
        "expected_intake_digest": "a" * 64,
        "expected_state": "pending",
        "decision_reason": "Проведена проверка состояния",
        "evidence_refs": ["quality-act:QA-1"],
        "lines": lines,
    }


def test_quality_requires_explicit_complete_line_set_and_nonnegative_splits():
    parsed = ReturnQualityDecisionCommand.model_validate(_command([_line()]))
    assert parsed.lines[0].expected_quantity == 1

    with pytest.raises(ValidationError):
        ReturnQualityDecisionCommand.model_validate(_command([_line(writeoff_quantity="-0.01")]))
    with pytest.raises(ValidationError):
        ReturnQualityDecisionCommand.model_validate(_command([_line(), _line()]))
    with pytest.raises(ValidationError):
        ReturnQualityDecisionCommand.model_validate(_command([_line(ready_for_available_stock_quantity="0.501")]))


def test_quality_splits_allow_fractional_kg_but_not_fractional_pieces():
    line = ReturnQualityLineCommand.model_validate(_line())
    assert _split_units(line, "кг") == (500_000, 500_000, 0, 0)
    with pytest.raises(HTTPException) as denied:
        _split_units(line, "шт")
    assert denied.value.status_code == 422


def test_quality_keeps_all_formal_outcomes_as_explicit_exact_split():
    line = ReturnQualityLineCommand.model_validate(_line(
        expected_quantity="4.00",
        ready_for_available_stock_quantity="1.00",
        rework_quantity="1.00",
        return_to_supplier_quantity="1.00",
        writeoff_quantity="1.00",
    ))
    assert sum(_split_units(line, "шт")) == 4_000_000
