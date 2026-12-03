"""Strict saved-call creation on synthetic data; legacy wire behavior stays separate."""
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select, update

from core.domain.installation import PlatformInstallation
from core.domain.models import (
    AuditLog,
    Contact,
    Counterparty,
    CounterpartyBranch,
    OutboxEvent,
    User,
)
from modules.accounting.models import AccessGrant, Organization
from modules.hr.models import Employee
from modules.sales.call_deal_creation import creation_hash, receipt_out
from modules.sales.models import (
    CallDealCreationReceipt,
    CallLog,
    Deal,
    DealDocument,
    DealItem,
    PriceQuote,
    Stage,
)
from modules.sales.schemas import CallDealCreationCommand, CallDealCreationCommandV2, CallLinkDealIn
from modules.wms.models import ReservationVersion, StockMovement


async def seed_call(api, session, *, organization_id=None):
    suffix = uuid4().hex[:12]
    organization = await session.get(Organization, organization_id) if organization_id else Organization(
        name="Synthetic call organization", unp="999000391")
    owner = Employee(full_name="Synthetic call owner", status="active")
    other = Employee(full_name="Synthetic other owner", status="active")
    party = Counterparty(name="Synthetic call buyer")
    session.add_all([organization, owner, other, party])
    await session.flush()
    branch = CounterpartyBranch(legal_entity_id=party.id, name="Synthetic branch")
    session.add(branch)
    await session.flush()
    contact = Contact(counterparty_id=party.id, branch_id=branch.id, full_name="Synthetic contact")
    user = User(username=f"call-{suffix}", full_name="Synthetic call owner", employee_id=owner.id,
                department="Продажи", role="sales", status="active", deal_visibility="own")
    session.add_all([contact, user])
    await session.flush()
    session.add(AccessGrant(organization_id=organization.id, subject=user.username, role="reader"))
    if await session.get(PlatformInstallation, 1) is None:
        session.add(PlatformInstallation(id=1, organization_id=organization.id, organization_unp=organization.unp,
            revision=1, request_id=str(uuid4()), command_digest="0" * 64, actor=user.username))
    if await session.scalar(select(Stage.id).where(Stage.code == "new")) is None:
        session.add(Stage(code="new", title="Synthetic new", kind="normal", is_active=True, funnel="new_clients"))
    call = CallLog(call_id=f"SYNTHETIC-{suffix}", phone_e164="+375290000001", owner_id=owner.id,
                   owner="Display only", counterparty_id=party.id, contact_id=contact.id)
    session.add(call)
    await session.flush()
    ids = dict(call=call.id, org=organization.id, user=user.id, username=user.username,
               employee=owner.id, other_employee=other.id, party=party.id, branch=branch.id, contact=contact.id)
    await session.commit()
    api.headers.update({"X-User": ids["username"], "X-User-Roles": "sales"})
    return ids


def context_params(ids):
    return {"expected_organization_id": str(ids["org"]), "expected_installation_revision": "1"}


async def command_body(api, ids):
    result = await api.get(f"/sales/calls/{ids['call']}/deal-creation-context", params=context_params(ids))
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "private, no-store"
    context = result.json()
    assert context["state"] == "not_created" and context["receipt"] is None
    return {"create": True, "creation_command": {"version": 1, "request_key": str(uuid4()),
        "organization_id": ids["org"], "installation_revision": 1, "call_token": context["call_token"]}}


async def effects(session):
    values = {}
    for model in (Deal, CallDealCreationReceipt, DealItem, DealDocument, PriceQuote, ReservationVersion, StockMovement):
        values[model.__name__] = await session.scalar(select(func.count()).select_from(model))
    values["audit"] = await session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "sales.call.deal_created"))
    values["outbox"] = await session.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.event_type == "sales.deal.created"))
    return values


def pure_body():
    return {"create": True, "creation_command": {"version": 1, "request_key": str(uuid4()),
        "organization_id": 1, "installation_revision": 1, "call_token": "a" * 64}}


@pytest.mark.parametrize(("field", "value"), [
    ("creation_command", None), ("create", False), ("create", "true"), ("deal_id", None),
    ("draft", []), ("version", True), ("version", 2), ("request_key", "bad-key"),
    ("organization_id", "1"), ("installation_revision", 0), ("call_token", "bad-token"), ("qty", "2.50"),
], ids=["null-command", "not-create", "string-bool", "ambiguous-deal", "outer-extra", "bool-version",
        "version", "uuid", "string-org", "zero-revision", "token", "basket-in-command"])
