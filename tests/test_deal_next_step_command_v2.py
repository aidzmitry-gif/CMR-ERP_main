"""Focused principal-binding checks for the additive next-step command v2."""
from __future__ import annotations

from uuid import UUID, uuid4

import pytest

from core.domain.installation import PlatformInstallation
from core.domain.models import User
from modules.accounting.models import Organization
from modules.hr.models import Employee
from modules.sales import next_step_command
from modules.sales.models import Deal
from modules.sales.schemas import DealNextStepTaskCommandIn, DealNextStepTaskReceiptOut
from tests.test_deal_next_step_command import command, counts

pytest_plugins = ("tests.test_deal_next_step_command",)


def v2_command(world, *, request_key=None):
    value = command(world, key=request_key)
    value["version"] = 2
    value["expected_principal"] = f"app_user:{world['actor_id']}"
    return value


# Fixed independent v1 vector; the historical artifact provenance is not established.
# Its preimage uses the v1 field contract plus deal_id=42, sorted compact UTF-8 JSON,
# and stdlib SHA-256 (not command_hash()).
V1_INDEPENDENT_COMMAND = {
    "version": 1,
    "request_key": str(UUID(int=24249434048109257320608360044760088576)),
    "organization_id": 7,
    "installation_revision": 3,
    "expected_owner_id": 11,
    "expected_funnel": "new_clients",
    "expected_stage": "new",
    "expected_next_step": None,
    "expected_next_step_at": None,
    "next_step": "Позвонить и подтвердить дату поставки",
    "next_step_at": "2026-11-14T07:30:00Z",
    "kind": "call",
}
V1_INDEPENDENT_HASH = "d82447496937ed6aeda2b322e450ed74bf547581f2450070fa714633f85e1ddd"
V1_INDEPENDENT_RECEIPT = {
    "state": "committed",
    "request_key": V1_INDEPENDENT_COMMAND["request_key"],
    "deal_id": 42,
    "organization_id": 7,
    "installation_revision": 3,
    "actor_user_id": 9,
    "command_hash": V1_INDEPENDENT_HASH,
    "before": {
        "owner_id": 11, "funnel": "new_clients", "stage": "new",
        "next_step": None, "next_step_at": None,
    },
    "after": {
        "owner_id": 11, "funnel": "new_clients", "stage": "new",
        "next_step": "Позвонить и подтвердить дату поставки", "next_step_at": "2026-11-14T07:30:00Z",
    },
    "task": {
        "id": 101, "deal_id": 42, "title": "Позвонить и подтвердить дату поставки", "kind": "call",
        "assignee_id": 11, "due_at": "2026-11-14T07:30:00Z", "status": "open", "link_deal_id": 42,
    },
    "event_id": 202,
    "created_at": "2026-11-14T07:30:00Z",
    "replayed": False,
}


def test_v1_command_hash_and_receipt_wire_match_fixed_independent_vector():
    command_v1 = DealNextStepTaskCommandIn.model_validate(V1_INDEPENDENT_COMMAND)
    assert type(command_v1) is DealNextStepTaskCommandIn
    assert command_v1.model_dump(mode="json") == V1_INDEPENDENT_COMMAND
    assert next_step_command.command_hash({"deal_id": 42, **command_v1.model_dump(mode="json")}) == V1_INDEPENDENT_HASH

    receipt_v1 = DealNextStepTaskReceiptOut.model_validate(V1_INDEPENDENT_RECEIPT)
    assert receipt_v1.model_dump(mode="json") == V1_INDEPENDENT_RECEIPT
    assert "version" not in V1_INDEPENDENT_RECEIPT and "actor" not in V1_INDEPENDENT_RECEIPT


@pytest.mark.asyncio
async def test_v2_context_returns_current_principal_owner_and_transition_snapshot(api, next_step_world):
    world = next_step_world
    request_key = str(uuid4())
    response = await api.get(f"{world['path']}/{request_key}", params={
        "organization_id": world["organization_id"],
        "installation_revision": 1,
        "version": "2",
    })

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json() == {
        "version": 2,
        "state": "not_observed",
        "request_key": request_key,
        "deal_id": world["deal_id"],
        "organization_id": world["organization_id"],
        "installation_revision": 1,
        "current_principal": f"app_user:{world['actor_id']}",
        "snapshot": {
            "owner_id": world["owner_id"],
            "funnel": world["funnel"],
            "stage": world["stage"],
            "next_step": world["next_step"],
            "next_step_at": None,
        },
        "receipt": None,
    }


