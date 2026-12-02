import pytest

from scripts.bitrix_open_cutover import prepare_bitrix_open_cutover, prepare_bitrix_open_tasks
from tests.accounting.test_postgres import pg_factory as pg_factory


@pytest.fixture
def capture():
    at = "2026-11-30T12:00:00+00:00"
    lead = {
        "id": 8,
        "stageSemanticId": "P",
        "stageId": "NEW",
        "assignedById": 22,
        "opened": "N",
        "companyId": 0,
        "contactIds": [],
    }
    deal = {
        **lead,
        "opened": "Y",
        "categoryId": 21,
        "stageId": "C21:NEW",
        "companyId": 12,
        "contactIds": [14, 15],
    }
    lead_key = {"entityType": 1, "cardId": 8}
    deal_key = {"entityType": 2, "cardId": 8}
    flags = {
        "sourceOwnerId": 22,
        "accessPolicyVerified": False,
        "erpUserId": None,
    }
    return {
        "cards": {
            "summary": {"observedUTC": at, "sourceLeadCount": 1, "sourceDealCount": 1},
            "leads": [lead],
            "deals": [deal],
            "leadsLegacy": [],
            "owners": [],
        },
        "stages": {
            "summary": {"sourceScopeUTC": at},
            "leadStageCounts": [{"sourceStage": "NEW", "cardCount": 1}],
            "dealStageCounts": [{"categoryId": 21, "sourceStage": "C21:NEW", "cardCount": 1}],
        },
        "directory": {
            "summary": {"sourceCardsUTC": at},
            "companies": [{"ID": "12"}],
            "contacts": [{"ID": "14", "COMPANY_ID": "31"}],
            "requisites": [],
            "missingCompanies": {},
            "missingContacts": {"15": {}},
            "companyLinks": [{**deal_key, "companyId": 12, "sourceAvailable": True}],
            "contactLinks": [
                {
                    **deal_key,
                    "contactId": 15,
                    "position": 2,
                    "primary": False,
                    "sourceAvailable": False,
                },
                {
                    **deal_key,
                    "contactId": 14,
                    "position": 1,
                    "primary": True,
                    "sourceAvailable": True,
                },
            ],
        },
        "crm_activities": {
            "summary": {"sourceObservedUTC": at},
            "activities": [
                {
                    "ID": "90",
                    "COMPLETED": "N",
                    "PROVIDER_ID": "CRM_TASKS_TASK",
                    "ASSOCIATED_ENTITY_ID": "70",
                    "DEADLINE": at,
                },
                {
                    "ID": "91",
                    "COMPLETED": "N",
                    "PROVIDER_ID": "CRM_TODO",
                    "DEADLINE": "2026-11-30T14:30:00+03:00",
                },
            ],
            "sourceBindings": [
                {**lead_key, "activityId": 90, "primary": False},
                {**deal_key, "activityId": 90, "primary": True},
                {**deal_key, "activityId": 91, "primary": True},
            ],
            "nextDraftByCard": [
                {**lead_key, "datedNextActivityId": 90, "state": "due"},
                {**deal_key, "datedNextActivityId": 91, "state": "pastDue"},
            ],
        },
        "tasks": {
            "summary": {"fullTaskApiVerified": False},
            "taskReferences": [{"taskId": 70, "crmActivityIds": [90]}],
            "associatedCardLinks": [{**lead_key, "taskId": 70}, {**deal_key, "taskId": 70}],
            "taskCommentActivityAssociations": [],
        },
        "readiness": {
            "sourceCardsCapturedUTC": at,
            "sourcePackSha256": {},
            "cards": [
                {
                    **lead_key,
                    **flags,
                    "sourceCategory": None,
                    "sourceStage": "NEW",
                    "sourceOpened": "N",
                    "taskReferenceIds": [70],
                },
                {
                    **deal_key,
                    **flags,
                    "sourceCategory": 21,
                    "sourceStage": "C21:NEW",
                    "sourceOpened": "Y",
                    "taskReferenceIds": [70],
                },
            ],
        },
    }


def test_preserves_typed_cards_multiple_contacts_and_shared_task(capture):
    batch = prepare_bitrix_open_cutover(**capture)
    assert batch == prepare_bitrix_open_cutover(**capture)
    lead, deal = batch["cards"]
    assert [(card["entityType"], card["source"]["id"]) for card in batch["cards"]] == [
        (1, 8),
        (2, 8),
    ]
    assert [row["contactId"] for row in deal["contacts"]] == [14, 15]
    assert deal["company"]["companyId"] == 12
    assert batch["contacts"][0]["COMPANY_ID"] == "31"
    assert deal["contacts"][1]["sourceAvailable"] is False
    assert lead["taskIds"] == deal["taskIds"] == [70]
    assert len(batch["taskReferences"]) == 1
    assert deal["nextActivity"]["datedNextActivityId"] == 91
    assert lead["readiness"]["sourceOpened"] == "N"
    assert deal["readiness"]["accessPolicyVerified"] is False
    assert batch["taskDetailsVerified"] is False