def test_call_creation_strict_dto(field, value):
    body = pure_body()
    target = body if field in {"creation_command", "create", "deal_id", "draft"} else body["creation_command"]
    target[field] = value
    with pytest.raises(ValidationError):
        CallLinkDealIn.model_validate(body)


@pytest.mark.parametrize("field", ["version", "request_key", "organization_id", "installation_revision", "call_token"])
def test_call_creation_requires_every_command_field(field):
    body = pure_body()
    del body["creation_command"][field]
    with pytest.raises(ValidationError):
        CallLinkDealIn.model_validate(body)


def test_call_creation_hash_has_no_basket_or_display_input_and_legacy_dto_stays_compatible():
    body = pure_body()
    command = CallDealCreationCommand.model_validate(body["creation_command"])
    assert creation_hash(1, command) != creation_hash(2, command)
    assert creation_hash(1, command) == creation_hash(1, CallDealCreationCommand.model_validate(dict(reversed(list(body["creation_command"].items())))))
    assert CallLinkDealIn.model_validate({"create": True, "ignored_legacy_field": 1}).creation_command is None
    assert CallLinkDealIn.model_validate({"deal_id": 12, "create": True}).deal_id == 12


async def test_strict_call_create_atomic_and_exact_receipt_replays_after_live_call_change(api, session):
    ids = await seed_call(api, session)
    body = await command_body(api, ids)
    before = await effects(session)
    response = await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "private, no-store"
    saved = response.json()
    assert saved["state"] == "created"
    result = saved["receipt"]["original_result"]
    assert result == {"id": result["id"], "number": f"CRM-CALL-{ids['call']}", "title": "Звонок +375290000001",
        "counterparty": "Synthetic call buyer", "counterparty_id": ids["party"], "branch_id": ids["branch"],
        "crm_client_id": None, "crm_contact_id": None, "owner_id": ids["employee"], "owner": "Synthetic call owner",
        "amount": "0.00", "stage": "new", "funnel": "new_clients"}
    after = await effects(session)
    assert {key: after[key] - before[key] for key in before} == {
        "Deal": 1, "CallDealCreationReceipt": 1, "DealItem": 0, "DealDocument": 0, "PriceQuote": 0,
        "ReservationVersion": 0, "StockMovement": 0, "audit": 1, "outbox": 1}
    await session.execute(update(CallLog).where(CallLog.id == ids["call"]).values(phone_e164="+375290000002", comment="Changed after creation"))
    await session.commit()
    replay = await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)
    assert replay.status_code == 201 and replay.json()["receipt"] == saved["receipt"]
    assert await effects(session) == after
    current = await api.get(f"/sales/calls/{ids['call']}/deal-creation-context", params=context_params(ids))
    assert current.json()["receipt"] == saved["receipt"] and current.json()["call"]["phone_e164"] == "+375290000002"


@pytest.mark.parametrize("change", ["same-key-body", "new-key"])
async def test_strict_call_creation_conflicting_intent_never_creates_twice(api, session, change):
    ids = await seed_call(api, session)
    body = await command_body(api, ids)
    assert (await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)).status_code == 201
    before = await effects(session)
    bad = deepcopy(body)
    bad["creation_command"]["request_key" if change == "new-key" else "call_token"] = str(uuid4()) if change == "new-key" else "b" * 64
    result = await api.post(f"/sales/calls/{ids['call']}/link-deal", json=bad)
    assert result.status_code == 409 and result.headers["cache-control"] == "private, no-store"
    assert await effects(session) == before


async def test_strict_call_receipt_reports_relink_without_restoring_or_adopting_another_deal(api, session):
    ids = await seed_call(api, session)
    body = await command_body(api, ids)
    saved = (await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)).json()
    target = Deal(number="SYN-RELINK", title="Synthetic relink", counterparty="Synthetic", owner_id=ids["employee"])
    session.add(target)
    await session.flush()
    target_id = target.id
    await session.commit()
    assert (await api.post(f"/sales/calls/{ids['call']}/link-deal", json={"deal_id": target_id})).status_code == 200
    before = await effects(session)
    replay = await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)
    assert replay.status_code == 201 and replay.json()["state"] == "link_changed"
    assert replay.json()["receipt"] == saved["receipt"] and replay.json()["call"]["deal_id"] == target_id
    assert await effects(session) == before


