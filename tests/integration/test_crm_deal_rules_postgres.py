# ruff: noqa: F811 -- imported pytest fixtures
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text

from core.domain.installation import PlatformInstallation
from core.domain.models import AuditLog, Counterparty, CounterpartyBranch, OutboxEvent, User
from modules.accounting.models import AccessGrant, Organization
from modules.hr.models import Employee
from modules.sales import crm_config_templates
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.models import (
    Deal,
    DealNextStepBinding,
    DealNextStepTaskReceipt,
    DealStageEvent,
    DealTask,
    Stage,
)
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401

pytestmark = pytest.mark.integration


def card(stage):
    return {
        "blocks": [{"id": "header", "label": "Основное"}, {"id": "next", "label": "Следующий шаг"}],
        "fields": [
            {"id": "title", "label": "Название", "block": "header", "type": "text",
             "rule": {"mode": "required"}},
            {"id": "nextStep", "label": "Следующий шаг", "block": "next", "type": "text",
             "rule": {"mode": "required", "stages": [stage], "require_task": True}},
            *({"id": field_id, "label": label, "block": "next", "type": field_type}
              for field_id, label, field_type in (
                  ("nextTask", "Задача", "list"), ("nextStatus", "Статус задачи", "choice"),
                  ("nextDue", "Срок задачи", "datetime-local"), ("nextAssignee", "Исполнитель", "list"),
                  ("dealOutcome", "Исход сделки", "choice"), ("nextOperation", "Действие", "choice"),
                  ("nextReason", "Причина переноса", "text"),
              )),
        ],
    }


async def _seed_0220_rows(factory):
    suffix = uuid4().hex[:10]
    number = int(uuid4().hex[:8], 16) % 999_999_998 + 1
    organization = Organization(
        name=f"Synthetic CRM config organization {suffix}", unp=f"{number:09d}", generation=0,
    )
    director = User(
        username=f"crm0221-director-{suffix}", full_name="Synthetic CRM configuration director",
        role="director", status="active", deal_visibility="all",
    )
    specialist = User(
        username=f"crm0221-specialist-{suffix}", full_name="Synthetic CRM configuration specialist",
        role="accountant", status="active", deal_visibility="all",
    )
    request_id = str(uuid4())
    async with factory() as session:
        session.add_all([organization, director, specialist])
        await session.flush()
        session.add(AccessGrant(organization_id=organization.id, subject=director.username, role="reader"))
        session.add(PlatformInstallation(
            id=1, revision=1, organization_id=organization.id, organization_unp=organization.unp,
            request_id=request_id, command_digest="a" * 64, actor=f"app_user:{director.id}",
        ))
        await session.commit()
        return {
            "organization_id": organization.id,
            "organization_name": organization.name,
            "organization_unp": organization.unp,
            "director_id": director.id,
            "director_name": director.username,
            "director_full_name": director.full_name,
            "specialist_id": specialist.id,
            "specialist_name": specialist.username,
            "specialist_full_name": specialist.full_name,
            "installation_request_id": request_id,
        }


async def _wait_blocked(factory, app_name, blocker_pid, *, timeout=8):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        async with factory() as observer:
            rows = (await observer.execute(text(
                "SELECT pid, wait_event_type, :blocker_pid = ANY(pg_blocking_pids(pid)) AS blocked "
                "FROM pg_stat_activity WHERE datname=current_database() AND application_name=:name"
            ), {"blocker_pid": blocker_pid, "name": app_name})).all()
        assert len(rows) <= 1, f"Expected one exact PostgreSQL request for {app_name}, found {len(rows)}"
        if rows and rows[0].wait_event_type == "Lock" and rows[0].blocked:
            return rows[0].pid
        await asyncio.sleep(0.025)
    return None


async def _context(factory):
    ids = await _seed_0220_rows(factory)
    director = {"X-User": ids["director_name"], "X-User-Roles": "director"}
    async with factory() as session:
        stages = dict((await session.execute(
            select(Stage.code, Stage.id).where(Stage.funnel == "new_clients"),
        )).all())
    return ids, director, stages


