import hashlib
import json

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
    assert batch["cutoverBlockers"] == [
        {"reason": "crm_access_policy_unverified", "cardCount": 2},
        {"reason": "task_details_unverified", "taskReferenceCount": 1},
        {"reason": "crm_linked_contacts_unavailable", "cardCount": 1, "contactCount": 1},
    ]


def test_cutover_blockers_require_explicit_access_and_task_evidence(capture):
    lead, deal = capture["readiness"]["cards"]
    lead["accessPolicyVerified"] = True
    deal.pop("accessPolicyVerified")
    task_summary = capture["tasks"]["summary"]
    task_summary["fullTaskApiVerified"] = "true"

    batch = prepare_bitrix_open_cutover(**capture)
    assert batch["taskDetailsVerified"] is False
    assert batch["cutoverBlockers"] == [
        {"reason": "crm_access_policy_unverified", "cardCount": 1},
        {"reason": "task_details_unverified", "taskReferenceCount": 1},
        {"reason": "crm_linked_contacts_unavailable", "cardCount": 1, "contactCount": 1},
    ]

    deal["accessPolicyVerified"] = True
    task_summary["fullTaskApiVerified"] = True
    directory = capture["directory"]
    company = directory["companies"].pop()
    company_link, = directory["companyLinks"]
    company_link["sourceAvailable"] = False
    directory["missingCompanies"]["12"] = {}
    assert prepare_bitrix_open_cutover(**capture)["cutoverBlockers"] == [
        {"reason": "crm_linked_companies_unavailable", "cardCount": 1, "companyCount": 1},
        {"reason": "crm_linked_contacts_unavailable", "cardCount": 1, "contactCount": 1},
    ]
    directory["companies"].append(company)
    company_link["sourceAvailable"] = True
    directory["missingCompanies"].clear()
    directory["contacts"].append({"ID": "15"})
    directory["missingContacts"].clear()
    next(link for link in directory["contactLinks"] if link["contactId"] == 15)["sourceAvailable"] = True
    assert prepare_bitrix_open_cutover(**capture)["cutoverBlockers"] == []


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
        ("directory", "contactLinks", lambda rows: [{**rows[0], "entityType": 1}, rows[1]],
         "Card contacts differ from captured links"),
        ("directory", "contactLinks", lambda rows: [{**rows[0], "position": -1}, rows[1]],
         "Card contacts differ from captured links"),
        ("directory", "contactLinks", lambda rows: [{**rows[0], "position": True}, rows[1]],
         "Card contacts differ from captured links"),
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


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (None, None),
        ("stale", "STALE"),
        ("bad-pin", "APPROVAL_INVALID"),
        ("resealed-cache", "CACHE_MISMATCH"),
        ("missing-lead", "CARDS_MISMATCH"),
        ("extra-lead", "CARDS_MISMATCH"),
        ("closed-deal", "CARDS_MISMATCH"),
        ("missing-semantic", "CARDS_MISMATCH"),
        ("stage-drift", "CARDS_MISMATCH"),
        ("owner-drift", "CARDS_MISMATCH"),
        ("foreign-contact-link", "CONTACT_LINKS_MISMATCH"),
        ("duplicate-contact-link", "CONTACT_LINKS_MISMATCH"),
        ("invalid-contact-position", "CONTACT_LINKS_MISMATCH"),
        ("contact-order-drift", "CONTACT_LINKS_MISMATCH"),
        ("duplicate-lead", "CARDS_MISMATCH"),
        ("empty-task-pages", None),
        ("matched-task-pages", None),
        ("raw-primary-contact-drift", "CONTACT_LINKS_MISMATCH"),
        ("compact-contact-scope", None),
        ("compact-contact-list-missing", None),
        ("compact-contact-ids-missing", None),
        ("zero-contact-position", None),
        ("zero-raw-primary-contact", None),
        ("invalid-task-pages", "BITRIX_TASK_PAGINATION_INVALID"),
        ("duplicate-task-pages", "BITRIX_TASK_PAGINATION_INVALID"),
    ],
)
def test_open_scope_cli_matches_pinned_active_cards_without_database(capture, monkeypatch, tmp_path, capsys, change, code):
    import sys

    from scripts import import_month as importer
    from tests.test_import_month import _make_cache, _seal_private_cache_for_test, _write_jsonl

    cache = (tmp_path / "cache").resolve()
    cache.mkdir()
    _make_cache(cache)
    if change == "empty-task-pages":
        capture["tasks"]["summary"]["fullTaskApiVerified"] = True
    source = prepare_bitrix_open_cutover(**capture)
    deal_capture = next(card for card in source["cards"] if card["entityType"] == 2)
    if change == "foreign-contact-link":
        deal_capture["contacts"][0]["cardId"] = 9
    elif change == "duplicate-contact-link":
        deal_capture["contacts"][1]["contactId"] = 14
    elif change == "invalid-contact-position":
        deal_capture["contacts"][0]["position"] = -1
    elif change == "contact-order-drift":
        first, second = deal_capture["contacts"]
        first["position"], second["position"] = second["position"], first["position"]
    elif change is not None and change.startswith("compact-contact"):
        target = deal_capture if change != "compact-contact-scope" else None
        cards = source["cards"] if target is None else [target]
        if change in {"compact-contact-scope", "compact-contact-list-missing"}:
            for card in cards:
                card.pop("contacts")
        if change in {"compact-contact-scope", "compact-contact-ids-missing"}:
            for card in cards:
                card["source"].pop("contactIds")
        source["cutoverBlockers"] = [
            blocker for blocker in source["cutoverBlockers"]
            if blocker["reason"] != "crm_linked_contacts_unavailable"
        ]
    elif change == "zero-contact-position":
        next(contact for contact in deal_capture["contacts"] if contact["primary"])["position"] = 0
    lead = {"ID": "8", "STATUS_ID": "NEW", "STATUS_SEMANTIC_ID": "P", "ASSIGNED_BY_ID": "22",
            "OPENED": "N", "TITLE": "Synthetic private title"}
    deal = {"ID": "8", "STAGE_ID": "C21:NEW", "STAGE_SEMANTIC_ID": "P", "CATEGORY_ID": "21",
            "CONTACT_ID": "15" if change == "raw-primary-contact-drift"
            else "0" if change == "zero-raw-primary-contact" else "14",
            "ASSIGNED_BY_ID": "22", "OPENED": "Y"}
    leads = [lead]
    if change == "missing-lead":
        leads = []
    elif change == "extra-lead":
        leads.append({**lead, "ID": "9"})
    elif change == "duplicate-lead":
        leads.append(lead)
    elif change == "closed-deal":
        deal["STAGE_SEMANTIC_ID"] = "S"
    elif change == "missing-semantic":
        deal.pop("STAGE_SEMANTIC_ID")
    elif change == "stage-drift":
        deal["STAGE_ID"] = "C21:FOLLOW_UP"
    elif change == "owner-drift":
        lead["ASSIGNED_BY_ID"] = "99"
    _write_jsonl(cache, "bx_leads", leads)
    _write_jsonl(cache, "bx_deals", [deal])
    has_task_pages = bool(change and change.endswith("task-pages"))
    task_ids = [] if change == "empty-task-pages" else ["70"]
    if has_task_pages:
        task_rows = [{"id": task_id, "title": "Private task title"} for task_id in task_ids]
        if change == "duplicate-task-pages":
            task_rows *= 2
        _write_jsonl(cache, "bx_tasks", task_rows)
    _seal_private_cache_for_test(cache, include_tasks=has_task_pages)
    if has_task_pages:
        manifest_path = cache / "private-source-manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        manifest["cache"]["bx_tasks"]["pagination"] = {
            "scope": "visible_to_connection", "api_total": len(task_ids),
            "page_sizes": [50 if change == "invalid-task-pages" else len(task_ids)],
            "task_ids_sha256": hashlib.sha256("\n".join(task_ids).encode()).hexdigest(),
        }
        manifest_body = json.dumps(manifest).encode()
        manifest_path.write_bytes(manifest_body)
        cache_format = manifest["format"]
        (cache / "PRIVATE_CACHE_FORMAT").write_bytes(
            f"{cache_format}:{hashlib.sha256(manifest_body).hexdigest()}\n".encode("ascii")
        )
    approval_file = (tmp_path / "open-scope.json").resolve()
    body = json.dumps({
        "format": "CRM-FIN-Q3-001-open-card-scope-v1", "source": source,
        "cache_sha256": {
            name: hashlib.sha256((cache / f"{name}.jsonl").read_bytes()).hexdigest()
            for name in ("bx_leads", "bx_deals")
        },
    }).encode()
    approval_file.write_bytes(body)
    if change == "resealed-cache":
        _write_jsonl(cache, "bx_leads", [{**lead, "TITLE": "Changed after review"}])
        _seal_private_cache_for_test(cache)
    since = "2026-11-30T12:01:00+00:00" if change == "stale" else "2026-11-30T12:00:00+00:00"
    monkeypatch.setenv("IMPORT_CACHE_DIR", str(cache))
    monkeypatch.setenv("IMPORT_BITRIX_OPEN_SCOPE", str(approval_file))
    monkeypatch.setenv("IMPORT_BITRIX_OPEN_SCOPE_SHA256", "0" * 64 if change == "bad-pin" else hashlib.sha256(body).hexdigest())
    monkeypatch.setenv("IMPORT_BITRIX_OPEN_SCOPE_SINCE", since)
    monkeypatch.delenv("AIOS_DATABASE_URL", raising=False)
    monkeypatch.setattr(importer, "_isolated_database", lambda: pytest.fail("opened database"))
    monkeypatch.setattr(importer, "extract", lambda: pytest.fail("called source"))
    monkeypatch.setattr(sys, "argv", ["import_month.py", "verify-bitrix-open-scope"])

    if code:
        with pytest.raises(SystemExit) as failure:
            importer._run_cli()
        assert failure.value.code == 2
        output = capsys.readouterr()
        error_code = code if code.startswith("BITRIX_") else f"BITRIX_OPEN_SCOPE_{code}"
        assert output.out == "" and output.err == f"import: failed; code={error_code}\n"
    else:
        importer._run_cli()
        output = capsys.readouterr()
        assert output.err == ""
        expected = {
            "captured_at_utc": "2026-11-30T12:00:00+00:00", "open_card_counts": {"bx_leads": 1, "bx_deals": 1},
            "cutover_blockers": [
                {"reason": "crm_access_policy_unverified", "cardCount": 2},
                {"reason": "crm_linked_contacts_unavailable", "cardCount": 1, "contactCount": 1},
            ],
        }
        if change is not None and change.startswith("compact-contact"):
            expected["cutover_blockers"] = [
                {"reason": "crm_access_policy_unverified", "cardCount": 2},
                {"reason": "task_details_unverified", "taskReferenceCount": 1},
                {"reason": "crm_card_contacts_unverified", "cardCount": 2 if change == "compact-contact-scope" else 1},
            ]
        if has_task_pages:
            expected["task_pagination"] = {
                "scope": "visible_to_connection", "task_count": len(task_ids),
                "captured_task_count": 1, "captured_tasks_missing": 1 - len(task_ids),
            }
        if change == "empty-task-pages":
            expected["cutover_blockers"].append({
                "reason": "captured_tasks_missing_from_export", "taskCount": 1,
            })
        elif change is None or not change.startswith("compact-contact"):
            expected["cutover_blockers"].insert(1, {"reason": "task_details_unverified", "taskReferenceCount": 1})
        assert "Private task title" not in output.out
        assert json.loads(output.out) == expected


