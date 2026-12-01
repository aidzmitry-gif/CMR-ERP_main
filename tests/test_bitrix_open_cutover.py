import pytest

from scripts.bitrix_open_cutover import prepare_bitrix_open_cutover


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