async def _deal(session, stage, organization_id=None, **fields):
    deal = Deal(
        number=uuid4().hex, title="Учебная сделка", counterparty="Учебный клиент",
        funnel="new_clients", stage=stage, **fields,
    )
    session.add(deal)
    await session.flush()
    if organization_id is not None:
        session.add(DealOwnership(
            deal_id=deal.id, organization_id=organization_id, snapshot={}, evidence="Учебная сделка", actor="test",
        ))
    return deal


async def _publish(api, ids, director, document, expected_version=0, *, funnel="new_clients"):
    response = await api.put(
        f"/sales/organizations/{ids['organization_id']}/crm-config/templates/deal",
        headers=director, params={"installation_revision": 1, "funnel": funnel},
        json={"expected_version": expected_version, "reason": "Проверка правила", "template": document},
    )
    assert response.status_code == 200, response.text
    return response


def _deadline_template(stage):
    template = card(stage)
    template["fields"][1] = {
        "id": "nextDate", "label": "Срок следующего шага", "block": "next",
        "type": "datetime-local", "rule": {"mode": "required", "stages": [stage]},
    }
    template["fields"].append({
        "id": "amount", "label": "Сумма", "block": "header", "type": "number",
        "rule": {"mode": "required", "stages": [stage]},
    })
    return template


@pytest.mark.asyncio
async def test_pg_edit_reads_version_committed_while_waiting_for_organization(issuance_pg, monkeypatch):
    api, factory = issuance_pg
    ids, director, stages = await _context(factory)
    async with factory.begin() as session:
        deal_id = (await _deal(session, "new", ids["organization_id"])).id
    original = crm_config_templates.apply_version
    locked = asyncio.get_running_loop().create_future()
    release = asyncio.Event()
    headers = {**director, "X-Expected-Principal": director["X-User"]}

    async def pending_apply(session, *args, **kwargs):
        result = await original(session, *args, **kwargs)
        locked.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
        await release.wait()
        return result

    monkeypatch.setattr(crm_config_templates, "apply_version", pending_apply)
    publish = asyncio.create_task(_publish(api, ids, director, _deadline_template(stages["qual"])))
    edit = None
    try:
        blocker_pid = await asyncio.wait_for(locked, 10)
        from modules.accounting.gateway import AccountingService

        original_lock = AccountingService.lock_event_organization
        app_name = f"crm-deal-rules-{uuid4().hex[:10]}"

        async def tagged_lock(self, session, organization_id):
            await session.scalar(text("SELECT set_config('application_name', :name, true)"), {"name": app_name})
            await original_lock(self, session, organization_id)

        monkeypatch.setattr(AccountingService, "lock_event_organization", tagged_lock)
        edit = asyncio.create_task(api.patch(f"/sales/deals/{deal_id}", headers=headers, json={"stage": "qual"}))
        assert await _wait_blocked(factory, app_name, blocker_pid) is not None
    finally:
        release.set()
        result = await asyncio.gather(*(task for task in (publish, edit) if task is not None))
    assert result[1].status_code == 422 and result[1].json()["detail"]["ruleVersion"] == 1, result[1].text


def _identity_template(stage):
    template = card(stage)
    template["fields"][1] = {
        "id": "client", "label": "Клиент", "block": "header", "type": "choice",
        "rule": {"mode": "required", "stages": [stage]},
    }
    template["fields"].append({
        "id": "owner", "label": "Ответственный", "block": "header", "type": "choice",
        "rule": {"mode": "required", "stages": [stage]},
    })
    return template


async def _identity_world(factory, org):
    async with factory.begin() as session:
        party = Counterparty(name="Учебный клиент", display_name="Учебный автопарк", unp="713249605")
        outside = Counterparty(name="Другой клиент", unp="623527604")
        employee = Employee(full_name="Учебный менеджер CRM", department="Продажи")
        session.add_all([party, outside, employee])
        await session.flush()
        session.add(User(
            username=f"crm-next-step-{uuid4().hex}", full_name=employee.full_name,
            employee_id=employee.id, department="Продажи", role="sales", status="active",
        ))
        branch = CounterpartyBranch(name="Учебный филиал", legal_entity_id=party.id)
        session.add(branch)
        await session.flush()
        legacy = await _deal(session, "new", org, branch_id=branch.id)
        return legacy.id, party.id, outside.id, employee.id