@pytest.mark.parametrize("change", ["token", "owner", "actor-role", "actor-status", "employee", "party", "installation", "membership"])
async def test_strict_call_create_rechecks_current_identity_scope_and_context(api, session, change):
    ids = await seed_call(api, session)
    body = await command_body(api, ids)
    if change == "token":
        await session.execute(update(CallLog).where(CallLog.id == ids["call"]).values(phone_e164="+375290000009"))
    elif change == "owner":
        await session.execute(update(CallLog).where(CallLog.id == ids["call"]).values(owner_id=ids["other_employee"]))
    elif change in {"actor-role", "actor-status"}:
        await session.execute(update(User).where(User.id == ids["user"]).values(**({"role": "hr"} if change == "actor-role" else {"status": "inactive"})))
    elif change == "employee":
        await session.execute(update(Employee).where(Employee.id == ids["employee"]).values(status="inactive"))
    elif change == "party":
        await session.execute(update(Counterparty).where(Counterparty.id == ids["party"]).values(is_active=False))
    elif change == "installation":
        await session.execute(update(PlatformInstallation).where(PlatformInstallation.id == 1).values(revision=2))
    else:
        from sqlalchemy import delete
        await session.execute(delete(AccessGrant).where(AccessGrant.subject == ids["username"]))
    await session.commit()
    before = await effects(session)
    result = await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)
    assert result.status_code in {403, 404, 409}, result.text
    assert result.headers["cache-control"] == "private, no-store"
    assert await effects(session) == before


async def test_strict_receipt_access_is_current_and_does_not_disclose_foreign_history(api, session):
    ids = await seed_call(api, session)
    body = await command_body(api, ids)
    saved = (await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)).json()
    deal_id = saved["receipt"]["original_result"]["id"]
    await session.execute(update(Deal).where(Deal.id == deal_id).values(owner_id=ids["other_employee"]))
    await session.commit()
    for response in (await api.get(f"/sales/calls/{ids['call']}/deal-creation-context", params=context_params(ids)),
                     await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)):
        assert response.status_code == 404 and "receipt" not in response.json()
        assert response.headers["cache-control"] == "private, no-store"


async def test_strict_call_number_collision_without_receipt_is_not_adopted(api, session):
    ids = await seed_call(api, session)
    body = await command_body(api, ids)
    session.add(Deal(number=f"CRM-CALL-{ids['call']}", title="Unproven", counterparty="Synthetic", owner_id=ids["employee"]))
    await session.commit()
    before = await effects(session)
    response = await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)
    assert response.status_code == 409 and await effects(session) == before
    assert await session.scalar(select(CallLog.deal_id).where(CallLog.id == ids["call"])) is None


async def test_strict_call_creation_rolls_back_mid_write_and_retries_same_key(api, session, monkeypatch):
    ids = await seed_call(api, session)
    body = await command_body(api, ids)
    before = await effects(session)
    bus = api._transport.app.state.core.event_bus
    emit = bus.emit
    observed_staged_receipts = []

    def fail_after_emit(transaction, kind, payload, version=1):
        emit(transaction, kind, payload, version)
        if kind == "sales.deal.created" and payload.get("call_id") == ids["call"]:
            observed_staged_receipts.append(any(isinstance(row, CallDealCreationReceipt) for row in transaction.new))
            raise RuntimeError("synthetic failure after intermediate writes")

    with monkeypatch.context() as patch:
        patch.setattr(bus, "emit", fail_after_emit)
        failed = await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)
    assert observed_staged_receipts == [True]
    assert failed.status_code == 500 and failed.headers["cache-control"] == "private, no-store"
    assert "synthetic failure" not in failed.text
    assert await effects(session) == before
    assert await session.scalar(select(CallLog.deal_id).where(CallLog.id == ids["call"])) is None
    retried = await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)
    assert retried.status_code == 201 and retried.json()["receipt"]["request_key"] == body["creation_command"]["request_key"]


