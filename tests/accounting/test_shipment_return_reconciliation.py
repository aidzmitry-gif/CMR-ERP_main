from datetime import date
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from modules.accounting.service import AccountingError
from modules.accounting.shipment_return_reconciliation import (
    ReconciliationCommand,
    _build_coverage,
    unknown_lots,
)
from tests.accounting.conftest import book, db  # noqa: F401


def _basis():
    return {
        "act_id": 41,
        "act_digest": "a" * 64,
        "lines": [
            {"line_no": 1, "unit": "шт", "lots": [
                {"line_source": "shipment-line-1", "lot": "LOT-A", "receipt_line_id": 101,
                 "shipped_quantity": "5", "original_cogs_byn": "50.00"},
            ]},
            {"line_no": 2, "unit": "кг", "lots": [
                {"line_source": "shipment-line-2", "lot": "LOT-B", "receipt_line_id": 202,
                 "shipped_quantity": "2.5", "original_cogs_byn": "25.00"},
            ]},
        ],
    }


def _command(*, lots=None, **changes):
    command = {
        "request_key": str(uuid4()),
        "expected_previous_record_id": None,
        "act_digest": "a" * 64,
        "cutoff_date": "2026-09-10",
        "attestation_reason": "Сверено с актами возврата за дату среза",
        "evidence_refs": ["return-act:RA-2026-09-10"],
        "lots": lots or [
            {"line_source": "shipment-line-1", "lot": "LOT-A", "receipt_line_id": 101,
             "confirmed_return_quantity": "0"},
            {"line_source": "shipment-line-2", "lot": "LOT-B", "receipt_line_id": 202,
             "confirmed_return_quantity": "1.25"},
        ],
    }
    command.update(changes)
    return ReconciliationCommand.model_validate(command)


def test_unknown_history_is_distinct_from_explicit_zero_and_positive_return():
    basis = _basis()
    unknown = unknown_lots(basis)
    assert [row["quantity_status"] for row in unknown] == ["unknown", "unknown"]
    assert [row["confirmed_return_quantity"] for row in unknown] == [None, None]
    assert [row["documentary_remaining_quantity"] for row in unknown] == [None, None]

    covered = _build_coverage(basis, _command(), date(2026, 9, 1), today=date(2026, 11, 18))
    assert covered == [
        {"line_source": "shipment-line-1", "lot": "LOT-A", "receipt_line_id": 101,
         "shipped_quantity": "5", "confirmed_return_quantity": "0",
         "documentary_remaining_quantity": "5", "quantity_status": "confirmed"},
        {"line_source": "shipment-line-2", "lot": "LOT-B", "receipt_line_id": 202,
         "shipped_quantity": "2.5", "confirmed_return_quantity": "1.25",
         "documentary_remaining_quantity": "1.25", "quantity_status": "confirmed"},
    ]


@pytest.mark.parametrize("changes", [
    {"act_digest": "b" * 64},
    {"cutoff_date": "2026-08-31"},
    {"cutoff_date": "2026-11-19"},
])
def test_wrong_act_or_cutoff_is_rejected(changes):
    with pytest.raises(AccountingError):
        _build_coverage(_basis(), _command(**changes), date(2026, 9, 1), today=date(2026, 11, 18))


@pytest.mark.parametrize("lot_change", [
    {"line_source": "other-line"},
    {"lot": "NOT-IN-ACT"},
    {"receipt_line_id": 999},
])
def test_wrong_exact_lot_identity_is_rejected(lot_change):
    lots = _command().model_dump(mode="json")["lots"]
    lots[0].update(lot_change)
    with pytest.raises(AccountingError):
        _build_coverage(_basis(), _command(lots=lots), date(2026, 9, 1), today=date(2026, 11, 18))


def test_missing_lot_is_not_inferred_as_zero_and_return_cannot_exceed_shipment():
    lots = _command().model_dump(mode="json")["lots"]
    with pytest.raises(AccountingError, match="каждой партии"):
        _build_coverage(_basis(), _command(lots=lots[:1]), date(2026, 9, 1), today=date(2026, 11, 18))

    lots[0]["confirmed_return_quantity"] = "5.01"
    with pytest.raises(AccountingError, match="превышает"):
        _build_coverage(_basis(), _command(lots=lots), date(2026, 9, 1), today=date(2026, 11, 18))


