import hashlib
import json

from modules.sales.invoice_late_reservation import LateReservationInput, late_reservation_request


def test_late_reservation_hash_is_stable_for_reordered_allocations_and_bound_to_identity():
    raw = {
        "organization_id": 7, "expected_document_version": 2,
        "expected_content_sha256": "a" * 64, "request_key": "reservation-key-1",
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
        "request_key": "reservation-key-2", "evidence": "Проверено", "journal_complete": True,
        "allocations": [{"line_no": 1, "warehouse": "A", "qty": "2.00", "origin_slices": [
            {"source_movement_id": 41, "receipt_line_id": 51, "qty": "2.00"}]}],
    }
    body, digest = late_reservation_request(11, 13, LateReservationInput.model_validate(raw))
    assert body == raw
    changed = {**raw, "allocations": [{**raw["allocations"][0], "origin_slices": [
        {"source_movement_id": 42, "receipt_line_id": 52, "qty": "2.00"}]}]}
    assert late_reservation_request(11, 13, LateReservationInput.model_validate(changed))[1] != digest
