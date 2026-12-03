from datetime import datetime

from core.domain.models import User
from modules.leads.models import Lead
from modules.sales.models import DealTask, DealTaskCrmLink
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401


async def _check_lead_task_read_access(api, session):
    salesperson = User(username="lead-task-owner", full_name="Synthetic owner", role="sales",
                       employee_id=601, status="active", deal_visibility="own")
    own = Lead(name="Own synthetic lead", owner_id=601)
    foreign = Lead(name="Other synthetic lead", owner_id=602)
    empty = Lead(name="Lead without tasks", owner_id=601)
    overdue = DealTask(title="Call the customer", kind="call", due_at=datetime(2000, 1, 1),
                       status="in_progress", description="Private description")
    undated = DealTask(title="Prepare documents", status="open")
    completed = DealTask(title="Already done", due_at=datetime(1999, 1, 1), status="done")
    hidden = DealTask(title="Other lead's task", assignee_id=601)
    unresolved = DealTask(title="Source binding only")
    session.add_all((salesperson, own, foreign, empty, overdue, undated, completed, hidden, unresolved))
    await session.flush()
    session.add_all([
        DealTaskCrmLink(task_id=overdue.id, ordinal=0, entity_type="L", lead_id=own.id),
        DealTaskCrmLink(task_id=overdue.id, ordinal=1, entity_type="L", lead_id=foreign.id,
                        raw_binding="PRIVATE_FOREIGN_REFERENCE"),
        DealTaskCrmLink(task_id=overdue.id, ordinal=2, entity_type="L", lead_id=own.id),
        DealTaskCrmLink(task_id=undated.id, ordinal=0, entity_type="L", lead_id=own.id),
        DealTaskCrmLink(task_id=completed.id, ordinal=0, entity_type="L", lead_id=own.id),
        DealTaskCrmLink(task_id=hidden.id, ordinal=0, entity_type="L", lead_id=foreign.id),
        DealTaskCrmLink(task_id=unresolved.id, ordinal=0, entity_type="L", raw_binding=f"L_{own.id}"),
    ])
    await session.commit()

    salesperson_headers = {"X-User": salesperson.username, "X-User-Roles": "sales"}
    path = f"/sales/leads/{own.id}/tasks"
    response = await api.get(path, headers=salesperson_headers)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    rows = response.json()
    assert [row["id"] for row in rows] == [overdue.id, undated.id, completed.id]
    assert rows[0] == {"id": overdue.id, "title": "Call the customer", "kind": "call",
                       "status": "in_progress", "due_at": "2000-01-01T00:00:00", "overdue": True}
    assert [row["overdue"] for row in rows] == [True, False, False]
    assert "PRIVATE_FOREIGN_REFERENCE" not in response.text

    foreign_path = f"/sales/leads/{foreign.id}/tasks"
    assert (await api.get(foreign_path, headers=salesperson_headers)).status_code == 404
    assert (await api.get("/sales/leads/99999/tasks", headers=salesperson_headers)).status_code == 404
    assert (await api.get(path, headers={"X-User": "warehouse", "X-User-Roles": "warehouse"})).status_code == 403
    empty_response = await api.get(f"/sales/leads/{empty.id}/tasks", headers=salesperson_headers)
    assert empty_response.status_code == 200 and empty_response.json() == []
    director_response = await api.get(foreign_path)
    assert director_response.status_code == 200
    assert {row["id"] for row in director_response.json()} == {overdue.id, hidden.id}


async def test_lead_task_list_uses_native_links_and_lead_visibility(api, session):
    await _check_lead_task_read_access(api, session)


async def test_lead_task_list_uses_native_links_and_lead_visibility_on_postgres(issuance_pg):  # noqa: F811
    api, factory = issuance_pg
    async with factory() as session:
        await _check_lead_task_read_access(api, session)