async def test_legacy_linked_create_and_manual_relink_keep_original_call_json(api, session):
    ids = await seed_call(api, session)
    target = Deal(number="SYN-LEGACY", title="Synthetic legacy", counterparty="Synthetic", owner_id=ids["employee"])
    session.add(target)
    await session.flush()
    target_id = target.id
    await session.commit()
    linked = await api.post(f"/sales/calls/{ids['call']}/link-deal", json={"deal_id": target_id})
    assert linked.status_code == 200 and linked.json()["deal_id"] == target_id and "receipt" not in linked.json()
    await session.execute(update(Stage).where(Stage.code == "new").values(kind="cond_lost"))
    await session.commit()
    before = await effects(session)
    blocked = await api.post(f"/sales/calls/{ids['call']}/link-deal", json={"create": True})
    assert blocked.status_code == 409, blocked.text
    assert await effects(session) == before
    assert await session.scalar(select(CallLog.deal_id).where(CallLog.id == ids["call"])) == target_id
    await session.execute(update(Stage).where(Stage.code == "new").values(kind="normal"))
    await session.commit()
    created = await api.post(f"/sales/calls/{ids['call']}/link-deal", json={"create": True})
    assert created.status_code == 200 and created.json()["deal_id"] != target_id and "receipt" not in created.json()
    assert await session.scalar(select(func.count()).select_from(CallDealCreationReceipt)) == 0


def test_call_receipt_metadata_contains_the_migration_checks():
    from sqlalchemy import CheckConstraint
    names = {constraint.name for constraint in CallDealCreationReceipt.__table__.constraints if isinstance(constraint, CheckConstraint)}
    for suffix in ("installation_positive", "ids_positive", "actor", "uuid", "digest", "objects"):
        assert any(name.endswith("call_creation_" + suffix) for name in names), suffix


async def other_call_actor(session, ids):
    """A different current actor with independently sufficient CRM/book access."""
    user = User(username=f"call-other-{uuid4().hex[:12]}", full_name="Synthetic other actor",
        employee_id=ids["other_employee"], department="Продажи", role="sales", status="active", deal_visibility="all")
    session.add(user)
    await session.flush()
    result = {"user": user.id, "username": user.username, "employee": user.employee_id}
    session.add(AccessGrant(organization_id=ids["org"], subject=user.username, role="reader"))
    await session.commit()
    return result


async def command_body_v2(api, ids):
    response = await api.get(f"/sales/calls/{ids['call']}/deal-creation-context", params={**context_params(ids), "version": "2"})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    context = response.json()
    assert context["version"] == 2 and context["state"] == "not_created" and context["receipt"] is None
    assert context["current_principal"] == f"app_user:{ids['user']}"
    return {"create": True, "creation_command": {"version": 2, "request_key": str(uuid4()),
        "organization_id": ids["org"], "installation_revision": 1, "call_token": context["call_token"],
        "expected_principal": context["current_principal"]}}


@pytest.mark.parametrize("principal", [None, "", "app_user:0", "app_user:01", "app_user:-1", "app_user:+1",
    "employee:7", "app_user:7 ", "app_user:7\n", 7, True],
    ids=["null", "empty", "zero", "leading-zero", "negative", "plus", "other-kind", "space", "newline", "number", "bool"])
def test_call_creation_v2_requires_canonical_principal(principal):
    body = pure_body()
    body["creation_command"].update(version=2, expected_principal=principal)
    with pytest.raises(ValidationError):
        CallLinkDealIn.model_validate(body)


@pytest.mark.parametrize("change", ["missing-principal", "extra", "bool-version", "v1-principal", "v1-null-principal", "unknown-version"])
def test_call_creation_v1_v2_dtos_do_not_mix(change):
    body = pure_body()
    command = body["creation_command"]
    command.update(version=2, expected_principal="app_user:7")
    if change == "missing-principal":
        del command["expected_principal"]
    elif change == "extra":
        command["draft"] = []
    elif change == "bool-version":
        command["version"] = True
    elif change.startswith("v1"):
        command["version"] = 1
        if change == "v1-null-principal":
            command["expected_principal"] = None
    else:
        command["version"] = 3
    with pytest.raises(ValidationError):
        CallLinkDealIn.model_validate(body)


