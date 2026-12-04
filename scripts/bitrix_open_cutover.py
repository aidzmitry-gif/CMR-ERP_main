"""Prepare a private migration batch from captured Bitrix24 CRM evidence."""

from collections import Counter, defaultdict
from datetime import datetime
from typing import Any


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _index(rows, key, label: str) -> dict:
    indexed = {}
    for row in rows:
        identity = key(row)
        _require(identity not in indexed, f"Duplicate {label}")
        indexed[identity] = row
    return indexed


def _card_key(row: dict) -> tuple[int, int]:
    return row["entityType"], row["cardId"]


def _positive_source_id(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


def _activity_deadline(activity: dict) -> datetime | None:
    value = activity["DEADLINE"]
    if not value or value.startswith("9999-"):
        return None
    deadline = datetime.fromisoformat(value)
    _require(deadline.utcoffset() is not None, "Activity deadline has no timezone")
    return deadline


def reviewed_card_contact_links(card: dict) -> list[dict] | None:
    """Return the ordered links declared for this card, including an explicit empty list."""
    source = card["source"]
    if "contacts" not in card or "contactIds" not in source:
        return None
    links, contact_ids = card["contacts"], source["contactIds"]
    error = "Card contacts differ from captured links"
    card_id = _positive_source_id(source["id"])
    _require(isinstance(links, list) and isinstance(contact_ids, list), error)
    _require(all(type(contact_id) is int and 0 < contact_id < 10**20 for contact_id in contact_ids), error)
    _require(all(
        isinstance(link, dict)
        and type(link.get("entityType")) is int and link["entityType"] == card["entityType"]
        and type(link.get("cardId")) is int and link["cardId"] == card_id
        and type(link.get("contactId")) is int
        and type(link.get("position")) is int and 0 <= link["position"] <= 2_147_483_647
        and type(link.get("primary")) is bool and type(link.get("sourceAvailable")) is bool
        for link in links
    ), error)
    ordered_links = sorted(links, key=lambda link: link["position"])
    _require(
        contact_ids == [link["contactId"] for link in ordered_links]
        and len(set(contact_ids)) == len(links) == len({link["position"] for link in links})
        and sum(link["primary"] for link in links) == bool(links),
        error,
    )
    return ordered_links


def prepare_bitrix_open_tasks(
    task_rows: list[dict],
    source_deals: list[dict],
    *,
    admitted_deal_numbers: dict[str, str],
) -> dict[str, object]:
    """Prepare confirmed source tasks against the cutover's admitted deals.

    The caller provides the explicit deal bindings established by the cutover.
    No task can introduce an additional deal or change ownership on its own.
    """
    from scripts.import_month import _prepare_bitrix_tasks

    _require(
        all(deal["stageSemanticId"] == "P" for deal in source_deals),
        "Task import contains an inactive source deal",
    )
    deal_rows = [
        {"ID": str(deal["id"]), "CATEGORY_ID": str(deal["categoryId"])} for deal in source_deals
    ]
    return _prepare_bitrix_tasks(task_rows, deal_rows, admitted_deal_numbers=admitted_deal_numbers)


def bitrix_open_cutover_blockers(capture: dict) -> list[dict[str, str | int]]:
    """Report missing source evidence for the reviewed scope."""
    unverified_access = 0
    companies_unavailable = set()
    contacts_unavailable = set()
    cards_missing_companies = 0
    cards_missing_contacts = 0
    unverified_contacts = 0
    for card in capture["cards"]:
        readiness = card.get("readiness")
        if not isinstance(readiness, dict) or readiness.get("accessPolicyVerified") is not True:
            unverified_access += 1
        company = card.get("company")
        if company is not None and company.get("sourceAvailable") is not True:
            companies_unavailable.add(company["companyId"])
            cards_missing_companies += 1
        contacts = reviewed_card_contact_links(card)
        if contacts is None:
            unverified_contacts += 1
            continue
        missing_contacts = {
            contact["contactId"] for contact in contacts if not contact["sourceAvailable"]
        }
        if missing_contacts:
            contacts_unavailable.update(missing_contacts)
            cards_missing_contacts += 1
    blockers: list[dict[str, str | int]] = []
    if unverified_access:
        blockers.append({"reason": "crm_access_policy_unverified", "cardCount": unverified_access})
    references = capture.get("taskReferences")
    if capture.get("taskDetailsVerified") is not True or not isinstance(references, list):
        task_blocker: dict[str, str | int] = {"reason": "task_details_unverified"}
        if isinstance(references, list):
            task_blocker["taskReferenceCount"] = len(references)
        blockers.append(task_blocker)
    if companies_unavailable:
        blockers.append({
            "reason": "crm_linked_companies_unavailable", "cardCount": cards_missing_companies,
            "companyCount": len(companies_unavailable),
        })
    if contacts_unavailable:
        blockers.append({
            "reason": "crm_linked_contacts_unavailable", "cardCount": cards_missing_contacts,
            "contactCount": len(contacts_unavailable),
        })
    if unverified_contacts:
        blockers.append({"reason": "crm_card_contacts_unverified", "cardCount": unverified_contacts})
    return blockers


def prepare_bitrix_open_cutover(
    *,
    cards: dict,
    stages: dict,
    directory: dict,
    crm_activities: dict,
    tasks: dict,
    readiness: dict,
) -> dict[str, Any]:
    """Cross-check a captured scope and preserve typed links for a rehearsal.

    Cutover blockers report gaps in the captured access and task evidence.
    Live routing and task import require their own verified source inputs.
    """
    captured_at = cards["summary"]["observedUTC"]
    _require(
        bool(captured_at)
        and captured_at
        == stages["summary"]["sourceScopeUTC"]
        == directory["summary"]["sourceCardsUTC"]
        == crm_activities["summary"]["sourceObservedUTC"]
        == readiness["sourceCardsCapturedUTC"],
        "Card capture timestamps differ",
    )
    card_rows = {}
    for kind, plural in ((1, "leads"), (2, "deals")):
        indexed = _index(cards[plural], lambda row: row["id"], plural)
        _require(
            all(card_id > 0 and row["stageSemanticId"] == "P" for card_id, row in indexed.items()),
            "Capture contains an invalid or closed card",
        )
        card_rows.update(((kind, card_id), row) for card_id, row in indexed.items())
    owner_rows = cards["owners"]
    _require(isinstance(owner_rows, list), "Source owner directory is invalid")
    source_owner_ids = {
        owner_id
        for owner in owner_rows
        if isinstance(owner, dict)
        if (owner_id := _positive_source_id(owner.get("ID"))) is not None
    }
    access_rows = _index(readiness["cards"], _card_key, "readiness card")
    next_rows = _index(crm_activities["nextDraftByCard"], _card_key, "next activity card")
    _require(card_rows.keys() == access_rows.keys() == next_rows.keys(), "Card scope differs")
    missing_owner_ids = set()
    cards_missing_source_owner = 0
    cards_without_assignment = 0
    cards_with_invalid_assignment = 0
    cards_without_erp_owner_mapping = 0
    for key, row in card_rows.items():
        raw_assigned_id = row.get("assignedById")
        if raw_assigned_id is None or raw_assigned_id == "" or raw_assigned_id == "0" or (
            type(raw_assigned_id) is int and raw_assigned_id == 0
        ):
            cards_without_assignment += 1
        else:
            assigned_id = _positive_source_id(raw_assigned_id)
            if assigned_id is None:
                cards_with_invalid_assignment += 1
            elif assigned_id not in source_owner_ids:
                missing_owner_ids.add(assigned_id)
                cards_missing_source_owner += 1
        approval = access_rows[key]
        if _positive_source_id(approval.get("erpUserId")) is None:
            cards_without_erp_owner_mapping += 1
    owner_diagnostics = {
        "missingAssignedOwnerIds": sorted(missing_owner_ids),
        "activeCardsWithMissingAssignedOwner": cards_missing_source_owner,
        "activeCardsWithoutAssignment": cards_without_assignment,
        "activeCardsWithInvalidAssignmentId": cards_with_invalid_assignment,
        "activeCardsWithoutErpOwnerMapping": cards_without_erp_owner_mapping,
    }
    _require(
        (len(cards["leads"]), len(cards["deals"]))
        == (cards["summary"]["sourceLeadCount"], cards["summary"]["sourceDealCount"]),
        "Card counts differ from capture summary",
    )

    lead_stages = _index(stages["leadStageCounts"], lambda row: row["sourceStage"], "lead stage")
    deal_stages = _index(
        stages["dealStageCounts"], lambda row: (row["categoryId"], row["sourceStage"]), "deal stage"
    )
    lead_counts = Counter(row["stageId"] for row in cards["leads"])
    deal_counts = Counter((row["categoryId"], row["stageId"]) for row in cards["deals"])
    _require(
        lead_counts == {key: row["cardCount"] for key, row in lead_stages.items()}
        and deal_counts == {key: row["cardCount"] for key, row in deal_stages.items()},
        "Stage counts differ from source dictionary",
    )

    people = _index(directory["contacts"], lambda row: int(row["ID"]), "contact")
    companies = _index(directory["companies"], lambda row: int(row["ID"]), "company")
    company_links = _index(directory["companyLinks"], _card_key, "card-company link")
    contact_links = defaultdict(list)
    for link in _index(
        directory["contactLinks"],
        lambda row: (*_card_key(row), row["contactId"]),
        "card-contact link",
    ).values():
        contact_links[_card_key(link)].append(link)
        contact_id = link["contactId"]
        _require(
            (contact_id in people) == link["sourceAvailable"]
            and ((contact_id in people) != (str(contact_id) in directory["missingContacts"])),
            "Contact availability differs from source directory",
        )
    for link in company_links.values():
        company_id = link["companyId"]
        _require(
            (company_id in companies) == link["sourceAvailable"]
            and ((company_id in companies) != (str(company_id) in directory["missingCompanies"])),
            "Company availability differs from source directory",
        )
    _require(
        company_links.keys() <= card_rows.keys() and contact_links.keys() <= card_rows.keys(),
        "Directory link refers to a card outside the capture",
    )

    activity_rows = _index(crm_activities["activities"], lambda row: int(row["ID"]), "activity")
    activity_links = defaultdict(list)
    activity_cards = defaultdict(set)
    for link in _index(
        crm_activities["sourceBindings"],
        lambda row: (*_card_key(row), row["activityId"]),
        "card-activity link",
    ).values():
        key, activity_id = _card_key(link), link["activityId"]
        _require(
            key in card_rows
            and activity_id in activity_rows
            and activity_rows[activity_id]["COMPLETED"] == "N",
            "Activity link has no open activity or captured card",
        )
        activity_links[key].append(link)
        activity_cards[activity_id].add(key)
    _require(activity_cards.keys() == activity_rows.keys(), "Open activity has no captured card")
    deadlines = {activity_id: _activity_deadline(row) for activity_id, row in activity_rows.items()}
    task_refs = _index(tasks["taskReferences"], lambda row: row["taskId"], "task reference")
    expected_task_cards = set()
    for task_id, reference in task_refs.items():
        activity_ids = reference["crmActivityIds"]
        _require(
            bool(activity_ids) and len(activity_ids) == len(set(activity_ids)),
            "Invalid task activity list",
        )
        for activity_id in activity_ids:
            activity = activity_rows.get(activity_id)
            _require(
                activity is not None
                and activity["PROVIDER_ID"] == "CRM_TASKS_TASK"
                and int(activity["ASSOCIATED_ENTITY_ID"]) == task_id,
                "Task reference differs from CRM activity",
            )
            expected_task_cards.update((task_id, key) for key in activity_cards[activity_id])
    _require(
        {activity_id for row in task_refs.values() for activity_id in row["crmActivityIds"]}
        == {
            activity_id
            for activity_id, row in activity_rows.items()
            if row["PROVIDER_ID"] == "CRM_TASKS_TASK"
        },
        "Task reference capture differs from CRM task activities",
    )
    task_links = _index(
        tasks["associatedCardLinks"], lambda row: (row["taskId"], _card_key(row)), "card-task link"
    )
    _require(
        task_links.keys() == expected_task_cards, "Task associations differ from activity links"
    )
    task_ids_by_card = defaultdict(list)
    for task_id, key in sorted(task_links):
        task_ids_by_card[key].append(task_id)

    planned_cards = []
    for key, row in sorted(card_rows.items()):
        contacts = sorted(contact_links.get(key, ()), key=lambda link: link["position"])
        company = company_links.get(key)
        _require(
            (row["companyId"] or None) == (company and company["companyId"]), "Card company differs"
        )
        _require("contactIds" in row, "Card contacts differ from captured links")
        next_activity = next_rows[key]
        card_activities = sorted(activity_links.get(key, ()), key=lambda link: link["activityId"])
        dated = [
            (deadlines[link["activityId"]], link["activityId"])
            for link in card_activities
            if deadlines[link["activityId"]] is not None
        ]
        next_id = min(dated)[1] if dated else None
        expected_states = (
            {"pastDue", "due"}
            if dated
            else {"undated" if card_activities else "noVisibleOpenActivity"}
        )
        _require(
            next_activity["datedNextActivityId"] == next_id
            and next_activity["state"] in expected_states,
            "Next activity differs from captured deadlines",
        )
        approval = access_rows[key]
        _require(
            approval["sourceOwnerId"] == row["assignedById"]
            and approval["sourceStage"] == row["stageId"]
            and approval["sourceCategory"] == row.get("categoryId")
            and row["opened"] in {"Y", "N"}
            and approval["sourceOpened"] == row["opened"]
            and set(approval["taskReferenceIds"]) == set(task_ids_by_card[key]),
            "Readiness evidence differs from captured card",
        )
        planned_cards.append(
            {
                "entityType": key[0],
                "source": row,
                "company": company,
                "contacts": contacts,
                "activities": card_activities,
                "nextActivity": next_activity,
                "taskIds": task_ids_by_card[key],
                "readiness": approval,
            }
        )

    batch = {
        "format": 1,
        "capturedAt": captured_at,
        "cards": planned_cards,
        "ownerDiagnostics": owner_diagnostics,
        "legacyLeads": cards["leadsLegacy"],
        "sourceOwners": cards["owners"],
        "stages": stages,
        "companies": directory["companies"],
        "contacts": directory["contacts"],
        "requisites": directory["requisites"],
        "unavailableCompanies": directory["missingCompanies"],
        "unavailableContacts": directory["missingContacts"],
        "activities": crm_activities["activities"],
        "taskReferences": tasks["taskReferences"],
        "taskDetailsVerified": tasks["summary"].get("fullTaskApiVerified") is True,
        "taskCommentActivityAssociations": tasks["taskCommentActivityAssociations"],
        "sourcePackSha256": readiness["sourcePackSha256"],
    }
    batch["cutoverBlockers"] = bitrix_open_cutover_blockers(batch)
    return batch
