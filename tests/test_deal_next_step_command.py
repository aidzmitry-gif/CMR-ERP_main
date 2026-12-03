"""Targeted synthetic checks for atomic next-step/task commands."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from fastapi import HTTPException, Request
from sqlalchemy import event, func, select

from core.domain.installation import PlatformInstallation
from core.domain.models import AuditLog, Counterparty, OutboxEvent, User
from core.services.auth import CurrentUser, get_current_user
from modules.accounting.models import Organization
from modules.hr.models import Employee
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.models import (
    Deal,
    DealMeetingStep,
    DealNextStepTaskReceipt,
    DealStageEvent,
    DealTask,
    DealTaskCreateReceipt,
    DealTaskCrmLink,
    DealWinReceipt,
)
from modules.sales.next_step_command import SALES_TASK_EDITED, command_hash
from tests.accounting.test_postgres import pg_factory as pg_factory
from tests.integration.test_invoice_issuance_postgres import issuance_pg as issuance_pg


async def _make_next_step_world(session, api):
    suffix = uuid4().hex[:10]
    organization = Organization(name="Next-step test org", unp="99900" + suffix[:4])
    employee = Employee(full_name=f"Next-step owner {suffix}", department="Продажи", status="active")
    buyer = Counterparty(name=f"Next-step buyer {suffix}")
    actor = User(username=f"next-step-director-{suffix}", full_name="Next-step director",
                 role="director", status="active", deal_visibility="all")
    session.add_all([organization, employee, buyer, actor])
    await session.flush()
    owner_user = User(username=f"next-step-owner-{suffix}", full_name=employee.full_name,
                      employee_id=employee.id, department="Продажи", role="sales", status="active",
                      deal_visibility="own")
    deal = Deal(number=f"NS-{suffix}", title="Next step command", counterparty=buyer.name,
                owner=employee.full_name, owner_id=employee.id, stage="new", funnel="new_clients")
    session.add_all([owner_user, deal])
    await session.flush()
    session.add_all([
        DealOwnership(deal_id=deal.id, organization_id=organization.id, snapshot={},
                      evidence="synthetic test binding", actor=f"app_user:{actor.id}"),
        PlatformInstallation(id=1, organization_id=organization.id, organization_unp=organization.unp,
                             revision=1, request_id=str(uuid4()), command_digest="0" * 64,
                             actor=f"app_user:{actor.id}"),
    ])
    await session.commit()
    api.headers.update({"X-User": actor.username, "X-User-Roles": "director"})
    return {
        "deal_id": deal.id,
        "actor_id": actor.id,
        "owner_id": employee.id,
        "owner_user_id": owner_user.id,
        "owner_user": owner_user,
        "owner_username": owner_user.username,
        "funnel": deal.funnel,
        "stage": deal.stage,
        "next_step": deal.next_step,
        "next_step_at": deal.next_step_at,
        "path": f"/sales/deals/{deal.id}/next-step-task-commands",
        "ordinary_task_path": f"/sales/deals/{deal.id}/task-commands",
        "organization": organization,
        "organization_id": organization.id,
    }


@pytest_asyncio.fixture
async def next_step_world(session, api):
    return await _make_next_step_world(session, api)


def command(world, *, key=None, at="2026-11-14T10:30:00+03:00"):
    return {
        "version": 1,
        "request_key": str(key or uuid4()),
        "organization_id": world["organization_id"],
        "installation_revision": 1,
        "expected_owner_id": world["owner_id"],
        "expected_funnel": world["funnel"],
        "expected_stage": world["stage"],
        "expected_next_step": world["next_step"],
        "expected_next_step_at": world["next_step_at"].isoformat() + "Z" if world["next_step_at"] else None,
        "next_step": "Позвонить и подтвердить дату поставки",
        "next_step_at": at,
        "kind": "call",
    }


async def ordinary_task_counts(session, deal_id, request_key):
    return {
        "tasks": await session.scalar(select(func.count()).select_from(DealTask).where(DealTask.deal_id == deal_id)),
        "links": await session.scalar(select(func.count()).select_from(DealTaskCrmLink).where(
            DealTaskCrmLink.deal_id == deal_id,
        )),
        "receipts": await session.scalar(select(func.count()).select_from(DealTaskCreateReceipt).where(
            DealTaskCreateReceipt.request_key == request_key,
        )),
        "events": await session.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.event_type == "sales.task.created",
            OutboxEvent.payload["request_key"].as_string() == request_key,
        )),
    }


async def counts(session, deal_id):
    return {
        "tasks": await session.scalar(select(func.count()).select_from(DealTask).where(DealTask.deal_id == deal_id)),
        "links": await session.scalar(select(func.count()).select_from(DealTaskCrmLink).where(DealTaskCrmLink.deal_id == deal_id)),
        "receipts": await session.scalar(select(func.count()).select_from(DealNextStepTaskReceipt).where(DealNextStepTaskReceipt.deal_id == deal_id)),
        "events": await session.scalar(select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.event_type == "sales.task.created", OutboxEvent.payload["deal_id"].as_integer() == deal_id,
        )),
    }


@pytest.mark.asyncio
async def test_sales_work_queue_finds_cyrillic_and_keeps_saved_due_in_sqlite(session, api, next_step_world, monkeypatch):
    world = next_step_world
    deal = await session.get(Deal, world["deal_id"])
    deal.counterparty = "Смешанный Клиент Ёлка"
    await session.commit()
    headers = {"X-User": world["owner_username"], "X-User-Roles": "sales"}
    queue = "/sales/work/queue"
    search = {"search": "КЛИЕНТ ёЛКА"}
    found = await api.get(queue, params=search, headers=headers)
    assert found.status_code == 200, found.text
    assert found.json()["total"] == 1
    restored = await api.get(queue, params={**search, "page": 4, "locate_deal_id": deal.id}, headers=headers)
    assert restored.status_code == 200, restored.text
    assert restored.json()["page"] == 1 and restored.json()["located_deal_id"] == deal.id
    assert restored.json()["alternate_location"] is None
    assert [row["deal_id"] for row in restored.json()["rows"]] == [deal.id]
    with monkeypatch.context() as patch:
        patch.setattr(api._transport.app.state.core.services, "accounting", None)
        crm_only = await api.get(queue, params=search, headers=headers)
        assert crm_only.status_code == 200, crm_only.text
        assert crm_only.json()["invoice_balance_access"] == "unavailable"
        assert crm_only.json()["total"] == 1 and crm_only.json()["rows"][0]["open_invoices"] == []
    due = datetime.now(ZoneInfo("Europe/Minsk")).replace(hour=23, minute=30, microsecond=123456)
    body = {
        **command(world, at=due.isoformat()), "version": 4,
        "expected_principal": f"app_user:{world['owner_user_id']}",
        "expected_next_step_at_provenance": "not_applicable",
        "contact": {"outcome": "no_answer"},
    }
    body.pop("kind")
    saved = await api.post(world["path"], json=body, headers=headers)
    assert saved.status_code == 201, saved.text
    planned = await api.get(queue, params={**search, "view": "planned"}, headers=headers)
    assert planned.status_code == 200, planned.text
    current = planned.json()
    assert current["total"] == current["handled_today"] == current["planned_today"] == 1
    assert datetime.fromisoformat(current["rows"][0]["next_step_due"]) == due
    moved_response = await api.get(queue, params={**search, "page": 2, "locate_deal_id": deal.id}, headers=headers)
    assert moved_response.status_code == 200, moved_response.text
    moved = moved_response.json()
    assert moved["page"] == 2 and moved["located_deal_id"] is None
    assert moved["alternate_location"] == {"view": "planned", "page": 1} and moved["rows"] == []
    filtered = (await api.get(queue, params={"search": "Другой клиент", "locate_deal_id": deal.id},
                              headers=headers)).json()
    assert filtered["alternate_location"] is None and filtered["located_deal_id"] is None


@pytest.mark.asyncio
async def test_sales_work_queue_uses_only_the_current_bound_meeting(session, api, next_step_world):
    world = next_step_world
    deal = await session.get(Deal, world["deal_id"])
    due = datetime.now(timezone.utc) + timedelta(days=2)
    deal.stage = "meeting"
    deal.next_step = "Встреча с покупателем"
    deal.next_step_at = due.replace(tzinfo=None)
    task = DealTask(deal_id=deal.id, kind="meeting", title=deal.next_step, due_at=deal.next_step_at)
    session.add(task)
    await session.commit()
    headers = {"X-User": world["owner_username"], "X-User-Roles": "sales"}

    async def queue_row(view):
        response = await api.get("/sales/work/queue", params={"view": view}, headers=headers)
        assert response.status_code == 200, response.text
        [row] = response.json()["rows"]
        assert row["deal_id"] == deal.id
        return row

    copied = await queue_row("todo")
    assert copied["step_status"] == "unverified" and copied["next_step_due"] is None

    session.add(DealMeetingStep(deal_id=deal.id, task_id=task.id))
    await session.commit()
    planned = await queue_row("planned")
    assert planned["step_status"] == "future"
    assert datetime.fromisoformat(planned["next_step_due"]) == due

    task.due_at += timedelta(hours=2)
    await session.commit()
    inconsistent = await queue_row("todo")
    assert inconsistent["step_status"] == "unverified" and inconsistent["next_step_due"] is None


@pytest.mark.asyncio
async def test_atomic_meeting_keeps_its_assignee_when_deal_moves_to_another_seller(session, api, next_step_world):
    world = next_step_world
    due = datetime.now(timezone.utc) + timedelta(days=2)
    response = await api.post(world["path"], json={**command(world, at=due.isoformat()), "kind": "meeting"})
    assert response.status_code == 201, response.text
    task = response.json()["task"]

    replacement = Employee(full_name="Условный новый ответственный", status="active")
    session.add(replacement)
    await session.flush()
    session.add(User(username="queue-step-replacement", full_name=replacement.full_name, role="sales",
                     employee_id=replacement.id, deal_visibility="own", status="active"))
    deal = await session.get(Deal, world["deal_id"])
    deal.owner_id = replacement.id
    await session.commit()

    response = await api.get("/sales/work/queue", headers={"X-User": "queue-step-replacement", "X-User-Roles": "sales"})
    assert response.status_code == 200, response.text
    [row] = response.json()["rows"]
    assert row["next_step_task"]["id"] == task["id"]
    assert row["next_step_task"]["assignee_id"] == world["owner_id"]
    assert row["next_step_due"] is None


@pytest.mark.asyncio
async def test_sales_work_continuation_skips_visited_within_search_without_writing(session, api, next_step_world):
    world = next_step_world
    current = await session.get(Deal, world["deal_id"])
    current.counterparty = "Клиент Ёлка"
    next_deals = [
        Deal(number=f"{current.number}-{index}", title="Заявка", counterparty=client,
             owner_id=world["owner_id"], stage="new", funnel="new_clients")
        for index, client in enumerate(("Сосед", "Клиент Ёлка", "Клиент Ёлка"))
    ]
    session.add_all(next_deals)
    await session.flush()
    session.add_all(DealOwnership(
        deal_id=deal.id, organization_id=world["organization_id"], snapshot={},
        evidence="synthetic queue continuation", actor=f"app_user:{world['actor_id']}",
    ) for deal in next_deals)
    await session.commit()

    headers = {"X-User": world["owner_username"], "X-User-Roles": "sales"}
    search = "клиент ёЛКА"
    queue = "/sales/work/queue"
    before = (await api.get(queue, params={"search": search}, headers=headers)).json()
    assert [row["deal_id"] for row in before["rows"]] == [current.id, next_deals[1].id, next_deals[2].id]
    continuation = await api.post(queue + "/continuation", json={
        "current_deal_id": current.id, "search": search,
        "visited_deal_ids": [next_deals[1].id, next_deals[1].id],
    }, headers=headers)
    assert continuation.status_code == 200, continuation.text
    assert continuation.json()["successor"] == {"deal_id": next_deals[2].id, "page": 1, "wrapped": False}
    filtered = await api.post(queue + "/continuation", json={
        "current_deal_id": next_deals[0].id, "search": search,
    }, headers=headers)
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["successor"] is None and filtered.json()["located_deal_id"] is None
    after = (await api.get(queue, params={"search": search}, headers=headers)).json()
    assert after == before
    assert (await api.get("/sales/work/history", headers=headers)).json()["total"] == 0


@pytest.mark.asyncio
async def test_sales_work_history_keeps_exact_saved_result_and_checks_current_access(session, api, next_step_world):
    world = next_step_world
    author = {"X-User": world["owner_username"], "X-User-Roles": "sales"}
    history_path = "/sales/work/history"
    due = datetime.now(ZoneInfo("Europe/Minsk")).replace(hour=23, minute=30, microsecond=123456)
    old = await api.post(world["path"], json=command(world), headers=author)
    assert old.status_code == 201, old.text
    body = {
        **command(world, at=due.isoformat()), "version": 4,
        "expected_principal": f"app_user:{world['owner_user_id']}",
        "expected_next_step": old.json()["after"]["next_step"],
        "expected_next_step_at": "2026-11-14T07:30:00.000000",
        "expected_next_step_at_provenance": "unknown",
        "next_step": "Согласовать отгрузку после звонка",
        "contact": {"outcome": "agreed", "note": "Исходная заметка продавца"},
    }
    body.pop("kind")
    saved = await api.post(world["path"], json=body, headers=author)
    assert saved.status_code == 201, saved.text
    stored = saved.json()
    replay = await api.post(world["path"], json=body, headers=author)
    assert replay.json()["replayed"] is True

    task = await session.get(DealTask, stored["task"]["id"])
    task.title = "Изменённая задача"
    event = await session.get(OutboxEvent, stored["event_id"])
    event.processed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    deal = await session.get(Deal, world["deal_id"])
    deal.closed_date = due.date().isoformat()
    await session.commit()

    history = await api.get(history_path, params={"deal_id": world["deal_id"]}, headers=author)
    assert history.status_code == 200, history.text
    assert history.headers["cache-control"] == "private, no-store"
    page = history.json()
    assert page["total"] == len(page["rows"]) == 1
    row = page["rows"][0]
    assert row["request_key"] == body["request_key"] and row["contact"] == body["contact"]
    assert row["next_step"] == body["next_step"]
    assert datetime.fromisoformat(row["next_step_due"]) == due
    assert datetime.fromisoformat(row["saved_at"]) == datetime.fromisoformat(stored["created_at"])
    assert row["deal_url"] == f"/crm/deals/{world['deal_id']}"
    linked_deal = await api.get(row["deal_url"].replace("/crm/", "/sales/", 1), headers=author)
    assert linked_deal.status_code == 200, linked_deal.text
    assert row["deal_number"] == linked_deal.json()["number"]
    empty = (await api.get(history_path, params={"page": 2}, headers=author)).json()
    assert empty["total"] == 1 and empty["rows"] == []
    director = await api.get(history_path)
    assert director.status_code == 200 and director.json()["total"] == 0, director.text

    original_owner_id = deal.owner_id
    deal.owner_id = None
    await session.commit()
    hidden = await api.get(history_path, params={"deal_id": world["deal_id"]}, headers=author)
    assert hidden.status_code == 200 and hidden.json()["total"] == 0, hidden.text
    assert "Исходная заметка продавца" not in hidden.text

    deal.owner_id = original_owner_id
    event.payload = {**event.payload, "entity_ref": "deal:wrong-test-value"}
    await session.commit()
    corrupt = await api.get(history_path, headers=author)
    assert corrupt.status_code == 409 and corrupt.headers["cache-control"] == "private, no-store"
    assert "Исходная заметка продавца" not in corrupt.text


@pytest.mark.asyncio
async def test_sales_work_drafts_keep_variants_days_and_versions_separate(session, api, next_step_world):
    world = next_step_world
    seller = {"X-User": world["owner_username"], "X-User-Roles": "sales"}
    url = f"/sales/work/drafts/{world['deal_id']}"
    empty = await api.get(url, headers=seller)
    assert empty.status_code == 200, empty.text
    assert empty.headers["cache-control"] == "private, no-store"
    context = empty.json()
    assert context["drafts"] == []
    today = {"work_day": context["work_day"]}
    yesterday = {"work_day": (datetime.fromisoformat(today["work_day"]).date() - timedelta(days=1)).isoformat()}
    first = {
        "organization_id": context["organization_id"],
        "installation_revision": context["installation_revision"],
        "expected_principal": context["principal"], "expected_revision": 0,
        "content": {"note": " Набросок продавца ", "next_step_at": "18.11."},
    }
    missing_day = await api.put(url + "/quote", json=first, headers=seller)
    assert missing_day.status_code == 422
    a = await api.put(url + "/quote", params=today, json=first, headers=seller)
    assert a.status_code == 200, a.text
    assert a.json()["revision"] == 1
    assert a.json()["content"]["note"] == first["content"]["note"]
    assert (await api.put(url + "/quote", params=today, json=first, headers=seller)).json() == a.json()

    b = {**first, "expected_revision": 1, "content": {"note": "Новая версия"}}
    assert (await api.put(url + "/quote", params=today, json=b, headers=seller)).json()["revision"] == 2
    stale = await api.put(url + "/quote", params=today, json={**b, "content": None}, headers=seller)
    assert stale.status_code == 409 and "Новая версия" not in stale.text
    promise = {**first, "content": {"promise_amount": "1,", "promise_date": "02.12."}}
    assert (await api.put(url + "/promise", params=today, json=promise, headers=seller)).status_code == 200
    yesterday_saved = await api.put(url + "/quote", params=yesterday, json=first, headers=seller)
    assert yesterday_saved.status_code == 200
    readback = (await api.get(url, params=today, headers=seller)).json()
    by_outcome = {draft["outcome"]: draft for draft in readback["drafts"]}
    assert by_outcome["quote"]["content"]["note"] == "Новая версия"
    assert by_outcome["promise"]["content"]["promise_amount"] == "1,"
    assert (await api.get(url, params=yesterday, headers=seller)).json()["drafts"] == [yesterday_saved.json()]
    assert (await api.get(url)).json()["drafts"] == []
    switch_actor = await api.put(url + "/quote", params=today, json=first)
    assert switch_actor.status_code == 409
    queue = await api.get("/sales/work/queue", headers=seller)
    assert queue.status_code == 200, queue.text
    assert queue.headers["cache-control"] == "private, no-store"
    assert [row["draft_outcome"] for row in queue.json()["rows"]] == ["promise"]
    assert "Новая версия" not in queue.text and "promise_amount" not in queue.text

    discarded = {**b, "expected_revision": 2, "content": None}
    c = (await api.put(url + "/quote", params=today, json=discarded, headers=seller)).json()
    assert c["revision"] == 3 and c["content"] is None
    assert (await api.put(url + "/quote", params=today, json=discarded, headers=seller)).json() == c
    assert (await api.put(url + "/quote", params=today, json=first, headers=seller)).status_code == 409
    new = await api.put(url + "/quote", params=today, json={**first, "expected_revision": 3}, headers=seller)
    assert new.json()["revision"] == 4

    installation = await session.get(PlatformInstallation, 1)
    installation.revision += 1
    await session.commit()
    next_queue = await api.get("/sales/work/queue", headers=seller)
    assert next_queue.status_code == 200, next_queue.text
    assert [row["draft_outcome"] for row in next_queue.json()["rows"]] == [None]
    assert (await api.get(url, params=today, headers=seller)).json()["drafts"] == []
    assert (await api.put(url + "/quote", params=today, json=first, headers=seller)).status_code == 409
    assert (await api.get("/sales/work/history", headers=seller)).json()["total"] == 0
    assert await counts(session, world["deal_id"]) == {"tasks": 0, "links": 0, "receipts": 0, "events": 0}


@pytest.mark.asyncio
async def test_sales_work_contact_consumes_only_the_confirmed_draft(session, api, next_step_world, monkeypatch):
    world = next_step_world
    author = {"X-User": world["owner_username"], "X-User-Roles": "sales"}
    draft_path = f"/sales/work/drafts/{world['deal_id']}"
    opened = (await api.get(draft_path, headers=author)).json()
    day = {"work_day": opened["work_day"]}
    due = datetime.fromisoformat(day["work_day"]).replace(hour=23, minute=30, tzinfo=ZoneInfo("Europe/Minsk"))
    draft_input = {
        "organization_id": opened["organization_id"], "installation_revision": opened["installation_revision"],
        "expected_principal": opened["principal"], "expected_revision": 0,
        "content": {"note": "  Внутренний черновик  ", "next_step_at": "18.11."},
    }
    draft_url = draft_path + "/quote"
    initial = await api.put(draft_url, params=day, json=draft_input, headers=author)
    assert initial.status_code == 200 and initial.json()["revision"] == 1
    adjacent = await api.put(draft_path + "/agreed", params=day, json=draft_input, headers=author)
    assert adjacent.status_code == 200

    body = {
        **command(world, at=due.isoformat()), "version": 4,
        "expected_principal": opened["principal"], "expected_next_step_at_provenance": "not_applicable",
        "contact": {"outcome": "quote", "note": "Согласовали предложение"},
        "draft": {**day, "revision": 1},
    }
    body.pop("kind")
    core = api._transport.app.state.core

    def fail_after_consumption(*_args, **_kwargs):
        raise HTTPException(503, "Синтетическая ошибка сохранения события")

    with monkeypatch.context() as patch:
        patch.setattr(core.event_bus, "emit", fail_after_consumption)
        failed = await api.post(world["path"], json=body, headers=author)
        assert failed.status_code == 503
    intact = {row["outcome"]: row for row in (await api.get(draft_path, params=day, headers=author)).json()["drafts"]}
    assert intact == {"quote": initial.json(), "agreed": adjacent.json()}
    assert await counts(session, world["deal_id"]) == {"tasks": 0, "links": 0, "receipts": 0, "events": 0}

    saved = await api.post(world["path"], json=body, headers=author)
    assert saved.status_code == 201, saved.text
    confirmed = saved.json()
    assert "draft_recovery" not in confirmed and "Внутренний черновик" not in saved.text
    assert "undo_basis" not in confirmed
    receipt = await session.get(DealNextStepTaskReceipt, body["request_key"])
    original_result = dict(receipt.original_result)
    recovery = original_result["draft_recovery"]
    assert recovery == {**body["draft"], "content": initial.json()["content"]}
    outbox = await session.get(OutboxEvent, confirmed["event_id"])
    assert outbox.payload["draft_recovery_sha256"] == command_hash(recovery)
    assert original_result["undo_basis"] == {"prior_task": None, "receivable_sha256": None}
    assert outbox.payload["undo_basis_sha256"] == command_hash(original_result["undo_basis"])
    assert "Внутренний черновик" not in str(outbox.payload)
    current = {row["outcome"]: row for row in (await api.get(draft_path, params=day, headers=author)).json()["drafts"]}
    assert current["quote"]["revision"] == 2 and current["quote"]["content"] is None
    assert current["agreed"] == adjacent.json()
    fresh = await api.put(draft_url, params=day, headers=author, json={
        **draft_input, "expected_revision": 2, "content": {"note": "Новый текст из второй вкладки"},
    })
    assert fresh.status_code == 200 and fresh.json()["revision"] == 3
    replay = await api.post(world["path"], json=body, headers=author)
    assert replay.status_code == 201 and replay.json() == {**confirmed, "replayed": True}
    altered = await api.post(world["path"], json={**body, "draft": {**day, "revision": 3}}, headers=author)
    assert altered.status_code == 409
    stale = await api.post(world["path"], headers=author, json={
        **body, "request_key": str(uuid4()), "expected_next_step": confirmed["after"]["next_step"],
        "expected_next_step_at": confirmed["after"]["next_step_at"], "expected_next_step_at_provenance": "unknown",
    })
    assert stale.status_code == 409 and "Черновик" in stale.json()["detail"]
    reopened = (await api.get(draft_path, params=day, headers=author)).json()["drafts"]
    assert next(row for row in reopened if row["outcome"] == "quote") == fresh.json()
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}
    history = await api.get("/sales/work/history", headers=author)
    assert history.json()["total"] == 1 and "Внутренний черновик" not in history.text
    planned = (await api.get("/sales/work/queue", params={"view": "planned"}, headers=author)).json()
    assert planned["total"] == 1 and planned["rows"][0]["deal_id"] == world["deal_id"]

    task_url = f"/sales/tasks/{confirmed['task']['id']}"
    for title in ("Промежуточная правка", confirmed["task"]["title"], confirmed["task"]["title"]):
        edit = await api.patch(task_url, json={"title": title}, headers=author)
        assert edit.status_code == 200 and edit.json()["title"] == title
    audit = (await session.scalars(select(AuditLog).where(
        AuditLog.action == SALES_TASK_EDITED, AuditLog.entity_ref == f"task:{confirmed['task']['id']}",
    ).order_by(AuditLog.id))).all()
    assert len(audit) == 2
    assert all(row.detail == {"deal_id": world["deal_id"], "changed_fields": ["title"]} for row in audit)
    assert (await api.post(world["path"], json=body, headers=author)).json() == {**confirmed, "replayed": True}

    invalid_snapshots = [
        {"draft_recovery": {**recovery, "content": {**recovery["content"], "note": "Повреждённый снимок"}}},
        {"undo_basis": {"prior_task": {"source": "atomic", "id": 5000, "sha256": "a" * 64},
                        "receivable_sha256": None}},
    ]
    for invalid_snapshot in invalid_snapshots:
        await session.execute(DealNextStepTaskReceipt.__table__.update()
                              .where(DealNextStepTaskReceipt.request_key == body["request_key"])
                              .values(original_result={**original_result, **invalid_snapshot}))
        await session.commit()
        invalid = await api.get("/sales/work/history", headers=author)
        assert invalid.status_code == 409 and "Повреждённый снимок" not in invalid.text


async def test_atomic_command_uses_owner_and_normalizes_utc_and_exact_replay_once(session, api, next_step_world):
    world = next_step_world
    body = command(world)
    commits = []
    event.listen(session.sync_session, "before_commit", lambda *_: commits.append(1))
    first = await api.post(world["path"], json=body)
    assert first.status_code == 201, first.text
    assert first.headers["cache-control"] == "private, no-store"
    result = first.json()
    assert result["state"] == "committed"
    assert result["task"]["assignee_id"] == world["owner_id"]
    assert result["task"]["link_deal_id"] == world["deal_id"]
    assert result["task"]["due_at"] == "2026-11-14T07:30:00Z"
    assert result["after"]["next_step_at"] == "2026-11-14T07:30:00Z"
    assert commits == [1]

    owner_user = await session.scalar(select(User).where(User.employee_id == world["owner_id"]))
    owner_user.status = "inactive"
    owner_employee = await session.get(Employee, world["owner_id"])
    owner_employee.status = "inactive"
    await session.commit()
    commits.clear()
    replay = await api.post(world["path"], json=body)
    assert replay.status_code == 201, replay.text
    assert replay.json()["replayed"] is True
    assert replay.json()["task"] == result["task"]
    assert commits == []
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}


@pytest.mark.asyncio
async def test_same_key_different_command_conflicts_and_stale_owner_has_no_effect(session, api, next_step_world):
    world = next_step_world
    key = str(uuid4())
    body = command(world, key=key)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text
    changed = {**body, "next_step": "Другой текст"}
    conflict = await api.post(world["path"], json=changed)
    assert conflict.status_code == 409
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}

    # This test uses a director with all-deal scope so the CAS, rather than the
    # own-visibility 404, is what detects a reassigned owner.
    other_employee = Employee(full_name="Next-step replacement owner", department="Продажи", status="active")
    session.add(other_employee)
    await session.flush()
    session.add(User(username="next-step-replacement-owner", full_name=other_employee.full_name,
                     employee_id=other_employee.id, department="Продажи", role="sales", status="active"))
    live_deal = await session.get(Deal, world["deal_id"])
    live_deal.owner_id = other_employee.id
    await session.commit()
    stale = await api.post(world["path"], json=command(world, key=str(uuid4())))
    assert stale.status_code == 409
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}


@pytest.mark.asyncio
async def test_unassigned_deal_refuses_task_and_receipt_read_is_inconclusive_when_absent(session, api, next_step_world):
    world = next_step_world
    live_deal = await session.get(Deal, world["deal_id"])
    live_deal.owner_id = None
    await session.commit()
    body = command(world)
    body["expected_owner_id"] = None
    refused = await api.post(world["path"], json=body)
    assert refused.status_code == 422, refused.text
    assert await counts(session, world["deal_id"]) == {"tasks": 0, "links": 0, "receipts": 0, "events": 0}

    read = await api.get(f"{world['path']}/{body['request_key']}", params={
        "organization_id": world["organization_id"], "installation_revision": 1,
    })
    assert read.status_code == 200, read.text
    assert read.json() == {"state": "not_observed", "request_key": body["request_key"], "receipt": None}
    assert "safe_to_retry" not in read.json()


@pytest.mark.asyncio
async def test_receipt_reconcile_requires_current_acl_and_rollback_keeps_all_rows_absent(session, api, next_step_world, monkeypatch):
    world = next_step_world
    core = api._transport.app.state.core
    original_emit = core.event_bus.emit

    def fail_emit(*_args, **_kwargs):
        raise HTTPException(503, "synthetic outbox failure")

    monkeypatch.setattr(core.event_bus, "emit", fail_emit)
    failed_body = command(world)
    before_step = (world["next_step"], world["next_step_at"])
    failed = await api.post(world["path"], json=failed_body)
    assert failed.status_code == 503
    assert await counts(session, world["deal_id"]) == {"tasks": 0, "links": 0, "receipts": 0, "events": 0}
    still_before = await session.execute(select(Deal.next_step, Deal.next_step_at).where(Deal.id == world["deal_id"]))
    assert still_before.one() == before_step

    monkeypatch.setattr(core.event_bus, "emit", original_emit)
    body = command(world)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text
    receipt_path = f"{world['path']}/{body['request_key']}"
    params = {"organization_id": world["organization"].id, "installation_revision": 1}
    visible = await api.get(receipt_path, params=params)
    assert visible.status_code == 200 and visible.json()["state"] == "committed"
    assert visible.json()["receipt"]["replayed"] is True

    actor = await session.get(User, world["actor_id"])
    actor.status = "inactive"
    await session.commit()
    denied = await api.get(receipt_path, params=params)
    assert denied.status_code == 403
    assert denied.headers["cache-control"] == "private, no-store"
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}


@pytest.mark.asyncio
async def test_expected_legacy_step_text_is_compared_without_whitespace_normalization(session, api, next_step_world):
    world = next_step_world
    exact_legacy = "  old step with significant padding  "
    deal = await session.get(Deal, world["deal_id"])
    deal.next_step = exact_legacy
    await session.commit()
    world["next_step"] = exact_legacy

    result = await api.post(world["path"], json=command(world))
    assert result.status_code == 201, result.text
    assert result.json()["before"]["next_step"] == exact_legacy
    assert result.json()["after"]["next_step"] == "Позвонить и подтвердить дату поставки"


@pytest.mark.asyncio
async def test_get_receipt_after_org_switch_away_and_back_uses_current_revision(session, api, next_step_world):
    world = next_step_world
    body = command(world)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text

    second_org = Organization(name="Next-step second org", unp="99800" + uuid4().hex[:4])
    session.add(second_org)
    await session.flush()
    installation = await session.get(PlatformInstallation, 1)
    installation.organization_id = second_org.id
    installation.organization_unp = second_org.unp
    installation.revision = 2
    await session.commit()
    installation.organization_id = world["organization_id"]
    installation.organization_unp = world["organization"].unp
    installation.revision = 3
    await session.commit()

    receipt_path = f"{world['path']}/{body['request_key']}"
    current_context = await api.get(receipt_path, params={
        "organization_id": world["organization_id"], "installation_revision": 3,
    })
    assert current_context.status_code == 200, current_context.text
    assert current_context.json()["state"] == "committed"
    assert current_context.json()["receipt"]["installation_revision"] == 1

    old_post = await api.post(world["path"], json=body)
    assert old_post.status_code == 409
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}


@pytest.mark.asyncio
async def test_receipt_replay_rejects_corrupt_original_result(session, api, next_step_world):
    world = next_step_world
    body = command(world)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text

    receipt = await session.get(DealNextStepTaskReceipt, body["request_key"])
    corrupted = dict(receipt.original_result)
    corrupted["task"] = {**corrupted["task"], "title": "Tampered original result"}
    await session.execute(
        DealNextStepTaskReceipt.__table__.update()
        .where(DealNextStepTaskReceipt.request_key == body["request_key"])
        .values(original_result=corrupted)
    )
    await session.commit()
    replay = await api.post(world["path"], json=body)
    assert replay.status_code == 409


@pytest.mark.asyncio
async def test_own_actor_can_read_receipt_but_foreign_own_actor_is_hidden(session, api, next_step_world):
    world = next_step_world
    api.headers.update({"X-User": world["owner_username"], "X-User-Roles": "sales"})
    body = command(world)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text

    own = await api.get(f"{world['path']}/{body['request_key']}", params={
        "organization_id": world["organization_id"], "installation_revision": 1,
    })
    assert own.status_code == 200, own.text
    assert own.json()["state"] == "committed"
    assert own.json()["receipt"]["actor_user_id"] == world["owner_user_id"]

    foreign_employee = Employee(full_name="Next-step foreign owner", department="Продажи", status="active")
    session.add(foreign_employee)
    await session.flush()
    foreign_user = User(username="next-step-foreign-user", full_name=foreign_employee.full_name,
                        employee_id=foreign_employee.id, department="Продажи", role="sales",
                        status="active", deal_visibility="own")
    session.add(foreign_user)
    await session.commit()
    api.headers.update({"X-User": foreign_user.username, "X-User-Roles": "sales"})
    hidden = await api.get(f"{world['path']}/{body['request_key']}", params={
        "organization_id": world["organization_id"], "installation_revision": 1,
    })
    assert hidden.status_code == 404
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}


@pytest.mark.asyncio
async def test_all_scope_actor_cannot_read_another_actors_receipt(session, api, next_step_world):
    world = next_step_world
    body = command(world)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text

    other_actor = User(username="next-step-other-director", full_name="Other director",
                       role="director", status="active", deal_visibility="all")
    session.add(other_actor)
    await session.commit()
    api.headers.update({"X-User": other_actor.username, "X-User-Roles": "director"})
    response = await api.get(f"{world['path']}/{body['request_key']}", params={
        "organization_id": world["organization_id"], "installation_revision": 1,
    })
    assert response.status_code == 409
    assert "receipt" not in response.json()


@pytest.mark.asyncio
async def test_selected_other_organization_cannot_read_receipt(session, api, next_step_world):
    world = next_step_world
    body = command(world)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text

    other_org = Organization(name="Next-step foreign selected org", unp="99700" + uuid4().hex[:4])
    session.add(other_org)
    await session.flush()
    installation = await session.get(PlatformInstallation, 1)
    installation.organization_id = other_org.id
    installation.organization_unp = other_org.unp
    installation.revision = 2
    await session.commit()
    response = await api.get(f"{world['path']}/{body['request_key']}", params={
        "organization_id": other_org.id, "installation_revision": 2,
    })
    assert response.status_code == 409
    assert "receipt" not in response.json()


@pytest.mark.parametrize("part", ["before", "after", "task.title", "task.kind", "task.due_at", "task.assignee_id"])
@pytest.mark.asyncio
async def test_replay_rejects_tampering_in_each_immutable_result_part(session, api, next_step_world, part):
    world = next_step_world
    body = command(world)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text

    receipt = await session.get(DealNextStepTaskReceipt, body["request_key"])
    corrupted = dict(receipt.original_result)
    if part == "before":
        corrupted["before"] = {**corrupted["before"], "next_step": "tampered-before"}
    elif part == "after":
        corrupted["after"] = {**corrupted["after"], "next_step": "tampered-after"}
    else:
        task = dict(corrupted["task"])
        field, _, _ = part.partition(".")
        name = part.split(".", 1)[1]
        replacements = {
            "title": "tampered-title",
            "kind": "email",
            "due_at": "2026-11-15T08:30:00Z",
            "assignee_id": world["owner_id"] + 1,
        }
        task[name] = replacements[name]
        corrupted[field] = task
    await session.execute(
        DealNextStepTaskReceipt.__table__.update()
        .where(DealNextStepTaskReceipt.request_key == body["request_key"])
        .values(original_result=corrupted)
    )
    await session.commit()

    replay = await api.post(world["path"], json=body)
    assert replay.status_code == 409, f"{part}: {replay.text}"
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}


@pytest.mark.asyncio
async def test_receipt_stays_historical_after_task_is_edited_and_completed(session, api, next_step_world):
    world = next_step_world
    body = command(world)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text
    original = created.json()
    task_id = original["task"]["id"]

    edited = await api.patch(f"/sales/tasks/{task_id}", json={
        "title": "Текущая задача после изменения",
        "kind": "email",
        "due_at": "2026-11-15T10:00:00Z",
        "status": "done",
        "result": "Подтверждено по телефону",
    })
    assert edited.status_code == 200, edited.text
    assert edited.json()["title"] == "Текущая задача после изменения"
    assert edited.json()["status"] == "done"

    receipt_path = f"{world['path']}/{body['request_key']}"
    params = {"organization_id": world["organization_id"], "installation_revision": 1}
    read = await api.get(receipt_path, params=params)
    assert read.status_code == 200, read.text
    assert read.json()["receipt"]["task"] == original["task"]
    replay = await api.post(world["path"], json=body)
    assert replay.status_code == 201, replay.text
    assert replay.json()["replayed"] is True
    assert replay.json()["task"] == original["task"]

    current_task = await session.scalar(
        select(DealTask).where(DealTask.id == task_id).execution_options(populate_existing=True)
    )
    assert (current_task.title, current_task.kind, current_task.status) == (
        "Текущая задача после изменения", "email", "done",
    )
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}


@pytest.mark.asyncio
async def test_old_org_a_context_is_rejected_after_selection_switches_to_b(session, api, next_step_world):
    world = next_step_world
    body = command(world)
    created = await api.post(world["path"], json=body)
    assert created.status_code == 201, created.text

    organization_b = Organization(name="Next-step currently selected B", unp="99600" + uuid4().hex[:4])
    session.add(organization_b)
    await session.flush()
    organization_b_id = organization_b.id
    installation = await session.get(PlatformInstallation, 1)
    installation.organization_id = organization_b_id
    installation.organization_unp = organization_b.unp
    installation.revision = 2
    await session.commit()

    receipt_path = f"{world['path']}/{body['request_key']}"
    stale_a = await api.get(receipt_path, params={
        "organization_id": world["organization_id"], "installation_revision": 1,
    })
    selected_b = await api.get(receipt_path, params={
        "organization_id": organization_b_id, "installation_revision": 2,
    })
    assert stale_a.status_code == selected_b.status_code == 409
    for response in (stale_a, selected_b):
        assert "receipt" not in response.json()
        assert body["request_key"] not in response.text
    assert await counts(session, world["deal_id"]) == {"tasks": 1, "links": 1, "receipts": 1, "events": 1}


@pytest.mark.asyncio
async def test_pg_seller_task_command_retries_once_and_reconciles(issuance_pg):
    api, factory = issuance_pg
    async with factory() as session:
        world = await _make_next_step_world(session, api)
        headers = {"X-User": world["owner_username"], "X-User-Roles": "sales"}
        path = world["ordinary_task_path"]

        context = await api.get(f"/sales/deals/{world['deal_id']}/task-command-context", headers=headers)
        assert context.status_code == 200, context.text
        scope = context.json()
        assert scope["deal_id"] == world["deal_id"]
        assert scope["current_principal"] == f"app_user:{world['owner_user_id']}"

        body = {
            "version": 1,
            "request_key": str(uuid4()),
            "organization_id": scope["organization_id"],
            "installation_revision": scope["installation_revision"],
            "expected_principal": scope["current_principal"],
            "title": "Позвонить клиенту и подтвердить срок",
            "kind": "call",
            "assignee_id": world["owner_id"],
            "due_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
        }

        created = await api.post(path, json=body, headers=headers)
        assert created.status_code == 201, created.text
        original = created.json()
        task = original["created_task"]
        assert original["result_kind"] == "created" and original["replayed"] is False
        assert task["title"] == body["title"]
        assert task["assignee_id"] == world["owner_id"]
        assert task["crm_links"] == [{
            "ordinal": 0, "raw_binding": None, "entity_type": None,
            "source_id": None, "deal_id": world["deal_id"],
        }]
        expected_counts = {"tasks": 1, "links": 1, "receipts": 1, "events": 1}
        assert await ordinary_task_counts(session, world["deal_id"], body["request_key"]) == expected_counts

        replay = await api.post(path, json=body, headers=headers)
        assert replay.status_code == 201, replay.text
        replayed = replay.json()
        assert replayed["result_kind"] == "historical" and replayed["replayed"] is True
        assert replayed["created_task"] == task
        assert replayed["link_id"] == original["link_id"]
        assert replayed["event_id"] == original["event_id"]
        assert await ordinary_task_counts(session, world["deal_id"], body["request_key"]) == expected_counts

        changed = {**body, "title": "Другая задача с тем же ключом"}
        conflict = await api.post(path, json=changed, headers=headers)
        assert conflict.status_code == 409, conflict.text
        assert await ordinary_task_counts(session, world["deal_id"], body["request_key"]) == expected_counts

        receipt = await api.get(f"{path}/{body['request_key']}", params={
            "organization_id": scope["organization_id"],
            "installation_revision": scope["installation_revision"],
        }, headers=headers)
        assert receipt.status_code == 200, receipt.text
        reconciled = receipt.json()
        assert reconciled["state"] == "committed"
        assert reconciled["result"]["created_task"] == task
        assert reconciled["result"]["current_task"] == task
        assert await ordinary_task_counts(session, world["deal_id"], body["request_key"]) == expected_counts


@pytest.mark.asyncio
async def test_pg_seller_meeting_transition_binds_existing_task_after_refresh(issuance_pg):
    api, factory = issuance_pg
    async with factory() as session:
        world = await _make_next_step_world(session, api)

    deal_id = world["deal_id"]
    path = f"/sales/deals/{deal_id}"
    headers = {"X-User": world["owner_username"], "X-User-Roles": "sales"}
    snapshot_fields = ("funnel", "stage", "next_step", "next_step_at")
    initial = await api.get(path, headers=headers)
    assert initial.status_code == 200, initial.text
    initial_deal = initial.json()
    command = {"stage": "meeting", "expected_transition": {
        "version": 1, **{key: initial_deal[key] for key in snapshot_fields},
    }}
    missing = await api.patch(path, headers=headers, json=command)
    assert missing.status_code == 422, missing.text
    assert missing.json()["detail"] == {"code": "crm_stage_fields_required", "missing": ["meeting_task"]}

    now = datetime.now(timezone.utc).replace(microsecond=0)
    scheduled = now + timedelta(days=2)
    meeting = await api.post(f"{path}/tasks", headers=headers, json={
        "title": "Встреча с покупателем", "kind": "meeting", "due_at": scheduled.isoformat(),
    })
    assert meeting.status_code == 201, meeting.text
    task_id = meeting.json()["id"]
    async with factory() as session:
        before_counts = await counts(session, deal_id)
        assert before_counts["tasks"] == 1

    edited = await api.patch(path, headers=headers, json={
        "next_step": "Уточнить состав заказа", "next_step_at": (now - timedelta(days=1)).isoformat(),
    })
    assert edited.status_code == 200, edited.text
    conflict = await api.patch(path, headers=headers, json=command)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"] == "Deal transition changed; refresh before saving"

    cleared = await api.patch(path, headers=headers, json={"next_step": None, "next_step_at": None})
    assert cleared.status_code == 200, cleared.text
    current = (await api.get(path, headers=headers)).json()
    fresh_command = {"stage": "meeting", "expected_transition": {
        "version": 1, **{key: current[key] for key in snapshot_fields},
    }}
    moved = await api.patch(path, headers=headers, json=fresh_command)
    assert moved.status_code == 200, moved.text
    updated = moved.json()
    assert updated["stage"] == "meeting" and updated["meeting_step_task_id"] == task_id
    assert updated["next_step"] == "Встреча с покупателем"
    assert datetime.fromisoformat(updated["next_step_at"]) == scheduled.replace(tzinfo=None)
    replay = await api.patch(path, headers=headers, json=fresh_command)
    assert replay.status_code == 409, replay.text
    async with factory() as session:
        binding = await session.get(DealMeetingStep, deal_id)
        assert binding.task_id == task_id
        assert await counts(session, deal_id) == before_counts


def _install_win_command_identity(api, monkeypatch):
    def identity(request: Request) -> CurrentUser:
        roles = request.headers.get("X-User-Roles", "")
        return CurrentUser(
            request.headers.get("X-User", "anonymous"),
            [role.strip() for role in roles.split(",") if role.strip()],
            request.headers.get("X-Synthetic-Subject"),
        )

    monkeypatch.setitem(api._transport.app.dependency_overrides, get_current_user, identity)


def _set_win_command_actor(api, username, subject, *, role="director", expected_principal=None):
    api.headers.update({"X-User": username, "X-User-Roles": role})
    if subject is None:
        api.headers.pop("X-Synthetic-Subject", None)
    else:
        api.headers["X-Synthetic-Subject"] = subject
    expected = expected_principal if expected_principal is not None else subject
    if expected is None:
        api.headers.pop("X-Expected-Principal", None)
    else:
        api.headers["X-Expected-Principal"] = expected


def _win_command(world, *, key=None):
    return {
        "version": 1,
        "request_key": str(key or uuid4()),
        "expected_funnel": world["funnel"],
        "expected_stage": world["stage"],
    }


async def _win_command_counts(session, deal_id):
    stage_events = await session.scalar(
        select(func.count()).select_from(DealStageEvent).where(DealStageEvent.deal_id == deal_id)
    )
    receipts = await session.scalar(
        select(func.count()).select_from(DealWinReceipt).where(DealWinReceipt.deal_id == deal_id)
    )
    won_events = await session.scalar(
        select(func.count()).select_from(OutboxEvent).where(
            OutboxEvent.event_type == "sales.deal.won",
            OutboxEvent.payload["deal_id"].as_integer() == deal_id,
        )
    )
    return stage_events, receipts, won_events


async def _set_win_command_subject(session, actor_id, subject):
    actor = await session.get(User, actor_id)
    actor.keycloak_user_id = subject
    await session.commit()
    return actor.username


@pytest.mark.asyncio
async def test_pg_win_command_replay_and_competing_close_keep_one_receipt(issuance_pg, monkeypatch):
    api, factory = issuance_pg
    _install_win_command_identity(api, monkeypatch)
    subject = f"synthetic-win-{uuid4().hex[:16]}"
    async with factory() as session:
        world = await _make_next_step_world(session, api)
        username = await _set_win_command_subject(session, world["actor_id"], subject)
    _set_win_command_actor(api, username, subject)

    path = f"/sales/deals/{world['deal_id']}/win-commands"
    body = _win_command(world)
    first = await api.post(path, json=body)
    assert first.status_code == 200, first.text
    original = first.json()
    assert original["state"] == "committed" and original["replayed"] is False
    assert (original["from_funnel"], original["from_stage"], original["to_stage"]) == (
        world["funnel"], world["stage"], "won",
    )
    assert original["stage_event_id"] > 0 and original["command_hash"]
    async with factory() as session:
        assert await _win_command_counts(session, world["deal_id"]) == (1, 1, 1)

    recovery = await api.get(f"{path}/{body['request_key']}")
    assert recovery.status_code == 200, recovery.text
    assert recovery.json()["state"] == "committed"
    assert recovery.json()["receipt"]["stage_event_id"] == original["stage_event_id"]
    replay = await api.post(path, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json() == {**original, "replayed": True}

    changed = await api.post(path, json={**body, "expected_stage": "qual"})
    assert changed.status_code == 409, changed.text
    competing = _win_command(world)
    rejected = await api.post(path, json=competing)
    assert rejected.status_code == 409, rejected.text
    not_observed = await api.get(f"{path}/{competing['request_key']}")
    assert not_observed.status_code == 200 and not_observed.json()["state"] == "not_observed"
    async with factory() as session:
        other_deal = Deal(
            number=f"WIN-CMD-OTHER-{uuid4().hex[:8]}",
            title="Synthetic other win command",
            counterparty="Synthetic other buyer",
            stage=world["stage"],
            funnel=world["funnel"],
        )
        session.add(other_deal)
        await session.flush()
        other_deal_id = other_deal.id
        session.add(DealOwnership(
            deal_id=other_deal_id,
            organization_id=world["organization_id"],
            snapshot={},
            evidence="synthetic cross-deal win command binding",
            actor=f"app_user:{world['actor_id']}",
        ))
        await session.commit()
    cross_deal = await api.post(
        f"/sales/deals/{other_deal_id}/win-commands",
        json=body,
    )
    assert cross_deal.status_code == 409, cross_deal.text
    async with factory() as session:
        assert await _win_command_counts(session, other_deal_id) == (0, 0, 0)

    moved = await api.patch(f"/sales/deals/{world['deal_id']}", json={"stage": "qual"})
    assert moved.status_code == 200, moved.text
    async with factory() as session:
        actor = await session.get(User, world["actor_id"])
        renamed = f"{actor.username}-renamed"
        actor.username = renamed
        await session.commit()
    _set_win_command_actor(api, renamed, subject)

    historical = await api.post(path, json=body)
    assert historical.status_code == 200 and historical.json() == {**original, "replayed": True}
    current = await api.get(f"/sales/deals/{world['deal_id']}")
    assert current.status_code == 200 and current.json()["stage"] == "qual"
    async with factory() as session:
        assert await _win_command_counts(session, world["deal_id"]) == (2, 1, 1)


@pytest.mark.asyncio
async def test_pg_win_command_does_not_attribute_another_principals_receipt(issuance_pg, monkeypatch):
    api, factory = issuance_pg
    _install_win_command_identity(api, monkeypatch)
    first_subject = f"synthetic-win-{uuid4().hex[:16]}"
    second_subject = f"synthetic-win-{uuid4().hex[:16]}"
    async with factory() as session:
        world = await _make_next_step_world(session, api)
        first_username = await _set_win_command_subject(session, world["actor_id"], first_subject)
        second = User(
            username=f"win-competitor-{uuid4().hex[:10]}",
            full_name="Synthetic competing director",
            role="director",
            status="active",
            deal_visibility="all",
            keycloak_user_id=second_subject,
        )
        session.add(second)
        await session.commit()
        second_username = second.username

    path = f"/sales/deals/{world['deal_id']}/win-commands"
    first_command = _win_command(world)
    second_command = _win_command(world)
    _set_win_command_actor(api, second_username, second_subject)
    winner = await api.post(path, json=second_command)
    assert winner.status_code == 200, winner.text
    _set_win_command_actor(api, first_username, first_subject)

    own_missing = await api.get(f"{path}/{first_command['request_key']}")
    assert own_missing.status_code == 200 and own_missing.json()["state"] == "not_observed"
    competing = await api.post(path, json=first_command)
    assert competing.status_code == 409, competing.text
    foreign_receipt = await api.get(f"{path}/{second_command['request_key']}")
    assert foreign_receipt.status_code == 409, foreign_receipt.text
    foreign_replay = await api.post(path, json=second_command)
    assert foreign_replay.status_code == 409, foreign_replay.text

    _set_win_command_actor(api, first_username, first_subject, expected_principal=second_subject)
    wrong_principal = await api.get(f"{path}/{first_command['request_key']}")
    assert wrong_principal.status_code == 409, wrong_principal.text
    _set_win_command_actor(api, first_username, None, expected_principal=first_subject)
    missing_subject = await api.post(path, json=first_command)
    assert missing_subject.status_code == 403, missing_subject.text
    async with factory() as session:
        assert await _win_command_counts(session, world["deal_id"]) == (1, 1, 1)


@pytest.mark.asyncio
async def test_pg_win_command_rechecks_own_scope_after_owner_revocation(issuance_pg, monkeypatch):
    api, factory = issuance_pg
    _install_win_command_identity(api, monkeypatch)
    subject = f"synthetic-win-{uuid4().hex[:16]}"
    async with factory() as session:
        own = await _make_next_step_world(session, api)
        own_user = await session.get(User, own["owner_user_id"])
        own_user.keycloak_user_id = subject
        foreign_employee = Employee(
            full_name=f"Foreign win owner {uuid4().hex[:10]}",
            department="Продажи",
            status="active",
        )
        session.add(foreign_employee)
        await session.flush()
        foreign_deal = Deal(
            number=f"NS-FOREIGN-{uuid4().hex[:10]}",
            title="Foreign owned win command",
            counterparty="Synthetic next-step buyer",
            owner=foreign_employee.full_name,
            owner_id=foreign_employee.id,
            stage=own["stage"],
            funnel=own["funnel"],
        )
        session.add(foreign_deal)
        await session.flush()
        foreign = {
            "deal_id": foreign_deal.id,
            "funnel": foreign_deal.funnel,
            "stage": foreign_deal.stage,
        }
        director = await session.get(User, own["actor_id"])
        session.add(DealOwnership(
            deal_id=foreign_deal.id,
            organization_id=own["organization_id"],
            snapshot={},
            evidence="synthetic own-scope win visibility",
            actor=f"app_user:{director.id}",
        ))
        await session.commit()
        username = own_user.username
    _set_win_command_actor(api, username, subject, role="sales")

    own_path = f"/sales/deals/{own['deal_id']}/win-commands"
    foreign_path = f"/sales/deals/{foreign['deal_id']}/win-commands"
    own_command = _win_command(own)
    hidden_post = await api.post(foreign_path, json=_win_command(foreign))
    assert hidden_post.status_code == 404, hidden_post.text
    hidden_read = await api.get(f"{foreign_path}/{uuid4()}")
    assert hidden_read.status_code == 404, hidden_read.text

    won = await api.post(own_path, json=own_command)
    assert won.status_code == 200, won.text
    own_receipt = won.json()
    assert own_receipt["state"] == "committed"
    async with factory() as session:
        assert await _win_command_counts(session, own["deal_id"]) == (1, 1, 1)
        own_user = await session.get(User, own["owner_user_id"])
        own_user.status = "inactive"
        await session.commit()

    revoked_read = await api.get(f"{own_path}/{own_command['request_key']}")
    assert revoked_read.status_code == 403, revoked_read.text
    revoked_replay = await api.post(own_path, json=own_command)
    assert revoked_replay.status_code == 403, revoked_replay.text
    async with factory() as session:
        assert await _win_command_counts(session, own["deal_id"]) == (1, 1, 1)
        assert await _win_command_counts(session, foreign["deal_id"]) == (0, 0, 0)


@pytest.mark.asyncio
async def test_pg_win_command_receipt_failure_rolls_back_stage_and_outbox(issuance_pg, monkeypatch):
    api, factory = issuance_pg
    _install_win_command_identity(api, monkeypatch)
    subject = f"synthetic-win-{uuid4().hex[:16]}"
    async with factory() as session:
        world = await _make_next_step_world(session, api)
        username = await _set_win_command_subject(session, world["actor_id"], subject)
    _set_win_command_actor(api, username, subject)

    path = f"/sales/deals/{world['deal_id']}/win-commands"
    body = _win_command(world)

    def fail_receipt_insert(*_):
        raise RuntimeError("synthetic win receipt insert failure")

    event.listen(DealWinReceipt, "before_insert", fail_receipt_insert)
    try:
        with pytest.raises(RuntimeError, match="synthetic win receipt insert failure"):
            await api.post(path, json=body)
    finally:
        event.remove(DealWinReceipt, "before_insert", fail_receipt_insert)

    async with factory() as session:
        assert await _win_command_counts(session, world["deal_id"]) == (0, 0, 0)
        deal = await session.get(Deal, world["deal_id"])
        assert deal.stage == world["stage"] and deal.closed_date is None
        not_observed = await api.get(f"{path}/{body['request_key']}")
        assert not_observed.status_code == 200 and not_observed.json()["state"] == "not_observed"

    retry = await api.post(path, json=body)
    assert retry.status_code == 200 and retry.json()["replayed"] is False, retry.text
    recovered = await api.get(f"{path}/{body['request_key']}")
    assert recovered.status_code == 200 and recovered.json()["state"] == "committed"
    async with factory() as session:
        assert await _win_command_counts(session, world["deal_id"]) == (1, 1, 1)