@pytest.mark.parametrize(
    ("owner_rows", "lead_assignment", "expected"),
    [
        ([{"ID": "22"}], 22, {
            "missingAssignedOwnerIds": [],
            "activeCardsWithMissingAssignedOwner": 0,
            "activeCardsWithoutAssignment": 0,
            "activeCardsWithInvalidAssignmentId": 0,
            "activeCardsWithoutErpOwnerMapping": 2,
        }),
        ([], 22, {
            "missingAssignedOwnerIds": [22],
            "activeCardsWithMissingAssignedOwner": 2,
            "activeCardsWithoutAssignment": 0,
            "activeCardsWithInvalidAssignmentId": 0,
            "activeCardsWithoutErpOwnerMapping": 2,
        }),
        ([], None, {
            "missingAssignedOwnerIds": [22],
            "activeCardsWithMissingAssignedOwner": 1,
            "activeCardsWithoutAssignment": 1,
            "activeCardsWithInvalidAssignmentId": 0,
            "activeCardsWithoutErpOwnerMapping": 2,
        }),
        ([{"ID": "22"}, {"ID": 22}, {"NAME": "Owner row without ID"}], 22, {
            "missingAssignedOwnerIds": [],
            "activeCardsWithMissingAssignedOwner": 0,
            "activeCardsWithoutAssignment": 0,
            "activeCardsWithInvalidAssignmentId": 0,
            "activeCardsWithoutErpOwnerMapping": 2,
        }),
    ],
)
def test_reports_owner_directory_coverage_without_blocking_rehearsal(
    capture, owner_rows, lead_assignment, expected,
):
    capture["cards"]["owners"] = owner_rows
    capture["cards"]["leads"][0]["assignedById"] = lead_assignment
    capture["readiness"]["cards"][0]["sourceOwnerId"] = lead_assignment

    batch = prepare_bitrix_open_cutover(**capture)

    assert batch["ownerDiagnostics"] == expected
    assert batch["sourceOwners"] == owner_rows
    assert [(card["entityType"], card["source"]["id"]) for card in batch["cards"]] == [(1, 8), (2, 8)]
    assert batch["cards"][0]["source"]["assignedById"] == lead_assignment


@pytest.mark.parametrize(
    ("source", "field", "mutation", "error"),
    [
        ("directory", "contactLinks", lambda rows: rows + rows[:1], "Duplicate card-contact link"),
        ("tasks", "associatedCardLinks", lambda rows: rows[:1], "Task associations differ"),
        (
            "crm_activities",
            "nextDraftByCard",
            lambda rows: [rows[0], {**rows[1], "datedNextActivityId": 90}],
            "Next activity differs",
        ),
        (
            "readiness",
            "cards",
            lambda rows: [{**rows[0], "sourceOpened": "Y"}, rows[1]],
            "Readiness evidence differs",
        ),
    ],
)
def test_rejects_mixed_or_duplicate_source_evidence(capture, source, field, mutation, error):
    capture[source][field] = mutation(capture[source][field])
    with pytest.raises(ValueError, match=error):
        prepare_bitrix_open_cutover(**capture)


def test_open_task_keeps_bindings_to_each_explicitly_admitted_funnel(capture):
    task = {
        "id": "42",
        "title": "Сверить отгрузку",
        "status": "2",
        "deadline": "2026-11-30T16:30:00+03:00",
        "responsibleId": "27",
        "ufCrmTask": ["D_8", "L_8", "D_9"],
    }
    deal = capture["cards"]["deals"][0]
    source_deals = [deal, {**deal, "id": 9, "categoryId": 3, "stageId": "C3:NEW"}]
    prepared = prepare_bitrix_open_tasks(
        [task],
        source_deals,
        admitted_deal_numbers={"8": "BX-8", "9": "BX-9"},
    )
    (saved,) = prepared["tasks"]
    assert saved["source_ref"] == "bitrix:task:42"
    assert saved["deal_number"] is None
    assert saved["source_responsible_id"] == "27"
    assert [(link["raw_binding"], link["deal_number"]) for link in saved["links"]] == [
        ("D_8", "BX-8"),
        ("L_8", None),
        ("D_9", "BX-9"),
    ]

    with pytest.raises(ValueError, match="BITRIX_TASK_INVALID"):
        prepare_bitrix_open_tasks([task], source_deals, admitted_deal_numbers={"8": "BX-8"})
    with pytest.raises(ValueError, match="BITRIX_TASK_INVALID"):
        prepare_bitrix_open_tasks(
            [task],
            source_deals,
            admitted_deal_numbers={"8": "BX-9", "9": "BX-9"},
        )


async def test_open_task_replay_validates_nullable_crm_links_on_postgres(pg_factory, capture):
    from modules.sales.models import Deal
    from scripts.import_month import _import_bitrix_tasks, _validate_existing_bitrix_tasks

    prepared = prepare_bitrix_open_tasks(
        [{"id": "42", "title": "Сверить отгрузку", "status": "2", "ufCrmTask": ["D_8", "L_8"]}],
        capture["cards"]["deals"],
        admitted_deal_numbers={"8": "BX-8"},
    )
    async with pg_factory() as session:
        deal = Deal(number="BX-8", title="Тестовая сделка", counterparty="Тестовый клиент")
        session.add(deal)
        await session.flush()
        stats = {"task": 0, "task_existing": 0, "task_link": 0}
        await _import_bitrix_tasks(session, prepared, {deal.number: deal}, stats)
        await session.flush()
        assert stats == {"task": 1, "task_existing": 0, "task_link": 2}
        await _validate_existing_bitrix_tasks(session, prepared)
        await _import_bitrix_tasks(session, prepared, {deal.number: deal}, stats)
        assert stats == {"task": 1, "task_existing": 1, "task_link": 2}