@pytest.mark.parametrize("error", [None, "APPROVAL_INVALID", "CAPTURE_ORDER"])
def test_compare_open_scopes_cli_checks_both_pins_and_counts_typed_changes(tmp_path, monkeypatch, capsys, error):
    import sys

    from scripts import import_month as importer
    from tests.test_import_month import _make_cache, _seal_private_cache_for_test, _write_jsonl

    def seal_scope(prefix, day, leads, deals):
        cache = (tmp_path / f"cache-{day}").resolve()
        cache.mkdir()
        _make_cache(cache)
        cards = []
        digests = {}
        for name, kind, stage_prefix, rows in (("bx_leads", 1, "STATUS", leads), ("bx_deals", 2, "STAGE", deals)):
            _write_jsonl(cache, name, rows)
            digests[name] = hashlib.sha256((cache / f"{name}.jsonl").read_bytes()).hexdigest()
            cards.extend({"entityType": kind, "source": {
                "id": row["ID"], "stageId": row[f"{stage_prefix}_ID"], "stageSemanticId": "P",
                "categoryId": row.get("CATEGORY_ID"), "assignedById": row["ASSIGNED_BY_ID"],
                "opened": row["OPENED"],
            }} for row in rows)
        _seal_private_cache_for_test(cache)
        approval = (tmp_path / f"approval-{day}.json").resolve()
        content = json.dumps({
            "format": "CRM-FIN-Q3-001-open-card-scope-v1", "cache_sha256": digests,
            "source": {"format": 1, "capturedAt": f"2026-11-{day}T08:00:00+00:00", "cards": cards},
        }).encode()
        approval.write_bytes(content)
        monkeypatch.setenv(f"{prefix}_OPEN_SCOPE", str(approval))
        monkeypatch.setenv(f"{prefix}_OPEN_SCOPE_SHA256", hashlib.sha256(content).hexdigest())
        monkeypatch.setenv(f"{prefix}_OPEN_SCOPE_SINCE", "2026-11-01T00:00:00+00:00")
        return cache

    lead = {"ID": "8", "STATUS_ID": "NEW", "STATUS_SEMANTIC_ID": "P", "ASSIGNED_BY_ID": "22", "OPENED": "N"}
    deal = {"ID": "8", "STAGE_ID": "C21:NEW", "STAGE_SEMANTIC_ID": "P", "CATEGORY_ID": "21",
            "ASSIGNED_BY_ID": "22", "OPENED": "Y", "TITLE": "Synthetic private title"}
    removed_deal = {**deal, "ID": "9"}
    previous_day, current_day = (30, 29) if error == "CAPTURE_ORDER" else (29, 30)
    previous_cache = seal_scope("IMPORT_BITRIX_PREVIOUS", previous_day, [lead], [deal, removed_deal])
    current_cache = seal_scope("IMPORT_BITRIX", current_day, [lead, {**lead, "ID": "9"}], [{
        **deal, "STAGE_ID": "C42:FOLLOW_UP", "CATEGORY_ID": "42", "ASSIGNED_BY_ID": "55", "OPENED": "N",
    }])
    monkeypatch.setenv("IMPORT_BITRIX_PREVIOUS_CACHE_DIR", str(previous_cache))
    monkeypatch.setenv("IMPORT_CACHE_DIR", str(current_cache))
    if error == "APPROVAL_INVALID":
        monkeypatch.setenv("IMPORT_BITRIX_PREVIOUS_OPEN_SCOPE_SHA256", "0" * 64)
    monkeypatch.setattr(importer, "_isolated_database", lambda: pytest.fail("opened database"))
    monkeypatch.setattr(importer, "extract", lambda: pytest.fail("called source"))
    monkeypatch.setattr(sys, "argv", ["import_month.py", "compare-bitrix-open-scopes"])

    if error:
        with pytest.raises(SystemExit) as failure:
            importer._run_cli()
        assert failure.value.code == 2
        output = capsys.readouterr()
        assert output.out == "" and output.err == f"import: failed; code=BITRIX_OPEN_SCOPE_{error}\n"
    else:
        importer._run_cli()
        output = capsys.readouterr()
        assert output.err == ""
        assert "Synthetic private title" not in output.out and "C42:FOLLOW_UP" not in output.out
        report = json.loads(output.out)
        assert report["source_visibility_verified"] is False
        assert report["current"]["cutover_blockers"] == [
            {"reason": "crm_access_policy_unverified", "cardCount": 3},
            {"reason": "task_details_unverified"},
            {"reason": "crm_card_contacts_unverified", "cardCount": 3},
        ]
        assert report["changes"] == {
            "bx_leads": {"added_to_capture": 1, "absent_from_capture": 0, "unchanged": 1, "changed": 0,
                         "stage_changed": 0, "funnel_changed": 0, "owner_changed": 0, "opened_flag_changed": 0},
            "bx_deals": {"added_to_capture": 0, "absent_from_capture": 1, "unchanged": 0, "changed": 1,
                         "stage_changed": 1, "funnel_changed": 1, "owner_changed": 1, "opened_flag_changed": 1},
        }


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