@pytest.mark.parametrize("quantity", [0, 0.5, "1e2", "-1", "1.0000001"])
def test_quantity_boundary_requires_exact_nonnegative_decimal_string(quantity):
    lots = _command().model_dump(mode="json")["lots"]
    lots[0]["confirmed_return_quantity"] = quantity
    with pytest.raises(ValidationError):
        _command(lots=lots)


def test_fractional_piece_return_is_rejected():
    lots = _command().model_dump(mode="json")["lots"]
    lots[0]["confirmed_return_quantity"] = "0.5"
    with pytest.raises(AccountingError, match="целым"):
        _build_coverage(_basis(), _command(lots=lots), date(2026, 9, 1), today=date(2026, 11, 18))


def test_complete_coverage_supports_more_than_300_exact_lots():
    basis = {"act_digest": "a" * 64, "lines": [{"unit": "кг", "lots": [
        {"line_source": f"shipment-line-{idx}", "lot": f"LOT-{idx}", "receipt_line_id": idx,
         "shipped_quantity": "1", "original_cogs_byn": "1.00"}
        for idx in range(1, 302)
    ]}]}
    command = _command(lots=[
        {"line_source": f"shipment-line-{idx}", "lot": f"LOT-{idx}", "receipt_line_id": idx,
         "confirmed_return_quantity": "0"}
        for idx in range(1, 302)
    ])
    assert len(_build_coverage(basis, command, date(2026, 9, 1), today=date(2026, 11, 18))) == 301


@pytest.mark.parametrize("references", [["   "], ["x" * 501], [" evidence ", "evidence"]])
def test_evidence_references_are_nonblank_bounded_and_unique_after_trim(references):
    with pytest.raises(ValidationError):
        _command(evidence_refs=references)


async def test_history_read_freezes_the_head_before_a_concurrent_first_insert(db, book):  # noqa: F811
    from modules.accounting.models import Entry, ShipmentAccountingReceipt
    from modules.accounting.shipment_return_reconciliation import (
        ShipmentReturnReconciliation,
        read_history,
    )

    org_id, policy_id = book
    source_key = str(uuid4())
    source = f"wms:physical-shipment:{org_id}:{source_key}"
    entry = Entry(
        organization_id=org_id, source=source, source_version=1, operation="manual",
        document_date=date(2026, 9, 1), operation_date=date(2026, 9, 1), posting_date=date(2026, 9, 1),
        policy_id=policy_id, rule_version="test-v1", explanation="Synthetic anchor",
        opening=False, correction_of=None, digest="c" * 64, actor="tester",
    )
    db.add(entry)
    await db.flush()
    act_snapshot = {"operation_date": "2026-09-01", "lines": []}
    db.add(ShipmentAccountingReceipt(
        organization_id=org_id, source=source, act_digest="a" * 64, command={}, basis_digest="b" * 64,
        snapshot={"act": {"digest": "a" * 64, "snapshot": act_snapshot}, "pages": []},
        anchor_entry_id=entry.id, actor="tester",
    ))
    await db.flush()
    receipt_id = await db.scalar(
        select(ShipmentAccountingReceipt.id).where(
            ShipmentAccountingReceipt.source == source,
        )
    )
    basis = {"act_digest": "a" * 64, "lines": [{"unit": "шт", "lots": [
        {"line_source": "line-1", "lot": "LOT-1", "receipt_line_id": 1, "shipped_quantity": "2"},
    ]}]}

    async def insert_after_head_read():
        db.add(ShipmentReturnReconciliation(
            organization_id=org_id, shipment_receipt_id=receipt_id, source=source,
            request_key=str(uuid4()), request_digest="d" * 64, previous_record_id=None,
            previous_record_digest=None, issue_date=date(2026, 9, 1), cutoff_date=date(2026, 9, 2),
            act_digest="a" * 64, anchor_entry_id=entry.id, ledger_basis_digest="b" * 64,
            actor="tester", snapshot={"source_key": source_key, "act_id": 1,
                                      "attestation_reason": "synthetic", "evidence_refs": ["doc:1"],
                                      "coverage": []},
            record_digest="e" * 64,
        ))
        await db.flush()

    class InterleavingSession:
        inserted = False

        async def scalar(self, statement):
            value = await db.scalar(statement)
            if not self.inserted:
                self.inserted = True
                await insert_after_head_read()
            return value

        async def scalars(self, statement):
            return await db.scalars(statement)

    result = await read_history(
        InterleavingSession(), org_id, {"source_key": source_key}, basis,
    )
    assert result["status"] == "unknown"
    assert result["selected_record"] is None
    assert result["records"] == []
    assert result["unknown_lots"][0]["documentary_remaining_quantity"] is None
