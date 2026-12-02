"""Tender deadlines, recorded facts, corrections and ordinary stage writers."""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from modules.sales import tender_submission
from modules.sales.models import DealStageEvent
from modules.sales.tender_submission import TenderEntry
from tests.test_crm_client_contacts import FOREIGN, OWN, setup_client

NOW = datetime(2026, 11, 18, 7, 0, tzinfo=timezone.utc)


async def create_tender(api, session):
    client_id = await setup_client(api, session)
    body = {
        "number": "TENDER-SYN", "title": "Учебный тендер", "counterparty": "Ignored",
        "crm_client_id": client_id, "funnel": "tenders", "stage": "tn_announced",
        "ship_deadline": "2026-12-01", "next_step": "Уточнить результаты",
    }
    response = await api.post("/sales/deals", headers=OWN, json=body)
    assert response.status_code == 201, response.text
    return response.json()["id"], body


def deadline(at="2026-11-18T10:00:00+03:00", expected=None):
    return {
        "action": "deadline", "request_key": str(uuid4()),
        "expected_deadline_version": expected, "deadline_at": at,
    }


async def test_tender_scope_version_and_exact_replay(api, session, monkeypatch):
    monkeypatch.setattr(tender_submission, "_now", lambda: NOW)
    deal_id, body = await create_tender(api, session)
    path = f"/sales/deals/{deal_id}"
    endpoint = f"{path}/tender-commands"
    for protected in ("tn_submitted", "tn_bidding"):
        moved = await api.patch(path, headers=OWN, json={"stage": protected})
        assert moved.status_code == 422 and moved.json()["detail"]["missing"] == ["tender_submission"]
        created = await api.post("/sales/deals", headers=OWN, json={**body, "number": "GUARD", "stage": protected})
        assert created.status_code == 422, created.text
    submit = {"action": "submit", "request_key": str(uuid4()), "expected_deadline_version": 1}
    no_deadline = await api.post(endpoint, headers=OWN, json=submit)
    assert no_deadline.status_code == 422 and no_deadline.json()["detail"]["code"] == "tender_deadline_required"
    assert (await api.get(f"{path}/tender", headers=FOREIGN)).status_code in (403, 404)
    assert (await api.post(endpoint, headers=FOREIGN, json=deadline())).status_code == 404
    request = deadline()
    saved = await api.post(endpoint, headers=OWN, json=request)
    assert saved.status_code == 200, saved.text
    current = saved.json()
    assert current["deadline_at"] == "2026-11-18T07:00:00Z"
    same_in_utc = await api.post(endpoint, headers=OWN, json={**request, "deadline_at": "2026-11-18T07:00:00Z"})
    assert same_in_utc.json() == current
    assert (await api.post(endpoint, headers=OWN, json={**request, "deadline_at": "2026-11-18T07:01:00Z"})).status_code == 409
    updated = await api.post(endpoint, headers=OWN, json=deadline(expected=current["version"]))
    assert updated.status_code == 200, updated.text
    assert updated.json()["version"] != current["version"]
    assert (await api.post(endpoint, headers=OWN, json={**submit, "expected_deadline_version": current["version"]})).status_code == 409

    submit["expected_deadline_version"] = updated.json()["version"]
    accepted = await api.post(endpoint, headers=OWN, json=submit)
    assert accepted.status_code == 200, accepted.text
    fact = accepted.json()
    assert fact["submitted_at"] == fact["deadline_at"] == "2026-11-18T07:00:00Z"
    assert fact["late"] is False and fact["stage_event_id"] > 0
    monkeypatch.setattr(tender_submission, "_now", lambda: NOW.replace(minute=30))
    assert (await api.post(endpoint, headers=OWN, json=submit)).json() == fact
    assert (await api.post(endpoint, headers=OWN, json={**submit, "request_key": str(uuid4())})).status_code == 409
    assert (await api.patch(path, headers=OWN, json={"stage": "tn_announced"})).status_code == 409
    after = (await api.get(path, headers=OWN)).json()
    assert (after["stage"], after["ship_deadline"], after["next_step"]) == ("tn_submitted", body["ship_deadline"], body["next_step"])
    assert await session.scalar(select(func.count()).select_from(DealStageEvent).where(
        DealStageEvent.deal_id == deal_id, DealStageEvent.to_stage == "tn_submitted",
    )) == 1


@pytest.mark.parametrize("late,reason,status", [(True, None, 422), (True, "Площадка недоступна", 200), (False, None, 200)])
async def test_tender_timing_and_append_only_correction(api, session, monkeypatch, late, reason, status):
    monkeypatch.setattr(tender_submission, "_now", lambda: NOW)
    deal_id, _ = await create_tender(api, session)
    path = f"/sales/deals/{deal_id}/tender"
    endpoint = f"{path}-commands"
    saved = (await api.post(endpoint, headers=OWN, json=deadline("2026-11-18T09:55:00+03:00"))).json()
    command = {"action": "submit", "request_key": str(uuid4()), "expected_deadline_version": saved["version"]}
    invalid = await api.post(endpoint, headers=OWN, json={**command, "submitted_at": "2026-11-18T10:00:01+03:00"})
    assert invalid.status_code == 422
    assert await session.scalar(select(func.count()).select_from(TenderEntry)) == 1
    submitted_at = "2026-11-18T09:57:00+03:00" if late else "2026-11-18T09:54:00+03:00"
    submitted = await api.post(endpoint, headers=OWN, json={**command, "submitted_at": submitted_at, "late_reason": reason})
    assert submitted.status_code == status, submitted.text
    if status == 422:
        assert submitted.json()["detail"]["code"] == "tender_late_reason_required"
        assert await session.scalar(select(func.count()).select_from(TenderEntry)) == 1
        return
    fact = submitted.json()
    assert fact["late"] is late and fact["late_reason"] == reason
    second_deadline = await api.post(endpoint, headers=OWN, json=deadline(expected=saved["version"]))
    assert second_deadline.status_code == 200, second_deadline.text
    correct = {
        "action": "correct", "request_key": str(uuid4()), "expected_submission_version": fact["version"],
        "submitted_at": "2026-11-18T09:55:00+03:00", "correction_reason": "Уточнено по квитанции",
    }
    corrected = await api.post(endpoint, headers=OWN, json=correct)
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["late"] is False and corrected.json()["deadline_version"] == saved["version"]
    assert (await api.post(endpoint, headers=OWN, json=correct)).json() == corrected.json()
    assert (await api.post(endpoint, headers=OWN, json={**correct, "request_key": str(uuid4())})).status_code == 409
    result = await api.get(path, headers=OWN)
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "private, no-store"
    view = result.json()
    assert view["stage"] == "tn_submitted" and view["submission"] == corrected.json()
    assert view["deadline"] == second_deadline.json()
    assert view["history"] == [corrected.json(), second_deadline.json(), fact, saved]