@pytest.mark.asyncio
async def test_pg_card_step_recovers_legacy_identity_and_binds_exactly_once(issuance_pg):
    api, factory = issuance_pg
    ids, director, stages = await _context(factory)
    org = ids["organization_id"]
    deal_id, party, outside, owner = await _identity_world(factory, org)
    template = _identity_template(stages["new"])
    template["fields"].insert(1, card(stages["new"])["fields"][1])
    custom_id = "custom-" + "a" * 32
    template["fields"].append({
        "id": custom_id, "label": "Количество образцов", "block": "header", "type": "number",
        "rule": {"mode": "required", "stages": [stages["new"]]},
    })
    await _publish(api, ids, director, template)
    path = f"/sales/deals/{deal_id}"
    command = f"{path}/next-step-task-commands"
    key = str(uuid4())
    params = {"organization_id": org, "installation_revision": 1, "version": 5}
    async with factory.begin() as session:
        deal = await session.get(Deal, deal_id)
        deal.next_step = "Получить ответ"
        deal.next_step_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)

    async def context(target_path, target_key, actor=director):
        response = await api.get(f"{target_path}/next-step-task-commands/{target_key}", headers=actor, params=params)
        assert response.status_code == 200, response.text
        current = response.json()
        assert current["version"] == 5
        return current

    async def body(target_path, target_key, actor=director):
        current = await context(target_path, target_key, actor)
        edited = await api.get(target_path, headers=actor)
        assert edited.status_code == 200, edited.text
        return {
            "version": 5, "kind": "other", "request_key": target_key, "organization_id": org,
            "installation_revision": 1, "expected_principal": current["current_principal"],
            **{f"expected_{key}": value for key, value in current["snapshot"].items()},
            "expected_task_id": current["current_task_id"], "expected_rule_version": 1,
            "expected_task_fingerprint": current["current_task_fingerprint"],
            "expected_edit_token": edited.json()["card_edit_token"],
            "next_step": "Получить график поставки",
            "next_step_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
        }

    payload = {**await body(path, key), "owner_id": owner, "counterparty_id": party}
    wrong_counterparty = await api.post(command, headers=director, json={
        **payload, "reason": "Уточнена дата", "counterparty_id": outside,
    })
    assert wrong_counterparty.status_code == 422, wrong_counterparty.text
    assert wrong_counterparty.json()["detail"] == "Филиал не принадлежит выбранному активному контрагенту"
    wrong_rule = await api.post(command, headers=director, json={
        **payload, "reason": "Уточнена дата", "expected_rule_version": 2,
    })
    assert wrong_rule.status_code == 409, wrong_rule.text
    before = (await api.get(path, headers=director)).json()
    assert (before["owner_id"], before["counterparty_id"]) == (None, None)
    assert before["next_step"] == "Получить ответ"
    assert (await context(path, key))["state"] == "not_observed"
    async with factory() as session:
        assert await session.get(DealNextStepBinding, deal_id) is None
        assert await session.scalar(select(func.count(DealTask.id)).where(DealTask.deal_id == deal_id)) == 0
        assert await session.scalar(select(func.count(DealNextStepTaskReceipt.task_id)).where(
            DealNextStepTaskReceipt.deal_id == deal_id,
        )) == 0
        assert await session.scalar(select(func.count(AuditLog.id)).where(
            AuditLog.action == "sales.deal.fields_updated", AuditLog.entity_ref == f"deal:{deal_id}",
        )) == 0
        assert await session.scalar(select(func.count(OutboxEvent.id)).where(
            OutboxEvent.event_type == "sales.deal.ship_deadline.set",
            OutboxEvent.payload["deal_id"].as_integer() == deal_id,
        )) == 0

    payload["reason"] = "Клиент согласовал новый срок"
    payload["fields"] = {
        "amount": 135.25, "probability": 40, "ship_deadline": "2030-01-20",
        "custom_update": {"revision": 0, "values": {custom_id: " 0 "}},
    }
    saved = await api.post(command, headers=director, json=payload)
    assert saved.status_code == 201, saved.text
    receipt = saved.json()
    assert receipt["version"] == 5
    assert receipt["task"]["assignee_id"] == owner and receipt["before"]["owner_id"] is None
    assert receipt["after"]["owner_id"] == owner and receipt["task"]["kind"] == "other"
    task_id = receipt["task"]["id"]
    replay = await api.post(command, headers=director, json=payload)
    assert replay.status_code == 201 and replay.json() == {**receipt, "replayed": True}, replay.text
    confirmed = await context(path, key)
    assert confirmed["receipt"] == replay.json() and confirmed["current_task_id"] == task_id
    changed = await api.post(command, headers=director, json={**payload, "reason": "Другая причина"})
    assert changed.status_code == 409, changed.text
    after = (await api.get(path, headers=director)).json()
    assert after["card_rules"]["problems"] == []
    assert after["card_rules"]["custom_revision"] == 1
    assert after["card_rules"]["custom_fields"][0]["value"] == "0"
    assert (float(after["amount"]), after["probability"], after["ship_deadline"]) == (135.25, 40, "2030-01-20")
    assert (after["owner_id"], after["counterparty_id"], after["branch_id"]) == (owner, party, before["branch_id"])

    async with factory() as session:
        binding = await session.get(DealNextStepBinding, deal_id)
        assert binding.task_id == task_id
        assert await session.scalar(select(func.count(DealTask.id)).where(DealTask.deal_id == deal_id)) == 1
        assert await session.scalar(select(func.count(DealNextStepTaskReceipt.task_id)).where(
            DealNextStepTaskReceipt.deal_id == deal_id,
        )) == 1
        audits = (await session.scalars(select(AuditLog).where(
            AuditLog.action == "sales.deal.fields_updated", AuditLog.entity_ref == f"deal:{deal_id}",
        ))).all()
        assert len(audits) == 1 and audits[0].detail["reason"] == payload["reason"]
        deadline_events = (await session.scalars(select(OutboxEvent).where(
            OutboxEvent.event_type == "sales.deal.ship_deadline.set",
            OutboxEvent.payload["deal_id"].as_integer() == deal_id,
        ))).all()
        assert len(deadline_events) == 1 and deadline_events[0].payload["ship_deadline"] == "2030-01-20"
        assert audits[0].detail["changes"]["next_step_at"] == {
            "before": receipt["before"]["next_step_at"], "after": receipt["after"]["next_step_at"],
        }