def test_call_creation_v1_v2_hash_golden_vectors_and_dto_types():
    raw = {**pure_body()["creation_command"], "request_key": "01234567-89ab-0000-0000-0123456789ab"}
    v1 = CallLinkDealIn.model_validate({"create": True, "creation_command": raw}).creation_command
    assert type(v1) is CallDealCreationCommand and v1.model_dump(mode="json") == raw
    assert "expected_principal" not in v1.model_dump(mode="json")
    assert creation_hash(42, v1) == "78e0ac2771c22172900bbf5571b173dc460facdae70c0b7e51be33c9104950aa"
    for principal, expected in [("app_user:7", "dfb79d09e0dca82e72cb680a7981902b3aed6f9ceea35ac6be374044fcef6f5e"),
                                ("app_user:8", "d06e0df9b78f0bca0eb679380ac5cfe906b80641d257371932a18e8d12b0e035")]:
        body = {**raw, "version": 2, "expected_principal": principal}
        v2 = CallLinkDealIn.model_validate({"create": True, "creation_command": body}).creation_command
        assert type(v2) is CallDealCreationCommandV2 and v2.model_dump(mode="json") == body
        assert creation_hash(42, v2) == expected


@pytest.mark.parametrize("version", ["0", "3", "02", "true", "２", ""])
async def test_call_creation_get_rejects_noncanonical_version(api, session, version):
    ids = await seed_call(api, session)
    before = await effects(session)
    response = await api.get(f"/sales/calls/{ids['call']}/deal-creation-context", params={**context_params(ids), "version": version})
    assert response.status_code == 422 and response.headers["cache-control"] == "private, no-store"
    assert "current_principal" not in response.json() and await effects(session) == before


async def test_call_creation_get_rejects_duplicate_version_and_keeps_v1_json(api, session):
    ids = await seed_call(api, session)
    path = f"/sales/calls/{ids['call']}/deal-creation-context"
    original = await api.get(path, params=context_params(ids))
    explicit = await api.get(path, params={**context_params(ids), "version": "1"})
    assert original.status_code == explicit.status_code == 200 and original.json() == explicit.json()
    assert "current_principal" not in original.json()
    duplicate = await api.get(path, params=[*context_params(ids).items(), ("version", "1"), ("version", "2")])
    assert duplicate.status_code == 422 and duplicate.headers["cache-control"] == "private, no-store"


async def test_call_creation_v2_reads_v1_history_without_changing_actor_or_hash(api, session):
    ids = await seed_call(api, session)
    body = await command_body(api, ids)
    created = await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)
    assert created.status_code == 201
    historical = created.json()["receipt"]
    other = await other_call_actor(session, ids)
    # Historical author may be renamed/revoked; current reader is independently authorized.
    await session.execute(update(User).where(User.id == ids["user"]).values(full_name="Changed name", role="hr", status="inactive"))
    await session.commit()
    api.headers.update({"X-User": other["username"], "X-User-Roles": "sales"})
    before = await effects(session)
    current = await api.get(f"/sales/calls/{ids['call']}/deal-creation-context", params={**context_params(ids), "version": "2"})
    assert current.status_code == 200 and current.headers["cache-control"] == "private, no-store"
    assert current.json()["version"] == 2 and current.json()["current_principal"] == f"app_user:{other['user']}"
    assert current.json()["receipt"] == historical and historical["version"] == 1
    assert historical["actor"] == f"app_user:{ids['user']}" and await effects(session) == before


async def test_call_creation_v2_exact_replay_and_v1_get_cannot_mislabel_v2_history(api, session):
    ids = await seed_call(api, session)
    body = await command_body_v2(api, ids)
    path = f"/sales/calls/{ids['call']}"
    created = await api.post(path + "/link-deal", json=body)
    assert created.status_code == 201 and created.headers["cache-control"] == "private, no-store"
    value = created.json()
    assert value["version"] == value["receipt"]["version"] == 2
    assert value["current_principal"] == value["receipt"]["actor"] == body["creation_command"]["expected_principal"]
    before = await effects(session)
    await session.execute(update(CallLog).where(CallLog.id == ids["call"]).values(phone_e164="+375290000099"))
    await session.commit()
    replay = await api.post(path + "/link-deal", json=body)
    assert replay.status_code == 201 and replay.json()["receipt"] == value["receipt"]
    current = await api.get(path + "/deal-creation-context", params={**context_params(ids), "version": "2"})
    assert current.status_code == 200 and current.json()["receipt"] == value["receipt"]
    old = await api.get(path + "/deal-creation-context", params=context_params(ids))
    assert old.status_code == 409 and old.headers["cache-control"] == "private, no-store"
    assert "receipt" not in old.json() and "current_principal" not in old.json()
    assert await effects(session) == before