@pytest.mark.parametrize("accounting_pg_revision", ["0386"], indirect=True)
async def test_task_lead_link_migration_preserves_legacy_and_protects_resolved_links(pg_factory):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError, IntegrityError

    from modules.leads.models import Lead
    from modules.sales.models import DealTask

    migration = import_module("migrations.versions.0387_bitrix_task_lead_link")

    def apply(connection, action):
        with Operations.context(MigrationContext.configure(connection)):
            action()

    insert_link = text("""
        INSERT INTO sales.deal_task_crm_link (task_id, ordinal, raw_binding, entity_type, source_id, lead_id)
        VALUES (:task_id, 1, 'L_20', :entity_type, '20', :lead_id)
    """)
    read_links = text("""
        SELECT ordinal, raw_binding, lead_id FROM sales.deal_task_crm_link
        WHERE task_id = :task_id ORDER BY ordinal
    """)
    async with pg_factory() as session:
        lead = Lead(name="Synthetic resolved lead", message="bitrix://lead/20")
        task = DealTask(title="Synthetic lead task", source_ref="bitrix:task:42")
        session.add_all((lead, task))
        await session.flush()
        # Insert a legacy binding while the pinned schema still has no lead_id.
        await session.execute(text("""
            INSERT INTO sales.deal_task_crm_link (task_id, ordinal, raw_binding, entity_type, source_id)
            VALUES (:task_id, 0, 'L_10', 'L', '10')
        """), {"task_id": task.id})
        connection = await session.connection()
        await connection.run_sync(apply, migration.upgrade)
        assert (await session.execute(read_links, {"task_id": task.id})).all() == [(0, "L_10", None)]

        for entity_type, lead_id, sqlstate in [("L", -1, "23503"), ("D", lead.id, "23514"), (None, lead.id, "23514")]:
            with pytest.raises(IntegrityError) as failure:
                async with session.begin_nested():
                    await session.execute(insert_link, {"task_id": task.id, "entity_type": entity_type, "lead_id": lead_id})
            assert failure.value.orig.sqlstate == sqlstate

        await session.execute(insert_link, {"task_id": task.id, "entity_type": "L", "lead_id": lead.id})
        with pytest.raises(DBAPIError, match="resolved task lead links would be lost"):
            async with session.begin_nested():
                nested_connection = await session.connection()
                await nested_connection.run_sync(apply, migration.downgrade)
        assert (await session.execute(read_links, {"task_id": task.id})).all() == [
            (0, "L_10", None), (1, "L_20", lead.id),
        ]

        await session.execute(text("DELETE FROM sales.deal_task_crm_link WHERE task_id = :task_id AND ordinal = 1"),
                              {"task_id": task.id})
        await connection.run_sync(apply, migration.downgrade)
        assert await session.scalar(text("""
            SELECT raw_binding FROM sales.deal_task_crm_link WHERE task_id = :task_id
        """), {"task_id": task.id}) == "L_10"