@pytest.mark.parametrize("scope", ["owner", "foreign"])
@pytest.mark.asyncio
async def test_v2_context_obeys_current_own_deal_visibility(api, session, next_step_world, scope):
    world = next_step_world
    if scope == "owner":
        username = world["owner_username"]
        principal_id = world["owner_user_id"]
    else:
        employee = Employee(full_name=f"Next-step foreign actor {uuid4().hex[:10]}",
                             department="Продажи", status="active")
        session.add(employee)
        await session.flush()
        foreign = User(username=f"next-step-foreign-{uuid4().hex[:10]}", full_name=employee.full_name,
                       employee_id=employee.id, department="Продажи", role="sales", status="active",
                       deal_visibility="own")
        session.add(foreign)
        await session.commit()
        username = foreign.username
        principal_id = foreign.id
    api.headers.update({"X-User": username, "X-User-Roles": "sales"})

    response = await api.get(f"{world['path']}/{uuid4()}", params={
        "organization_id": world["organization_id"], "installation_revision": 1, "version": "2",
    })
    assert response.headers["cache-control"] == "private, no-store"
    if scope == "owner":
        assert response.status_code == 200, response.text
        assert response.json()["current_principal"] == f"app_user:{principal_id}"
        assert response.json()["snapshot"]["owner_id"] == world["owner_id"]
    else:
        assert response.status_code == 404
        assert not {"current_principal", "snapshot", "receipt"} & set(response.json())


@pytest.mark.asyncio
async def test_v2_context_does_not_expose_snapshot_after_current_actor_revocation(api, session, next_step_world):
    world = next_step_world
    actor = await session.get(User, world["actor_id"])
    actor.status = "inactive"
    await session.commit()

    response = await api.get(f"{world['path']}/{uuid4()}", params={
        "organization_id": world["organization_id"], "installation_revision": 1, "version": "2",
    })
    assert response.status_code == 403
    assert response.headers["cache-control"] == "private, no-store"
    assert not {"current_principal", "snapshot", "receipt"} & set(response.json())


@pytest.mark.parametrize("query", [
    [("organization_id", "1"), ("installation_revision", "1"), ("version", "2"), ("extra", "x")],
    [("organization_id", "1"), ("installation_revision", "1"), ("version", "2"), ("version", "2")],
    [("organization_id", "1"), ("organization_id", "1"), ("installation_revision", "1"), ("version", "2")],
])
@pytest.mark.asyncio
async def test_v2_context_rejects_unknown_or_duplicate_query_parameters_no_store(api, next_step_world, query):
    world = next_step_world
    response = await api.get(f"{world['path']}/{uuid4()}", params=query)
    assert response.status_code == 422
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("phase", ["fresh", "replay"])
@pytest.mark.asyncio
async def test_v2_actor_binding_precedes_write_and_replay(api, session, next_step_world, phase):
    world = next_step_world
    body = v2_command(world)
    if phase == "replay":
        committed = await api.post(world["path"], json=body)
        assert committed.status_code == 201, committed.text
        assert committed.json()["version"] == 2

    other = User(username=f"next-step-other-{uuid4().hex[:10]}", full_name="Other next-step actor",
                 role="director", status="active", deal_visibility="all")
    session.add(other)
    await session.commit()
    api.headers["X-User"] = other.username
    before = await counts(session, world["deal_id"])

    async def forbidden_receipt_lookup(*_args, **_kwargs):
        raise AssertionError("Actor mismatch reached receipt lookup")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(next_step_command, "_receipt_for_key", forbidden_receipt_lookup)

    try:
        response = await api.post(world["path"], json=body)
        assert response.status_code == 409
        assert "учётная запись изменилась" in response.json()["detail"].lower()
        assert response.headers["cache-control"] == "private, no-store"
        assert await counts(session, world["deal_id"]) == before
        assert "receipt" not in response.json()
    finally:
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_v2_exact_replay_and_get_return_one_actor_bound_receipt(api, session, next_step_world):
    world = next_step_world
    body = v2_command(world)
    first = await api.post(world["path"], json=body)
    assert first.status_code == 201, first.text
    assert first.headers["cache-control"] == "private, no-store"
    original = first.json()
    assert original["version"] == 2
    assert original["actor"] == body["expected_principal"]
    assert original["actor_user_id"] == world["actor_id"]
    assert original["before"]["owner_id"] == original["after"]["owner_id"] == world["owner_id"]

    replay = await api.post(world["path"], json=body)
    assert replay.status_code == 201, replay.text
    assert replay.json() == {**original, "replayed": True}

    read = await api.get(f"{world['path']}/{body['request_key']}", params={
        "organization_id": world["organization_id"],
        "installation_revision": 1,
        "version": "2",
    })
    assert read.status_code == 200, read.text
    assert read.headers["cache-control"] == "private, no-store"
    context = read.json()
    assert context["state"] == "committed"
    assert context["current_principal"] == body["expected_principal"]
    assert context["snapshot"]["next_step"] == body["next_step"]
    assert context["receipt"] == {**original, "replayed": True}
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}

    legacy_read = await api.get(f"{world['path']}/{body['request_key']}", params={
        "organization_id": world["organization_id"],
        "installation_revision": 1,
    })
    assert legacy_read.status_code == 409
    assert legacy_read.headers["cache-control"] == "private, no-store"
    assert "receipt" not in legacy_read.json()