@pytest.mark.parametrize("phase", ["fresh", "replay"])
async def test_call_creation_v2_actor_switch_blocks_before_write_or_replay_and_preserves_command(api, session, phase):
    ids = await seed_call(api, session)
    body = await command_body_v2(api, ids)
    original_body = deepcopy(body)
    path = f"/sales/calls/{ids['call']}/link-deal"
    saved = None
    if phase == "replay":
        response = await api.post(path, json=body)
        assert response.status_code == 201
        saved = response.json()["receipt"]
    other = await other_call_actor(session, ids)
    before = await effects(session)
    api.headers.update({"X-User": other["username"], "X-User-Roles": "sales"})
    denied = await api.post(path, json=body)
    assert denied.status_code == 409 and "Учётная запись изменилась" in denied.json()["detail"]
    assert denied.headers["cache-control"] == "private, no-store"
    assert "receipt" not in denied.json() and await effects(session) == before and body == original_body
    if saved:
        altered = deepcopy(body)
        altered["creation_command"]["expected_principal"] = f"app_user:{other['user']}"
        conflict = await api.post(path, json=altered)
        assert conflict.status_code == 409 and "другая команда" in conflict.json()["detail"]
        assert await effects(session) == before
    api.headers.update({"X-User": ids["username"]})
    resumed = await api.post(path, json=body)
    assert resumed.status_code == 201
    if saved:
        assert resumed.json()["receipt"] == saved and await effects(session) == before
    else:
        after = await effects(session)
        assert {key: after[key] - before[key] for key in before} == {
            "Deal": 1, "CallDealCreationReceipt": 1, "DealItem": 0, "DealDocument": 0, "PriceQuote": 0,
            "ReservationVersion": 0, "StockMovement": 0, "audit": 1, "outbox": 1}


@pytest.mark.parametrize("change", ["scope", "role", "status"])
async def test_call_creation_v2_get_does_not_expose_principal_before_current_acl(api, session, change):
    ids = await seed_call(api, session)
    if change == "scope":
        await session.execute(update(CallLog).where(CallLog.id == ids["call"]).values(owner_id=ids["other_employee"]))
    else:
        await session.execute(update(User).where(User.id == ids["user"]).values(**{change: "hr" if change == "role" else "inactive"}))
    await session.commit()
    response = await api.get(f"/sales/calls/{ids['call']}/deal-creation-context", params={**context_params(ids), "version": "2"})
    assert response.status_code == (404 if change == "scope" else 403)
    assert response.headers["cache-control"] == "private, no-store"
    assert "current_principal" not in response.json() and "receipt" not in response.json()


@pytest.mark.parametrize("change", ["principal", "actor", "actor-fk"])
async def test_call_creation_v2_receipt_binds_principal_to_historical_actor_fk(api, session, change):
    ids = await seed_call(api, session)
    body = await command_body_v2(api, ids)
    assert (await api.post(f"/sales/calls/{ids['call']}/link-deal", json=body)).status_code == 201
    row = await session.scalar(select(CallDealCreationReceipt).where(CallDealCreationReceipt.call_log_id == ids["call"]))
    before = await effects(session)
    copied = SimpleNamespace(**{column.name: deepcopy(getattr(row, column.name)) for column in CallDealCreationReceipt.__table__.columns})
    if change == "actor-fk":
        copied.actor_user_id += 1000
    else:
        copied.original_request["expected_principal"] = f"app_user:{ids['user'] + 1000}"
        copied.request_hash = creation_hash(ids["call"], CallDealCreationCommandV2.model_validate(copied.original_request))
        if change == "actor":
            copied.actor = copied.original_request["expected_principal"]
    with pytest.raises(HTTPException) as failure:
        receipt_out(copied)
    assert failure.value.status_code == 409
    assert await effects(session) == before and receipt_out(row).version == 2