@pytest.mark.asyncio
async def test_pg_stage_observations_respects_organization_and_seller_scope(issuance_pg):
    api, factory = issuance_pg
    installation = await _seed_0220_rows(factory)
    organization_id = installation["organization_id"]
    director_name = installation["director_name"]
    suffix = uuid4().hex[:10]
    unp = f"{int(uuid4().hex[:8], 16) % 999_999_998 + 1:09d}"
    entered = datetime(2026, 8, 31, 22, 15)
    reached = entered + timedelta(days=7)
    async with factory.begin() as session:
        foreign_organization = Organization(
            name=f"Synthetic foreign CRM organization {suffix}", unp=unp, generation=0,
        )
        owner_employee = Employee(full_name=f"R9.4 owner {suffix}", department="Продажи", status="active")
        teammate_employee = Employee(full_name=f"R9.4 teammate {suffix}", department="Продажи", status="active")
        session.add_all([foreign_organization, owner_employee, teammate_employee])
        await session.flush()

        owner_name = f"r94-owner-{suffix}"
        teammate_name = f"r94-teammate-{suffix}"
        session.add_all([
            User(
                username=owner_name, full_name=owner_employee.full_name, employee_id=owner_employee.id,
                department="Продажи", role="sales", status="active", deal_visibility="own",
            ),
            User(
                username=teammate_name, full_name=teammate_employee.full_name,
                employee_id=teammate_employee.id, department="Продажи", role="sales",
                status="active", deal_visibility="own",
            ),
            AccessGrant(organization_id=organization_id, subject=owner_name, role="reader"),
            AccessGrant(organization_id=organization_id, subject=teammate_name, role="reader"),
        ])
        await session.flush()

        deals = {}
        for key, owner_id, scope_id in (
            ("owner", owner_employee.id, organization_id),
            ("teammate", teammate_employee.id, organization_id),
            ("foreign_org", owner_employee.id, foreign_organization.id),
        ):
            deal = Deal(
                number=f"R94-{key}-{suffix}", title=f"Synthetic {key} stage observation",
                counterparty="Synthetic buyer", owner_id=owner_id, funnel="new_clients", stage="qual",
                created_at=entered - timedelta(days=1), stage_changed_at=reached,
            )
            session.add(deal)
            await session.flush()
            deals[key] = deal.id
            session.add_all([
                DealOwnership(
                    deal_id=deal.id, organization_id=scope_id, snapshot={},
                    evidence="Synthetic R9.4 owner-scope fixture", actor=director_name,
                ),
                DealStageEvent(
                    deal_id=deal.id, from_stage=None, to_stage="new", changed_at=entered,
                    changed_by=director_name,
                ),
                DealStageEvent(
                    deal_id=deal.id, from_stage="new", to_stage="qual", changed_at=reached,
                    changed_by=director_name,
                ),
            ])

    director = {
        "X-User": director_name, "X-User-Roles": "director", "X-Expected-Principal": director_name,
    }
    seller = {"X-User": owner_name, "X-User-Roles": "sales", "X-Expected-Principal": owner_name}
    params = {
        "funnel": "new_clients", "date_from": "2026-09-01", "date_to": "2026-09-30",
        "as_of": "2026-09-30", "window_days": 14,
    }

    async def report(headers, **filters):
        response = await api.get("/sales/pipeline/stage-observations", headers=headers,
                                 params={**params, **filters})
        assert response.status_code == 200, response.text
        return response.json()

    def completed_ids(result):
        return {
            row["deal_id"] for transition in result["transitions"] for row in transition["completed"]
        }

    director_report = await report(director)
    assert {row["id"] for row in director_report["deal_sources"]} == {deals["owner"], deals["teammate"]}
    assert {row["employee_id"] for row in director_report["owners"]} == {
        owner_employee.id, teammate_employee.id,
    }
    assert completed_ids(director_report) == {deals["owner"], deals["teammate"]}

    seller_report = await report(seller)
    assert {row["id"] for row in seller_report["deal_sources"]} == {deals["owner"]}
    assert {row["employee_id"] for row in seller_report["owners"]} == {owner_employee.id}
    assert completed_ids(seller_report) == {deals["owner"]}

    filtered_other_owner = await report(seller, owner_id=teammate_employee.id)
    assert filtered_other_owner["deal_sources"] == []
    assert {row["employee_id"] for row in filtered_other_owner["owners"]} == {owner_employee.id}
    assert completed_ids(filtered_other_owner) == set()
    assert (await api.get(f"/sales/deals/{deals['teammate']}", headers=seller)).status_code == 404