@pytest.mark.asyncio
async def test_v2_receipt_context_survives_org_revision_switch_only_with_current_context(api, session, next_step_world):
    world = next_step_world
    original_org_id = world["organization_id"]
    original_org_unp = world["organization"].unp
    body = v2_command(world)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text

    second_org = Organization(name="Next-step context second org", unp=f"998{uuid4().int % 1_000_000:06d}")
    session.add(second_org)
    await session.flush()
    installation = await session.get(PlatformInstallation, 1)
    second_org_id = second_org.id
    second_org_unp = second_org.unp
    installation.organization_id = second_org_id
    installation.organization_unp = second_org_unp
    installation.revision = 2
    await session.commit()

    wrong_scope = await api.get(f"{world['path']}/{body['request_key']}", params={
        "organization_id": second_org_id, "installation_revision": 2, "version": "2",
    })
    assert wrong_scope.status_code == 409
    assert wrong_scope.headers["cache-control"] == "private, no-store"
    assert "receipt" not in wrong_scope.json()

    await session.refresh(installation)
    assert (installation.organization_id, installation.organization_unp, installation.revision) == (
        second_org_id, second_org_unp, 2,
    )
    installation.organization_id = original_org_id
    installation.organization_unp = original_org_unp
    installation.revision = 3
    await session.commit()
    restored_scope = await api.get(f"{world['path']}/{body['request_key']}", params={
        "organization_id": original_org_id, "installation_revision": 3, "version": "2",
    })
    assert restored_scope.status_code == 200, restored_scope.text
    assert restored_scope.headers["cache-control"] == "private, no-store"
    context = restored_scope.json()
    assert context["state"] == "committed"
    assert context["installation_revision"] == 3
    assert context["receipt"]["installation_revision"] == 1
    assert context["receipt"]["request_key"] == body["request_key"]
    assert context["current_principal"] == body["expected_principal"]


@pytest.mark.asyncio
async def test_v1_receipt_is_not_disclosed_through_v2_context(api, next_step_world):
    world = next_step_world
    body = command(world)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text
    assert "version" not in created.json()
    assert "actor" not in created.json()

    response = await api.get(f"{world['path']}/{body['request_key']}", params={
        "organization_id": world["organization_id"],
        "installation_revision": 1,
        "version": "2",
    })
    assert response.status_code == 409
    assert response.headers["cache-control"] == "private, no-store"
    assert "receipt" not in response.json()


@pytest.mark.parametrize("mutation", ["missing", "malformed", "extra", "noncanonical_uuid"])
@pytest.mark.asyncio
async def test_v2_post_rejects_incomplete_or_noncanonical_principal_without_effects(api, session, next_step_world, mutation):
    world = next_step_world
    body = v2_command(world)
    if mutation == "missing":
        del body["expected_principal"]
    elif mutation == "malformed":
        body["expected_principal"] = f"app_user:{world['actor_id']}\n"
    elif mutation == "noncanonical_uuid":
        body["request_key"] = "123E4567-E89B-42D3-A456-426614174000"
    else:
        body["unrecognized"] = True

    before = await counts(session, world["deal_id"])
    response = await api.post(world["path"], json=body)
    assert response.status_code == 422
    assert response.headers["cache-control"] == "private, no-store"
    assert await counts(session, world["deal_id"]) == before
    deal = await session.get(Deal, world["deal_id"], populate_existing=True)
    assert (deal.next_step, deal.next_step_at) == (world["next_step"], world["next_step_at"])
