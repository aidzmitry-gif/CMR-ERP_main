"""Focused synthetic checks for the raw-time V3 next-step command contract."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import event

from core.domain.models import User
from modules.hr.models import Employee
from modules.sales import next_step_command
from modules.sales.models import Deal, DealNextStepBinding, DealNextStepTaskReceipt
from modules.sales.schemas import DealNextStepTaskCommandV3
from tests.test_deal_next_step_command import counts

pytest_plugins = ("tests.test_deal_next_step_command",)

MODEL_BASE = {
    "version": 3,
    "request_key": str(UUID(int=24249434048109257320608360044760088576)),
    "organization_id": 7,
    "installation_revision": 1,
    "expected_owner_id": 11,
    "expected_funnel": "new_clients",
    "expected_stage": "new",
    "expected_next_step": None,
    "expected_next_step_at": None,
    "expected_next_step_at_provenance": "not_applicable",
    "next_step": "Позвонить и подтвердить дату поставки",
    "next_step_at": "2026-11-14T10:30:00.123456+03:00",
    "expected_principal": "app_user:9",
    "kind": "call",
}


def v3_body(world, *, expected_step=None, expected_at=None, next_step_at="2026-11-14T10:30:00.123456+03:00"):
    return {
        "version": 3,
        "request_key": str(uuid4()),
        "organization_id": world["organization_id"],
        "installation_revision": 1,
        "expected_owner_id": world["owner_id"],
        "expected_funnel": world["funnel"],
        "expected_stage": world["stage"],
        "expected_next_step": expected_step,
        "expected_next_step_at": expected_at,
        "expected_next_step_at_provenance": "not_applicable" if expected_at is None else "unknown",
        "next_step": "Позвонить и подтвердить дату поставки",
        "next_step_at": next_step_at,
        "expected_principal": f"app_user:{world['actor_id']}",
        "kind": "call",
    }


@pytest.mark.parametrize(("prior", "provenance", "valid"), [
    (None, "not_applicable", True),
    ("2026-11-14T07:30:00.000001", "unknown", True),
    (None, "unknown", False),
    ("2026-11-14T07:30:00.000001", "not_applicable", False),
    ("2026-11-14T07:30:00.000001Z", "unknown", False),
    ("2026-11-14T07:30:00.12345", "unknown", False),
    ("2026-11-14T07:30:00.1234567", "unknown", False),
    ("2026-02-30T07:30:00.000000", "unknown", False),
])
def test_v3_prior_timestamp_is_canonical_naive_and_provenance_bound(prior, provenance, valid):
    body = {**MODEL_BASE, "expected_next_step_at": prior,
            "expected_next_step_at_provenance": provenance}
    if valid:
        parsed = DealNextStepTaskCommandV3.model_validate(body)
        assert parsed.expected_next_step_at == prior
        assert parsed.expected_next_step_at_provenance == provenance
    else:
        with pytest.raises(ValidationError):
            DealNextStepTaskCommandV3.model_validate(body)


@pytest.mark.parametrize(("deadline", "valid"), [
    ("2026-11-14T10:30:00.123456+03:00", True),
    ("2026-11-14T07:30:00.123456", False),
    (1_794_642_600, False),
    ("2026-11-14T07:30:00.1234567Z", False),
    ("2026-02-30T07:30:00Z", False),
    ("0001-01-01T00:00:00+23:59", False),
    ("9999-12-31T23:59:59.999999-23:59", False),
])
def test_v3_new_deadline_requires_aware_iso_string_and_never_accepts_epoch(deadline, valid):
    body = {**MODEL_BASE, "next_step_at": deadline}
    if valid:
        parsed = DealNextStepTaskCommandV3.model_validate(body)
        assert parsed.next_step_at == datetime(2026, 11, 14, 7, 30, 0, 123456, tzinfo=timezone.utc)
    else:
        with pytest.raises(ValidationError):
            DealNextStepTaskCommandV3.model_validate(body)


@pytest.mark.parametrize(("stored", "wire", "provenance"), [
    (None, None, "not_applicable"),
    (datetime(2026, 11, 14, 7, 30, 0, 123456), "2026-11-14T07:30:00.123456", "unknown"),
])
@pytest.mark.asyncio
async def test_v3_context_returns_raw_database_timestamp_without_utc_interpretation(
    session, api, next_step_world, stored, wire, provenance,
):
    world = next_step_world
    deal = await session.get(Deal, world["deal_id"])
    deal.next_step_at = stored
    await session.commit()
    response = await api.get(f"{world['path']}/{uuid4()}", params={
        "organization_id": world["organization_id"], "installation_revision": 1, "version": "3",
    })
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["snapshot"]["next_step_at"] == wire
    assert response.json()["snapshot"]["next_step_at_provenance"] == provenance


@pytest.mark.parametrize(("prior", "prior_step", "prior_wire"), [
    (None, None, None),
    (datetime(2026, 11, 14, 7, 30, 0, 123456), "Старый результат", "2026-11-14T07:30:00.123456"),
])
@pytest.mark.asyncio
async def test_v3_commit_is_atomic_and_preserves_call_task_title_and_microseconds(
    session, api, next_step_world, prior, prior_step, prior_wire,
):
    world = next_step_world
    deal = await session.get(Deal, world["deal_id"])
    deal.next_step = prior_step
    deal.next_step_at = prior
    await session.commit()
    body = v3_body(world, expected_step=prior_step, expected_at=prior_wire)
    commits = []

    def listener(*_args):
        commits.append(1)

    event.listen(session.sync_session, "before_commit", listener)
    try:
        response = await api.post(world["path"], json=body)
    finally:
        event.remove(session.sync_session, "before_commit", listener)

    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "private, no-store"
    receipt = response.json()
    assert receipt["version"] == 3 and receipt["actor"] == body["expected_principal"]
    assert receipt["before"]["next_step_at"] == prior_wire
    expected_provenance = "not_applicable" if prior is None else "unknown"
    assert receipt["before"]["next_step_at_provenance"] == expected_provenance
    assert receipt["after"]["next_step_at"] == "2026-11-14T07:30:00.123456"
    assert receipt["after"]["next_step_at_provenance"] == "unknown"
    assert receipt["task"]["title"] == f"Следующий шаг: {body['next_step']}"
    assert receipt["task"]["due_at"] == "2026-11-14T07:30:00.123456Z"
    current = await session.get(DealNextStepBinding, world["deal_id"])
    assert current is not None and current.task_id == receipt["task"]["id"]
    assert commits == [1]
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}


@pytest.mark.asyncio
async def test_v3_exact_replay_and_context_get_return_one_immutable_receipt(session, api, next_step_world):
    world = next_step_world
    body = v3_body(world)
    first = await api.post(world["path"], json=body)
    assert first.status_code == 201, first.text
    original = first.json()

    replay = await api.post(world["path"], json=body)
    assert replay.status_code == 201, replay.text
    assert replay.json() == {**original, "replayed": True}
    read = await api.get(f"{world['path']}/{body['request_key']}", params={
        "organization_id": world["organization_id"], "installation_revision": 1, "version": "3",
    })
    assert read.status_code == 200, read.text
    assert read.json()["state"] == "committed"
    assert read.json()["receipt"] == {**original, "replayed": True}
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}


@pytest.mark.asyncio
async def test_v3_actor_mismatch_precedes_receipt_lookup(api, session, next_step_world, monkeypatch):
    world = next_step_world
    other = User(username=f"next-step-v3-other-{uuid4().hex[:8]}", full_name="Other next-step director",
                 role="director", status="active", deal_visibility="all")
    session.add(other)
    await session.commit()
    api.headers.update({"X-User": other.username, "X-User-Roles": "director"})

    async def forbidden_lookup(*_args, **_kwargs):
        raise AssertionError("V3 actor mismatch reached receipt lookup")

    monkeypatch.setattr(next_step_command, "_receipt_for_key", forbidden_lookup)
    response = await api.post(world["path"], json=v3_body(world))
    assert response.status_code == 409
    assert response.headers["cache-control"] == "private, no-store"
    assert await counts(session, world["deal_id"]) == {"tasks": 0, "links": 0, "receipts": 0, "events": 0}


@pytest.mark.asyncio
async def test_v3_stale_owner_conflicts_without_artifacts(session, api, next_step_world):
    world = next_step_world
    replacement = Employee(full_name=f"Replacement owner {uuid4().hex[:8]}", department="Продажи", status="active")
    session.add(replacement)
    await session.flush()
    session.add(User(username=f"next-step-v3-owner-{uuid4().hex[:8]}", full_name=replacement.full_name,
                     employee_id=replacement.id, department="Продажи", role="sales", status="active"))
    deal = await session.get(Deal, world["deal_id"])
    deal.owner_id = replacement.id
    await session.commit()

    response = await api.post(world["path"], json=v3_body(world))
    assert response.status_code == 409
    assert await counts(session, world["deal_id"]) == {"tasks": 0, "links": 0, "receipts": 0, "events": 0}


@pytest.mark.asyncio
async def test_v3_one_microsecond_prior_drift_conflicts_without_artifacts(session, api, next_step_world):
    world = next_step_world
    prior = datetime(2026, 11, 14, 7, 30, 0, 123456)
    deal = await session.get(Deal, world["deal_id"])
    deal.next_step = "Старый результат"
    deal.next_step_at = prior.replace(microsecond=123457)
    await session.commit()
    body = v3_body(world, expected_step="Старый результат", expected_at="2026-11-14T07:30:00.123456")

    response = await api.post(world["path"], json=body)
    assert response.status_code == 409
    assert await counts(session, world["deal_id"]) == {"tasks": 0, "links": 0, "receipts": 0, "events": 0}


def test_v3_unexpected_aware_database_value_fails_closed():
    deal = SimpleNamespace(owner_id=11, funnel="new_clients", stage="new", next_step=None,
                           next_step_at=datetime(2026, 11, 14, 7, 30, tzinfo=timezone.utc))
    with pytest.raises(HTTPException) as raised:
        next_step_command._snapshot_v3(deal)
    assert raised.value.status_code == 409


@pytest.mark.asyncio
async def test_v3_outbox_failure_rolls_back_deal_task_link_and_receipt(session, api, next_step_world, monkeypatch):
    world = next_step_world
    core = api._transport.app.state.core

    def fail_emit(*_args, **_kwargs):
        raise HTTPException(503, "synthetic V3 outbox failure")

    monkeypatch.setattr(core.event_bus, "emit", fail_emit)
    response = await api.post(world["path"], json=v3_body(world))
    assert response.status_code == 503
    assert await counts(session, world["deal_id"]) == {"tasks": 0, "links": 0, "receipts": 0, "events": 0}
    deal = await session.get(Deal, world["deal_id"], populate_existing=True)
    assert (deal.next_step, deal.next_step_at) == (None, None)


@pytest.mark.parametrize("corruption", ["title", "provenance"])
@pytest.mark.asyncio
async def test_v3_replay_rejects_corrupt_original_result(session, api, next_step_world, corruption):
    world = next_step_world
    body = v3_body(world)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text
    receipt = await session.get(DealNextStepTaskReceipt, body["request_key"])
    corrupted = dict(receipt.original_result)
    if corruption == "title":
        corrupted["task"] = {**corrupted["task"], "title": "Поддельный заголовок"}
    else:
        corrupted["before"] = {**corrupted["before"], "next_step_at_provenance": "unknown"}
    await session.execute(
        DealNextStepTaskReceipt.__table__.update()
        .where(DealNextStepTaskReceipt.request_key == body["request_key"])
        .values(original_result=corrupted)
    )
    await session.commit()

    replay = await api.post(world["path"], json=body)
    assert replay.status_code == 409


@pytest.mark.parametrize("mutation", ["extra", "duplicate-version", "duplicate-organization"])
@pytest.mark.asyncio
async def test_v3_context_rejects_extra_or_duplicate_query_parameters_no_store(api, next_step_world, mutation):
    world = next_step_world
    query = [
        ("organization_id", str(world["organization_id"])),
        ("installation_revision", "1"),
        ("version", "3"),
    ]
    if mutation == "extra":
        query.append(("extra", "x"))
    elif mutation == "duplicate-version":
        query.append(("version", "3"))
    else:
        query.insert(1, ("organization_id", str(world["organization_id"])))

    response = await api.get(f"{world['path']}/{uuid4()}", params=query)
    assert response.status_code == 422
    assert response.headers["cache-control"] == "private, no-store"