@pytest.mark.asyncio
async def test_pg_stage_observations_historical_owner_choices_follow_cutoff(issuance_pg):
    api, factory = issuance_pg
    installation = await _seed_0220_rows(factory)
    organization_id = installation["organization_id"]
    director_name = installation["director_name"]
    suffix = uuid4().hex[:10]
    foreign_unp = f"{int(uuid4().hex[:8], 16) % 999_999_998 + 1:09d}"
    entered = datetime(2026, 8, 31, 22, 15)
    reached = entered + timedelta(days=7)
    after_cutoff = datetime(2026, 10, 1, 9)
    async with factory() as session:
        other_stage = await session.scalar(select(Stage).where(
            Stage.funnel != "new_clients", Stage.kind == "normal", Stage.is_active.is_(True),
        ).order_by(Stage.funnel, Stage.sort_order))
    assert other_stage is not None, "Historical funnel fixture needs an active stage outside new_clients"

    async with factory.begin() as session:
        foreign_organization = Organization(
            name=f"Synthetic historical foreign organization {suffix}", unp=foreign_unp, generation=0,
        )
        employees = {
            key: Employee(full_name=f"R9.4 {key} {suffix}", department="Продажи", status="active")
            for key in ("left", "stayed", "entered", "foreign")
        }
        session.add_all([foreign_organization, *employees.values()])
        await session.flush()
        users = {
            key: f"r94-historical-{key}-{suffix}" for key in employees
        }
        session.add_all([
            User(
                username=users[key], full_name=employee.full_name, employee_id=employee.id,
                department="Продажи", role="sales", status="active", deal_visibility="own",
            )
            for key, employee in employees.items()
        ])
        session.add_all([
            AccessGrant(organization_id=organization_id, subject=users[key], role="reader")
            for key in ("left", "stayed", "entered")
        ])
        session.add(AccessGrant(
            organization_id=foreign_organization.id, subject=users["foreign"], role="reader",
        ))
        await session.flush()

        deal_ids = {}
        cases = (
            # A: in new_clients at the cutoff, then moved to another funnel.
            ("left", organization_id, other_stage.funnel, other_stage.code,
             [(None, "new", entered), ("new", "qual", reached), ("qual", other_stage.code, after_cutoff)]),
            # B: remained in new_clients through and after the cutoff.
            ("stayed", organization_id, "new_clients", "qual",
             [(None, "new", entered), ("new", "qual", reached)]),
            # C: created earlier but entered new_clients only after the cutoff.
            ("entered", organization_id, "new_clients", "qual",
             [(None, other_stage.code, entered), (other_stage.code, "new", after_cutoff),
              ("new", "qual", after_cutoff + timedelta(days=7))]),
            # D: valid target-funnel history, but owned by another organization.
            ("foreign", foreign_organization.id, "new_clients", "qual",
             [(None, "new", entered), ("new", "qual", reached)]),
        )
        for key, scope_id, current_funnel, current_stage, events in cases:
            deal = Deal(
                number=f"R94-HIST-{key}-{suffix}", title=f"Synthetic historical owner {key}",
                counterparty="Synthetic buyer", owner_id=employees[key].id,
                funnel=current_funnel, stage=current_stage, created_at=entered - timedelta(days=1),
                stage_changed_at=events[-1][2],
            )
            session.add(deal)
            await session.flush()
            deal_ids[key] = deal.id
            session.add(DealOwnership(
                deal_id=deal.id, organization_id=scope_id, snapshot={},
                evidence="Synthetic historical owner-choice fixture", actor=director_name,
            ))
            session.add_all([
                DealStageEvent(
                    deal_id=deal.id, from_stage=origin, to_stage=target, changed_at=changed_at,
                    changed_by=director_name,
                )
                for origin, target, changed_at in events
            ])
        await session.commit()

    director = {"X-User": director_name, "X-User-Roles": "director"}
    params = {
        "funnel": "new_clients", "date_from": "2026-09-01", "date_to": "2026-09-30",
        "as_of": "2026-09-30", "window_days": 14,
    }

    async def report(**filters):
        response = await api.get("/sales/pipeline/stage-observations", headers=director,
                                 params={**params, **filters})
        assert response.status_code == 200, response.text
        return response.json()

    def owner_options(result):
        return {row["employee_id"] for row in result["owners"]}

    no_filter = await report()
    owner_left = await report(owner_id=employees["left"].id)
    owner_stayed = await report(owner_id=employees["stayed"].id)
    expected_owners = {employees["left"].id, employees["stayed"].id}
    assert owner_options(no_filter) == expected_owners
    assert owner_options(owner_left) == owner_options(owner_stayed) == expected_owners
    assert {row["id"] for row in no_filter["deal_sources"]} == {deal_ids["left"], deal_ids["stayed"]}
    assert {row["id"] for row in owner_left["deal_sources"]} == {deal_ids["left"]}
    assert {row["id"] for row in owner_stayed["deal_sources"]} == {deal_ids["stayed"]}
