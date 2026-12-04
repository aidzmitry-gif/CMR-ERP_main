import asyncio
import json
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text

from core.domain.document_source import DocumentSourceMove, DocumentSourceRevision
from core.domain.models import CatalogSourceIdentity, CatalogSourceRevision, Sku, SyncLink, User
from core.domain.reference import Currency
from core.services.native_catalog_import import NOMENCLATURE
from core.services.native_document_stage import (
    BOUND,
    REQUIRED_HOLDS,
    DocumentStageConflict,
    stage_documents,
)
from modules.accounting import (
    inventory_cost,
    inventory_issues,
    onec_inventory_scope,
    onec_ledger_close,
    onec_ledger_intake,
    onec_ledger_replay,
    onec_report_documents,
    onec_vat_rehearsal,
    opening_import,
    service,
)
from modules.accounting.closing_commands import checksum
from modules.accounting.fx_revaluation import closing_review
from modules.accounting.models import (
    AccessGrant,
    Account,
    Audit,
    Entry,
    Line,
    OpeningImportReceipt,
    Organization,
    Period,
    Policy,
)
from modules.accounting.onec_balance_rehearsal import MEASURES
from modules.accounting.onec_cash_source import ACCOUNTS, ARTICLE_DIMENSION, BANK_DIMENSION
from modules.accounting.onec_ledger_source import CLOSING_CLASSES
from modules.accounting.onec_vat_source import REGISTERS, RETURN_TYPE
from modules.accounting.schemas import (
    ImportInput,
    InventoryIssueDocument,
    InventoryLotQuery,
    PostingInput,
)
from modules.wms.models import WarehouseDirectory
from scripts.stage_onec_cutover_archive import apply_archive
from scripts.verify_onec_ledger_import import apply_cutover, close_cutover, preview_target
from scripts.verify_onec_report_documents import expected_scope, verify_target
from tests.accounting.test_postgres import pg_factory  # noqa: F401
from tests.integration.test_invoice_issuance_postgres import issuance_pg  # noqa: F401


def _quarter_source(unp, *, historical_vat=False, historical_cash=False, historical_cash_refund=False,
                    historical_vat_return=False, historical_input_vat_purchase=False,
                    historical_supplier_payment=False):
    deb = {"account": "41", "accountRef": "source-inventory", "dimensions": []}
    cr = {"account": "90.04.1", "accountRef": "source-cost", "dimensions": []}
    for row in (deb, cr):
        row.update(currencyRef=None, foreignAmount=None, quantity=None, departmentRef=None, activityRef=None)
    accounts = {side["accountRef"]: {
        "Ref_Key": side["accountRef"], "Code": side["account"], "OffBalance": False,
    } for side in (deb, cr)}
    ledger, operations, months, turnover = [], [], {}, []
    for i, month in enumerate(("2026-07", "2026-08", "2026-09"), 1):
        monthly = {}
        for kind in sorted(CLOSING_CLASSES):
            posting = {"recorderType": "Document_" + kind, "recorder": str(uuid4()), "line": 1,
                       "period": month + "-28T00:00:00", "bynCents": 100, "sides": {"Dr": deb, "Cr": cr}}
            ledger.append(posting)
            operations.append({"month": month, "class": kind, "recorder": posting["recorder"],
                               "recorderType": posting["recorderType"], "lines": [posting]})
            monthly[kind] = {"documents": 1, "lines": 1, "negativeLines": 0, "signedPostingCents": 100}
        months[month] = {"operations": monthly, "closingWithAllSourceMovementsCents": {"41": 100 + i * 500},
                         "closingWithoutCurrentMonthResultTransferCents": {"41": i * 500}}
        turnover.extend([month, side, "onBalance", 500] for side in ("Dr", "Cr"))
    positions = [
        {"scope": "balance", "accountCode": code, "accountRef": key, "amountBynCents": amount,
         "foreignAmountCents": 0, "quantityMilliunits": 0, "currencyRef": None, "dimensions": [],
         "departmentRef": None, "activityRef": None}
        for code, key, amount in (("41", "source-inventory", 100), ("84", "source-equity", -100))
    ]
    if historical_vat or historical_vat_return:
        vat_debit = {**deb, "account": "90.02", "accountRef": "source-output-vat"}
        vat_credit = {**cr, "account": "68.02.1", "accountRef": "source-vat-payable"}
        for side in (vat_debit, vat_credit):
            accounts[side["accountRef"]] = {"Ref_Key": side["accountRef"], "Code": side["account"], "OffBalance": False}
        ledger.append({"recorderType": "Document_sale", "recorder": str(uuid4()), "line": 1,
                       "period": "2026-07-28T00:00:00", "bynCents": 100,
                       "sides": {"Dr": vat_debit, "Cr": vat_credit}})
        for item in turnover:
            if item[0] == "2026-07":
                item[3] += 100
    if historical_vat or historical_vat_return or historical_input_vat_purchase:
        accounts["source-input-vat"] = {
            "Ref_Key": "source-input-vat", "Code": "18", "OffBalance": False,
        }
        accounts["source-vat-payable"] = {
            "Ref_Key": "source-vat-payable", "Code": "68.02.1", "OffBalance": False,
        }
        positions.append({**positions[0], "accountCode": "18", "accountRef": "source-input-vat"})
        positions[1]["amountBynCents"] -= 100
    if historical_vat_return:
        ledger.append({"recorderType": RETURN_TYPE, "recorder": str(uuid4()), "line": 1,
                       "period": "2026-08-15T00:00:00", "bynCents": -100,
                       "sides": {"Dr": vat_debit, "Cr": vat_credit}})
        for item in turnover:
            if item[0] == "2026-08":
                item[3] -= 100
    if historical_cash or historical_cash_refund or historical_supplier_payment:
        dims = [[str(uuid4()), label, str(uuid4())] for label in (BANK_DIMENSION, ARTICLE_DIMENSION)]
        bank = {**deb, "account": "51", "accountRef": "source-bank", "dimensions": dims}
        customer = {**cr, "account": "62.01", "accountRef": "source-customer"}
        for side in (bank, customer):
            accounts[side["accountRef"]] = {"Ref_Key": side["accountRef"], "Code": side["account"], "OffBalance": False}
        if historical_cash_refund or historical_supplier_payment:
            if historical_supplier_payment:
                other = {**cr, "account": "76.09", "accountRef": "source-supplier-settlement"}
                accounts[other["accountRef"]] = {
                    "Ref_Key": other["accountRef"], "Code": other["account"], "OffBalance": False,
                }
            else:
                other = customer
            ledger.append({"recorderType": "Document_СписаниеБезналичныхДенежныхСредств", "recorder": str(uuid4()),
                           "line": 1, "period": "2026-08-26T00:00:00", "bynCents": 100,
                           "sides": {"Dr": other, "Cr": bank}})
            positions.append({**positions[0], "accountCode": "51", "accountRef": "source-bank",
                              "amountBynCents": 100, "dimensions": dims})
            positions[1]["amountBynCents"] -= 100
            cash_month = "2026-08"
        else:
            ledger.append({"recorderType": "Document_ПоступлениеБезналичныхДенежныхСредств", "recorder": str(uuid4()),
                           "line": 1, "period": "2026-07-26T00:00:00", "bynCents": 100,
                           "sides": {"Dr": bank, "Cr": customer}})
            cash_month = "2026-07"
        for item in turnover:
            if item[0] == cash_month:
                item[3] += 100
    return {
        "book": {"scope": {"authorizedUNP": unp, "through": "2026-09-30"},
                 "source": {"ledger": ledger, "accountMetaByRef": accounts, "monthDrCr": turnover}},
        "closing": {"months": months, "sourceOperations": operations},
        "opening": {"organizationUNP": unp, "cutover": "2026-07-01", "positions": positions},
    }


def _sales_register(posting):
    org_ref = str(uuid4())
    sales = {"Active": True, "LineNumber": "1", "Period": posting["period"],
             "Recorder": posting["recorder"], "Recorder_Type": "StandardODATA." + posting["recorderType"],
             "Организация_Key": org_ref, "НДС": "1.00"}
    return {
        "organization_ref": org_ref,
        "registers": {
            "format": 1, "scope": "2026-Q3",
            "registers": {name: {"complete": True, "http": 200, "duplicates": 0, "readbackStable": True,
                                 "inactiveInScope": 0, "rawCount": 1, "rows": [sales] if name == "sales" else []}
                          for name in REGISTERS},
        },
        "returns": {"directOData": {"returns": [], "invoices": []}},
    }


def _purchase_vat_register(purchase_posting, deduction_posting, input_vat_account_ref):
    organization_ref = str(uuid4())
    invoice_type = "StandardODATA." + purchase_posting["recorderType"]
    invoice_ref = purchase_posting["recorder"]

    def row(posting, number, record_type):
        return {
            "Active": True,
            "LineNumber": str(number),
            "Period": posting["period"],
            "Recorder": posting["recorder"],
            "Recorder_Type": "StandardODATA." + posting["recorderType"],
            "RecordType": record_type,
            "Организация_Key": organization_ref,
            "СчетФактура": invoice_ref,
            "СчетФактура_Type": invoice_type,
            "СтавкаНДС": "20%",
            "ВидЦенности": "Товары",
            "ВидДеятельностиНДС": "ОблагаемыеНДС",
            "НДС": "2.00",
            "СчетУчетаНДС_Key": input_vat_account_ref,
        }

    registers = {name: [] for name in REGISTERS}
    registers["purchases"] = [row(purchase_posting, 1, "Receipt")]
    registers["presented"] = [
        row(purchase_posting, 1, "Receipt"),
        row(purchase_posting, 2, "Expense"),
    ]
    registers["deductions"] = [
        row(deduction_posting, 1, "Expense"),
        row(purchase_posting, 2, "Receipt"),
    ]
    return {
        "organization_ref": organization_ref,
        "registers": {
            "format": 1,
            "scope": "2026-Q3",
            "registers": {
                name: {"complete": True, "http": 200, "duplicates": 0, "readbackStable": True,
                       "inactiveInScope": 0, "rawCount": len(rows), "rows": rows}
                for name, rows in registers.items()
            },
        },
        "returns": {"directOData": {"returns": [], "invoices": []}},
    }


def _cash_register(posting, *, customer_refund=False, supplier_payment=False):
    org_ref = str(uuid4())
    bank_side, bank_leg = next((name, side) for name, side in posting["sides"].items()
                               if side is not None and side["account"] == "51")
    other_side = "Cr" if bank_side == "Dr" else "Dr"
    other_leg = posting["sides"][other_side]
    bank_ref, article_ref = (row[2] for row in bank_leg["dimensions"])
    row = {key: posting[key] for key in ("recorderType", "recorder", "line", "period", "bynCents")}
    row.update(account="51", otherAccount=other_leg["account"], bankAccountRef=bank_ref, cashArticleRef=article_ref,
               currencyRef=None, foreignAmount="0", side=bank_side, **{"class": "bank_external_candidate"})
    zero = dict.fromkeys(ACCOUNTS, 0)
    if customer_refund or supplier_payment:
        opening_by_month = {"2026-07": 100, "2026-08": 100, "2026-09": 0}
        closing_by_month = {"2026-07": 100, "2026-08": 0, "2026-09": 0}
        opening_groups = [{"account": "51", "bankAccountRef": bank_ref, "currencyRef": None,
                           "bynCents": 100, "foreignAmount": "0"}]
        operation = "ОплатаПоставщику" if supplier_payment else "ВозвратОплатыКлиенту"
        documents = [{"type": posting["recorderType"], "ref": posting["recorder"], "org": org_ref,
                      "posted": True, "bankPosted": True, "operation": operation,
                      "bank": bank_ref, "date": posting["period"][:10]}]
        linked_line_keys = [[posting["recorderType"], posting["recorder"], posting["line"], bank_side]]
        movement_kind = ""
    else:
        opening_by_month = {"2026-07": 0, "2026-08": 100, "2026-09": 100}
        closing_by_month = {month: 100 for month in ("2026-07", "2026-08", "2026-09")}
        opening_groups = []
        documents, linked_line_keys = [], []
        movement_kind = "СредстваПолученныеОтПокупателейИЗаказчиков"
    activities = {
        month: {
            "openingCents": {**zero, "51": opening_by_month[month]},
            "closingCents": {**zero, "51": closing_by_month[month]},
            "accounts": {code: {
                "creditCents": 100 if (customer_refund or supplier_payment)
                and (month, code) == ("2026-08", "51") else 0,
                "debitCents": 100 if not (customer_refund or supplier_payment)
                and (month, code) == ("2026-07", "51") else 0,
            } for code in ACCOUNTS},
        } for month in ("2026-07", "2026-08", "2026-09")
    }
    return {
        "control": {"format": 1, "cashScope": ["51", "52"], "cashLegs": [row], "bridgeLines": [],
                    "openingCashGroups": opening_groups, "monthly": activities},
        "directory": {
            "format": 1,
            "bankCrosswalk": [{"ref": bank_ref, "owner": org_ref, "currency": str(uuid4()), "ledgerCurrencyRefs": [],
                              "cardLedgerCode": "51", "sourceBookCode": "51", "comparison": "exact_source_ledger_account"}],
            "articles": [{"ref": article_ref, "name": "Расчёты с поставщиками" if supplier_payment else "Заказ клиента",
                          "folder": False, "deleted": False,
                          "movementKind": movement_kind}],
        },
        "primary": {"format": 1, "documents": documents, "linkedLineKeys": linked_line_keys},
    }


def _quarter_trial_inputs(unp):
    package = _quarter_source(unp, historical_cash=True)
    book = package["book"]["source"]
    bank_posting = book["ledger"][-1]
    bank_dimensions = bank_posting["sides"]["Dr"]["dimensions"]
    cash = _cash_register(bank_posting)
    vat = _sales_register(bank_posting)
    for register in vat["registers"]["registers"].values():
        register.update(rawCount=0, rows=[])
    # Keep the certified closing operations, with no income or expense in this trial.
    for posting in book["ledger"][:-1]:
        posting["sides"]["Cr"].update(account="62.01", accountRef="source-customer")
    chart = book["accountMetaByRef"]
    for account in chart.values():
        account["ExtDimensionTypes"] = []
    chart["source-bank"]["ExtDimensionTypes"] = [
        {"ExtDimensionType_Key": kind, "TurnoversOnly": label == ARTICLE_DIMENSION}
        for kind, label, _ in bank_dimensions
    ]
    package["opening"]["accounts"] = {"84": {
        "Code": "84", "Ref_Key": "source-equity", "OffBalance": False, "ExtDimensionTypes": [],
    }}
    references = {"41": "source-inventory", "84": "source-equity", "51": "source-bank", "62.01": "source-customer"}
    trial = {"format": 1, "organizationUNP": unp, "months": {}}
    for index, month in enumerate(sorted(package["closing"]["months"])):
        inventory = 100 + index * 500
        bank = 100 if index else 0
        customer = -(index * 500 + bank)
        credit = 500 if index else 600
        amounts = {
            "41": (inventory, 500, 0, inventory + 500), "84": (-100, 0, 0, -100),
            "51": (bank, 100 - bank, 0, 100), "62.01": (customer, 0, credit, customer - credit),
            "99.01": (0, 0, 0, 0),
        }
        account_controls = {
            code: {"offBalance": False, **{key: [value, 0, 0] for key, value in zip(MEASURES, values, strict=True)}}
            for code, values in amounts.items()
        }
        analytics = [
            {**deepcopy(account_controls[code]), "accountCode": code,
             "key": [reference, None, None, None, bank_dimensions[:1] if code == "51" else []]}
            for code, reference in references.items()
        ]
        trial["months"][month] = {"accounts": account_controls, "analyticalRows": analytics}
    return package, vat, cash, trial


def _held_revision(entity, header):
    raw = json.dumps(header, ensure_ascii=False)
    return {
        "entity": entity, "source_guid": header["Ref_Key"], "data_version": header["DataVersion"],
        "source_text": raw, "source_sha256": sha256(raw.encode()).hexdigest(), "source_scope": BOUND,
        "status": "HELD_SOURCE_ONLY", "holds": sorted(REQUIRED_HOLDS),
    }


async def test_operator_closes_quarter_only_with_reconciled_trial(issuance_pg, monkeypatch):  # noqa: F811
    api, factory = issuance_pg
    unp = "123456789"
    start = date(2026, 7, 1)
    actor = "cutover-quarter-reviewer"
    api.headers["X-User"] = actor
    async with factory.begin() as session:
        org = Organization(name="Operator trial rehearsal", unp=unp)
        session.add_all((org, User(username=actor, full_name="Trial reviewer", role="director")))
        await session.flush()
        org_id = org.id
        session.add_all((
            AccessGrant(organization_id=org_id, subject=actor, role="chief"),
            Policy(organization_id=org_id, effective_from=start, reference="Rehearsal", inventory_method="specific",
                   allocation_basis="direct_cost", depreciation_method="straight_line", normative_reference="Fixture",
                   normative_verified=True, approved_by=actor),
        ))
        for code, category in (("41", "asset"), ("51", "asset"), ("62.01", "asset"), ("84", "equity")):
            session.add(Account(
                organization_id=org_id, code=code, valid_from=start, title=code, category=category,
                cash=code == "51", currency_tracking=False, quantity_tracking=False,
                required_dimensions=[], normative_ref="Fixture",
            ))
    db_url = factory.kw["bind"].url.render_as_string(hide_password=False)
    monkeypatch.setenv("ONEC_CUTOVER_DB_URL", db_url)
    monkeypatch.setenv("ONEC_PREFLIGHT_DB_URL", db_url)
    package, vat, cash, trial = _quarter_trial_inputs(unp)
    source_book = package["book"]["source"]
    cash_source = source_book["ledger"][-1]
    later_payments = {date(2026, 10, 12): 230, date(2026, 11, 17): 470}
    package["book"]["scope"]["through"] = "2026-11-30"
    for day, cents in later_payments.items():
        source_book["ledger"].append({
            **cash_source, "recorder": str(uuid4()), "period": f"{day}T00:00:00", "bynCents": cents,
        })
        source_book["monthDrCr"].extend([str(day)[:7], side, "onBalance", cents] for side in ("Dr", "Cr"))
    open_months = dict.fromkeys((*trial["months"], "2026-10", "2026-11"), False)
    draft = await preview_target(org_id, package, {}, include_opening_command=True)
    async with factory.begin() as session:
        await opening_import.confirm(session, org_id, ImportInput.model_validate(draft["opening_command"]), actor)
    reviewed = await preview_target(org_id, package, {})
    assert reviewed["opening_already_confirmed"]
    plan = reviewed["plan_sha256"]
    booked = await apply_cutover(org_id, package, {}, plan)

    async def close(control):
        return await close_cutover(
            org_id, package, "2026-Q3", booked["receipt_id"], plan, vat=vat, cash=cash, trial=control,
        )

    async def ledger_state():
        async with factory() as session:
            return (
                await session.scalar(select(func.count(Entry.id)).where(Entry.organization_id == org_id)),
                await session.scalar(select(func.count(Line.id)).join(Entry).where(Entry.organization_id == org_id)),
            )

    controls = (onec_ledger_close.ACTION, onec_vat_rehearsal.ACTION)
    before = await ledger_state()
    mismatched = deepcopy(trial)
    mismatched["months"]["2026-08"]["analyticalRows"][0]["key"][2] = str(uuid4())
    with pytest.raises(service.AccountingError, match=r"2026-08: .*balance analytics differ"):
        await close(mismatched)
    assert await ledger_state() == before
    async with factory() as session:
        assert not await session.scalar(select(Audit.id).where(Audit.organization_id == org_id, Audit.action.in_(controls)))
        periods = await session.scalars(select(Period).where(Period.organization_id == org_id))
        assert {period.month: period.closed for period in periods} == open_months

    entity = cash_source["recorderType"]
    org_ref = cash["directory"]["bankCrosswalk"][0]["owner"]
    cash_header = {
        "Ref_Key": cash_source["recorder"], "DataVersion": "cutover-v1", "Date": cash_source["period"],
        "Posted": True, "DeletionMark": False, "Организация_Key": org_ref,
    }
    moved_header = {**cash_header, "Ref_Key": str(uuid4())}
    originals = [_held_revision(entity, header) for header in (cash_header, moved_header)]
    entity_scopes = {entity: BOUND}
    async with factory.begin() as session:
        session.add(SyncLink(entity_type="organization", entity_id=org_id, system="1c", external_ref=org_ref,
                             origin="1c", direction="in", state="synced"))
        await session.flush()
        await session.run_sync(lambda sync: stage_documents(
            sync, "original-july", originals, actor=actor, entity_scopes=entity_scopes,
            organization_sha256=sha256(org_ref.encode()).hexdigest(),
            period_start=datetime(2026, 7, 1), period_end=datetime(2026, 8, 1),
        ))
    archive = {
        "namespace": "cutover-july-november", "period_start": "2026-07-01", "period_end": "2026-12-01",
        "organization_ref": org_ref, "entity_scopes": entity_scopes,
        "rows": [
            _held_revision(entity, {**cash_header, "DataVersion": "cutover-v2"}),
            _held_revision(entity, {**moved_header, "DataVersion": "cutover-v2", "Date": "2026-08-03T00:00:00"}),
        ],
        "expected_previous": [
            {"entity": entity, "source_guid": row["source_guid"], "sha256": row["source_sha256"]} for row in originals
        ],
    }
    with pytest.raises(DocumentStageConflict, match="ARCHIVE_BOOK_PERIOD_MISMATCH"):
        await apply_archive(org_id, booked["receipt_id"], booked["digest"], plan,
                            {**archive, "period_end": "2026-10-01"})
    initial_results = await asyncio.gather(
        apply_archive(org_id, booked["receipt_id"], booked["digest"], plan, archive),
        apply_archive(org_id, booked["receipt_id"], booked["digest"], plan, archive),
    )
    assert sorted(initial_results, key=lambda result: result["replayed"]) == [
        {"created": 0, "corrected": 1, "moved": 1, "replayed": 0, "held": 2},
        {"created": 0, "corrected": 0, "moved": 0, "replayed": 2, "held": 2},
    ]
    assert await ledger_state() == before

    closed = await close(trial)
    assert await apply_cutover(org_id, package, {}, plan) == booked
    assert await apply_archive(org_id, booked["receipt_id"], booked["digest"], plan, archive) == {
        "created": 0, "corrected": 0, "moved": 0, "replayed": 2, "held": 2,
    }
    assert await close(trial) == closed

    saved_before_failure = await api.get(closed["report_path"])
    assert saved_before_failure.status_code == 200 and saved_before_failure.json()["digest"] == closed["digest"]

    failure_rows = []
    for row in archive["rows"]:
        header = json.loads(row["source_text"])
        header["DataVersion"] = "cutover-v3"
        failure_rows.append(_held_revision(entity, header))
    ordered_failure_rows = sorted(failure_rows, key=lambda row: (row["entity"], row["source_guid"]))
    previous_by_identity = {
        (row["entity"], row["source_guid"]): row["source_sha256"] for row in archive["rows"]
    }
    stale_previous = {
        (row["entity"], row["source_guid"]): previous_by_identity[(row["entity"], row["source_guid"])]
        for row in ordered_failure_rows
    }
    first_identity = ordered_failure_rows[0]["entity"], ordered_failure_rows[0]["source_guid"]
    second_identity = ordered_failure_rows[1]["entity"], ordered_failure_rows[1]["source_guid"]
    assert stale_previous[first_identity] == previous_by_identity[first_identity]
    stale_previous[second_identity] = next(
        row["source_sha256"] for row in originals
        if (row["entity"], row["source_guid"]) == second_identity
    )
    assert stale_previous[second_identity] != previous_by_identity[second_identity]
    invalid_archive = {**archive, "rows": failure_rows, "expected_previous": [
        {"entity": entity_name, "source_guid": source_guid, "sha256": digest}
        for (entity_name, source_guid), digest in stale_previous.items()
    ]}

    async def archive_state():
        async with factory() as session:
            revisions = (await session.scalars(select(DocumentSourceRevision).where(
                DocumentSourceRevision.organization_sha256 == sha256(org_ref.encode()).hexdigest(),
                DocumentSourceRevision.source_guid.in_([cash_header["Ref_Key"], moved_header["Ref_Key"]]),
            ).order_by(DocumentSourceRevision.namespace, DocumentSourceRevision.source_guid,
                       DocumentSourceRevision.revision_no))).all()
            revision_state = tuple((
                row.id, row.namespace, row.entity, row.source_guid, row.revision_no, row.data_version,
                row.source_sha, row.previous_sha, row.period_start, row.period_end,
            ) for row in revisions)
            revision_ids = [row.id for row in revisions]
            moves = tuple((await session.execute(select(
                DocumentSourceMove.previous_revision_id, DocumentSourceMove.next_revision_id,
            ).where(
                DocumentSourceMove.previous_revision_id.in_(revision_ids),
            ).order_by(DocumentSourceMove.previous_revision_id))).all())
            return revision_state, moves

    revisions_before_failure = await archive_state()
    current_archive_sha = {
        (row["entity"], row["source_guid"]): row["source_sha256"] for row in archive["rows"]
    }
    known_source_sha = {item[6] for item in revisions_before_failure[0]}
    assert current_archive_sha[first_identity] in known_source_sha
    assert current_archive_sha[second_identity] in known_source_sha
    assert stale_previous[first_identity] == current_archive_sha[first_identity]
    assert stale_previous[second_identity] != current_archive_sha[second_identity]
    assert current_archive_sha[first_identity] != next(
        row["source_sha256"] for row in invalid_archive["rows"]
        if (row["entity"], row["source_guid"]) == first_identity
    )
    with pytest.raises(DocumentStageConflict, match="EXPECTED_PREVIOUS_SHA"):
        await apply_archive(org_id, booked["receipt_id"], booked["digest"], plan, invalid_archive)
    assert await archive_state() == revisions_before_failure
    assert await ledger_state() == before
    assert await close(trial) == closed
    after_archive_failure = await api.get(closed["report_path"])
    assert after_archive_failure.status_code == 200 and after_archive_failure.json() == saved_before_failure.json()

    with pytest.raises(service.AccountingError, match="другой контрольной ОСВ"):
        await close(mismatched)
    assert await ledger_state() == before
    archived = await api.get(closed["report_path"])
    assert archived.status_code == 200 and archived.json()["digest"] == closed["digest"]
    report = archived.json()["report"]
    assert report["status"] == "closed_periods"
    assert (report["from"], report["to"]) == ("2026-07-01", "2026-09-30")
    quarter_cash = report["historical_cashflow"]
    assert quarter_cash["closing_cents"] == cash_source["bynCents"]
    assert [row["recorder"] for row in quarter_cash["details"]] == [cash_source["recorder"]]
    assert report["historical_pnl"]["totals"]["net_profit"] == 0
    assert [month["month"] for month in report["historical_account_reconciliation"]] == list(trial["months"])
    balances = report["historical_balance_reconciliation"]
    assert [month["analytical_rows"] for month in balances] == [4, 4, 4]
    assert [month["closing"] for month in balances] == [
        {"debit_cents": amount, "credit_cents": amount} for amount in (700, 1200, 1700)
    ]
    readiness_path = f"/accounting/organizations/{org_id}/quarters/2026-Q3/financial-closing-readiness"
    readiness_params = {"automatic_evidence": True, "include_cost_review": True}
    readiness = await api.get(readiness_path, params=readiness_params)
    assert readiness.status_code == 200, readiness.text
    result = readiness.json()
    historical_cutover = {"receipt_id": closed["receipt_id"], "digest": closed["digest"]}
    basis = {
        "organization_id": org_id,
        "quarter": "2026-Q3",
        "historical_cutover": historical_cutover,
        "months": [{"month": month, "status": "closed", "blocker": None} for month in trial["months"]],
    }
    assert result["status"] == "closed"
    assert result["historical_cutover"] == historical_cutover
    assert result["basis_digest"] == checksum(basis)
    replayed_readiness = await api.get(readiness_path, params=readiness_params)
    assert replayed_readiness.status_code == 200, replayed_readiness.text
    replayed_result = replayed_readiness.json()
    assert replayed_result["status"] == "closed"
    assert replayed_result["historical_cutover"] == historical_cutover
    assert replayed_result["basis_digest"] == result["basis_digest"]
    async with factory.begin() as session:
        periods = await session.scalars(select(Period).where(Period.organization_id == org_id))
        assert {period.month: period.closed for period in periods} == {**open_months, **dict.fromkeys(trial["months"], True)}
        later_debits = await session.execute(select(Entry.posting_date, Line.amount).join(Entry).where(
            Entry.organization_id == org_id, Entry.posting_date.in_(later_payments),
            Line.account_code == "51", Line.side == "debit",
        ).order_by(Entry.posting_date))
        assert [(day, int(amount * 100)) for day, amount in later_debits] == list(later_payments.items())
        receipts = (await session.scalars(select(Audit).where(
            Audit.organization_id == org_id, Audit.action.in_(controls),
        ))).all()
        assert sorted(row.action for row in receipts) == sorted(controls)
        saved = next(row for row in receipts if row.action == onec_ledger_close.ACTION)
        assert saved.detail["snapshot"]["historical_trial_digest"] == checksum(trial)
        edition_proof = await onec_report_documents.record_document_revisions(
            session, org_id, "2026-Q3", closed["receipt_id"], closed["digest"], {
                "organization_ref": org_ref, "book_digest": booked["digest"],
                "headers": {"source": {"sets": {entity: {"rows": [cash_header]}}}},
            },
        )
        assert edition_proof["complete"]
        binding, = edition_proof["bindings"]
        assert binding["edition"] == {
            "namespace": "original-july", "revision_no": 1, "data_version": cash_header["DataVersion"],
            "source_sha256": originals[0]["source_sha256"],
        }
    document = await api.get(
        f"{closed['report_path']}/sources/cashflow/{binding['line_id']}/document",
        params={"digest": closed["digest"]},
    )
    assert document.status_code == 200 and document.json()["source_sha256"] == originals[0]["source_sha256"]


@pytest.mark.parametrize("mapped", [True, False], ids=["confirmed-map", "unmapped"])
async def test_cutover_stock_scope_preserves_native_lot_cost_and_issue_replay(pg_factory, monkeypatch, mapped):  # noqa: F811
    unp, namespace, source_ref = "123456789", "synthetic-1c-catalog", str(uuid4())
    valid_from = date(2026, 6, 1)
    async with pg_factory.begin() as session:
        org = Organization(name="Synthetic stock cutover", unp=unp)
        history_sku = Sku(code="HISTORY-SKU", title="Historical item", unit="шт")
        operation_sku = Sku(code="NATIVE-SKU", title="Operating item", unit="шт")
        session.add_all((org, history_sku, operation_sku))
        await session.flush()
        org_id, history_id, operation_id = org.id, history_sku.id, operation_sku.id
        warehouse = WarehouseDirectory(organization_id=org_id, name="W", title="Synthetic warehouse", created_by="tester")
        session.add(warehouse)
        policy = Policy(
            organization_id=org_id, effective_from=valid_from, reference="Synthetic FIFO", inventory_method="fifo",
            allocation_basis="direct_cost", depreciation_method="straight_line", normative_reference="Fixture",
            normative_verified=True, approved_by="tester",
        )
        source_text = json.dumps({"Ref_Key": source_ref, "DataVersion": "fixture", "IsFolder": False,
                                  "Code": "HISTORY-SKU", "Description": "Historical item", "DeletionMark": False})
        source_sha, target_sha = sha256(source_text.encode("utf8")).hexdigest(), "b" * 64
        identity = CatalogSourceIdentity(
            namespace=namespace, entity=NOMENCLATURE, source_guid=source_ref, kind="sku", sku_id=history_id,
            source_sha=source_sha, revision_no=1, target_sha=target_sha, holds=[],
        )
        session.add_all((policy, identity))
        await session.flush()
        session.add(CatalogSourceRevision(
            identity_id=identity.id, revision_no=1, source_sha=source_sha, data_version="fixture",
            source_text=source_text, target_sha=target_sha, holds=[], actor="tester",
        ))
        for code, category in (("41", "asset"), ("84", "equity"), ("90.04.1", "expense")):
            session.add(Account(
                organization_id=org_id, code=code, valid_from=valid_from, title=code, category=category, cash=False,
                currency_tracking=False, quantity_tracking=code == "41", required_dimensions=[], normative_ref="Fixture",
            ))
        await session.flush()
        policy_id = policy.id
        identities = {
            "warehouse_identity": {"id": warehouse.id, "name": warehouse.name, "title": warehouse.title},
            "sku_identity": {"id": operation_id, "code": operation_sku.code,
                             "title": operation_sku.title, "unit": operation_sku.unit},
        }

    package = _quarter_source(unp)
    source_analytics = [[str(uuid4()), NOMENCLATURE, source_ref]]
    package["opening"]["positions"][0].update(dimensions=source_analytics, quantityMilliunits=1000)
    for row in package["book"]["source"]["ledger"]:
        row["sides"]["Dr"].update(dimensions=source_analytics, quantity="1")
    mapping = {
        "source_digest": checksum(package), "organization_unp": unp,
        "namespace": namespace, "sku_ids": {source_ref: history_id},
    } if mapped else None
    db_url = pg_factory.kw["bind"].url.render_as_string(hide_password=False)
    monkeypatch.setenv("ONEC_CUTOVER_DB_URL", db_url)
    monkeypatch.setenv("ONEC_PREFLIGHT_DB_URL", db_url)
    query = InventoryLotQuery(policy_id=policy_id, posting_date="2026-10-01", account="41", warehouse="W",
                              sku="NATIVE-SKU")
    if mapping is not None:
        wrong = {**mapping, "sku_ids": {source_ref: operation_id}}
        with pytest.raises(service.AccountingError, match="каталога ERP"):
            await preview_target(org_id, package, {}, inventory_sku_map=wrong)
    opening = await preview_target(org_id, package, {}, include_opening_command=True, inventory_sku_map=mapping)
    async with pg_factory.begin() as session:
        await opening_import.confirm(session, org_id, ImportInput.model_validate(opening["opening_command"]), "tester")
    plan = (await preview_target(org_id, package, {}, inventory_sku_map=mapping))["plan_sha256"]
    booked = await apply_cutover(org_id, package, {}, plan, inventory_sku_map=mapping)
    assert await apply_cutover(org_id, package, {}, plan, inventory_sku_map=mapping) == booked
    async with pg_factory.begin() as session:
        await service.post(session, org_id, PostingInput(
            source="synthetic-native-stock", source_version=1, operation="manual", document_date=query.posting_date,
            operation_date=query.posting_date, posting_date=query.posting_date, policy_id=policy_id,
            rule_version="manual-v1", explanation="Synthetic operating lot after cutover", lines=[
                {"account": "41", "side": "debit", "amount": "12.34", "quantity": "3",
                 "dimensions": {"warehouse": "W", "sku": "NATIVE-SKU", "lot": "L"}},
                {"account": "84", "side": "credit", "amount": "12.34"},
            ],
        ), "tester")
    if mapping is None:
        async with pg_factory.begin() as session:
            with pytest.raises(service.AccountingError, match="without warehouse, SKU or lot"):
                await inventory_cost.available_lots(session, org_id, query)
        return
    with pytest.raises(service.AccountingError, match="изменилась карта товаров"):
        await apply_cutover(org_id, package, {}, plan)

    day = query.posting_date
    document = InventoryIssueDocument(
        source="synthetic-native-issue", source_version=1, document_date=day, operation_date=day, posting_date=day,
        policy_id=policy_id, account="41", warehouse="W", sku="NATIVE-SKU", quantity="1", lot="L",
        expense_account="90.04.1", explanation="Synthetic issue after cutover", **identities,
    )
    async with pg_factory.begin() as session:
        assert (await inventory_cost.available_lots(session, org_id, query))["lots"] == [
            {"lot": "L", "book_quantity": "3.000000", "book_value_byn": "12.34", "selectable": True, "reason": None},
        ]
        with pytest.raises(service.AccountingError, match="without warehouse, SKU or lot"):
            await inventory_cost.available_lots(session, org_id, query.model_copy(update={"sku": "HISTORY-SKU"}))
        cost, posting = await inventory_issues.prepare(
            session, org_id, document, source_allocations=True, require_current_inventory=True,
        )
        assert cost["issue_cost_byn"] == "4.11" and cost["source_allocation_version"] == 1
        issued = await inventory_issues.confirm(
            session, org_id, document, cost["basis_digest"], service.digest(posting), "tester", source_allocations=True,
            require_current_inventory=True,
        )
        issued_id = issued.id
    async with pg_factory.begin() as session:
        snapshot = (await session.scalars(select(Audit.detail).where(
            Audit.organization_id == org_id, Audit.action == onec_inventory_scope.ACTION,
        ))).one()["snapshot"]
        assert len(snapshot["lines"]) == 16
        remaining, = (await inventory_cost.available_lots(session, org_id, query))["lots"]
        assert (remaining["book_quantity"], remaining["book_value_byn"]) == ("2.000000", "8.23")
        (await session.get(Sku, operation_id)).is_active = False
    async with pg_factory.begin() as session:
        repeated = await inventory_issues.confirm(
            session, org_id, document, cost["basis_digest"], service.digest(posting), "tester", source_allocations=True,
            require_current_inventory=True,
        )
        assert repeated.id == issued_id


@pytest.mark.parametrize("case", ("no-vat", "missing-evidence", "historical-evidence", "historical-vat-return",
                                   "historical-input-vat-purchase",
                                   "bank-cashflow", "historical-customer-refund", "historical-supplier-payment",
                                   "historical-fx", "department-map", "opening-receipt-mismatch",
                                   "monthly-control-mismatch"))
async def test_historical_quarter_closes_without_reposting_and_reads_saved_report(issuance_pg, case, monkeypatch):  # noqa: F811
    api, factory = issuance_pg
    start = date(2026, 7, 1)
    unp = "123456789"
    api.headers["X-User"] = "historical-reviewer"
    async with factory.begin() as session:
        org = Organization(name="Rehearsal", unp=unp)
        session.add_all((org, User(username="historical-reviewer", full_name="Rehearsal reviewer", role="director")))
        await session.flush()
        org_id = org.id
        session.add(AccessGrant(organization_id=org_id, subject="historical-reviewer", role="chief"))
        session.add(Policy(
            organization_id=org_id, effective_from=start, reference="Rehearsal", inventory_method="specific",
            allocation_basis="direct_cost", depreciation_method="straight_line", normative_reference="Fixture",
            normative_verified=True, approved_by="historical-reviewer",
        ))
        for code, category in (("41", "asset"), ("90.04.1", "expense"), ("84", "equity"),
                               ("18", "asset"), ("90.02", "expense"), ("68.02.1", "liability"),
                               ("51", "asset"), ("62.01", "asset")):
            session.add(Account(
                organization_id=org_id, code=code, valid_from=start, title=code, category=category, cash=False,
                currency_tracking=False, quantity_tracking=False,
                required_dimensions=["department"] if case == "department-map" and code == "41" else [],
                normative_ref="Fixture",
            ))
        if case == "historical-input-vat-purchase":
            session.add(Account(
                organization_id=org_id, code="60", valid_from=start, title="Supplier payables",
                category="liability", cash=False, currency_tracking=False, quantity_tracking=False,
                required_dimensions=[], normative_ref="Fixture",
            ))
        if case == "historical-supplier-payment":
            session.add(Account(
                organization_id=org_id, code="76.09", valid_from=start, title="Supplier settlements",
                category="asset", cash=False, currency_tracking=False, quantity_tracking=False,
                required_dimensions=[], normative_ref="Fixture",
            ))
        if case == "historical-fx":
            session.add(Currency(code="USD", title="Fixture USD"))
            session.add(Account(
                organization_id=org_id, code="52", valid_from=start, title="Foreign bank", category="asset",
                cash=True, currency_tracking=True, quantity_tracking=False, required_dimensions=[],
                normative_ref="Fixture",
            ))
    package = _quarter_source(unp, historical_vat=case in {"historical-evidence", "missing-evidence",
                                                           "historical-vat-return"},
                              historical_vat_return=case == "historical-vat-return",
                              historical_input_vat_purchase=case == "historical-input-vat-purchase",
                              historical_cash=case == "bank-cashflow",
                              historical_cash_refund=case == "historical-customer-refund",
                              historical_supplier_payment=case == "historical-supplier-payment")
    if case == "historical-input-vat-purchase":
        book = package["book"]["source"]
        normalized_side = book["ledger"][0]["sides"]["Dr"]
        input_vat_ref = str(uuid4())
        input_vat = {**normalized_side, "account": "18", "accountRef": input_vat_ref}
        supplier = {**normalized_side, "account": "60", "accountRef": "source-supplier"}
        deductible_vat = {**normalized_side, "account": "68.02.1", "accountRef": "source-vat-payable"}
        book["accountMetaByRef"]["source-supplier"] = {
            "Ref_Key": "source-supplier", "Code": "60", "OffBalance": False,
        }
        book["accountMetaByRef"].pop("source-input-vat")
        book["accountMetaByRef"][input_vat_ref] = {
            "Ref_Key": input_vat_ref, "Code": "18", "OffBalance": False,
        }
        for position in package["opening"]["positions"]:
            if position["accountCode"] == "18":
                position["accountRef"] = input_vat_ref
        purchase_type = "Document_ПоступлениеТоваровУслуг"
        deduction_type = "Document_ФормированиеЗаписейКнигиПокупок"
        purchase_ref, deduction_ref = str(uuid4()), str(uuid4())
        purchase_postings = [
            {"recorderType": purchase_type, "recorder": purchase_ref, "line": 1,
             "period": "2026-07-27T00:00:00", "bynCents": 1000,
             "sides": {"Dr": book["ledger"][0]["sides"]["Dr"], "Cr": supplier}},
            {"recorderType": purchase_type, "recorder": purchase_ref, "line": 2,
             "period": "2026-07-27T00:00:00", "bynCents": 200,
             "sides": {"Dr": input_vat, "Cr": supplier}},
        ]
        deduction_posting = {"recorderType": deduction_type, "recorder": deduction_ref, "line": 1,
                             "period": "2026-07-29T00:00:00", "bynCents": 200,
                             "sides": {"Dr": deductible_vat, "Cr": input_vat}}
        book["ledger"].extend(purchase_postings)
        book["ledger"].append(deduction_posting)
        for month, closing in package["closing"]["months"].items():
            closing["closingWithAllSourceMovementsCents"]["41"] += 1000
            closing["closingWithoutCurrentMonthResultTransferCents"]["41"] += 1000
        for control in book["monthDrCr"]:
            if control[0] == "2026-07":
                control[3] += 1400
        purchase_posting = purchase_postings[0]
        source_vat = _purchase_vat_register(purchase_posting, deduction_posting, input_vat_ref)
    currencies = {}
    if case == "historical-fx":
        currency_ref = str(uuid4())
        currencies[currency_ref] = "USD"
        positions = package["opening"]["positions"]
        positions.append({
            **positions[0], "accountCode": "52", "accountRef": "source-foreign-bank",
            "amountBynCents": 300, "foreignAmountCents": 100, "currencyRef": currency_ref,
        })
        positions[1]["amountBynCents"] -= 300
    if case == "department-map":
        department_ref = str(uuid4())
        package["opening"]["positions"][0]["departmentRef"] = department_ref
        for posting in package["book"]["source"]["ledger"]:
            posting["sides"]["Dr"]["departmentRef"] = department_ref
    digest = checksum(package)
    department_map = None
    if case == "department-map":
        department_map = {"source_digest": digest, "organization_unp": unp,
                          "departments": {department_ref: "Учебное подразделение"}}
    async with factory.begin() as session:
        source = await onec_ledger_intake.admit(session, org_id, package, digest)
        key = source["receipt_id"]
        with pytest.raises(service.AccountingError, match="проведите"):
            await onec_ledger_close.finalize(session, org_id, "2026-Q3", key, digest)
        booked = await onec_ledger_replay.book_source(
            session, org_id, key, digest, currencies, department_map=department_map,
        )
        if case == "historical-fx":
            assert "blocker" in await closing_review(session, org_id, "2026-07")

    if case in {"opening-receipt-mismatch", "monthly-control-mismatch"}:
        if case == "opening-receipt-mismatch":
            read_opening_receipt = opening_import.read_receipt

            async def mismatched_opening_receipt(session, receipt_org_id, receipt_id):
                result = await read_opening_receipt(session, receipt_org_id, receipt_id)
                if receipt_org_id == org_id and receipt_id == booked["opening_receipt_id"]:
                    assert result is not None
                    return {**result, "source_digest": "0" * 64}
                return result

            monkeypatch.setattr(opening_import, "read_receipt", mismatched_opening_receipt)
        else:
            read_report = onec_ledger_close.reports.report

            async def mismatched_opening_movements(session, report_org_id, start_date, end_date, **kwargs):
                result = deepcopy(await read_report(session, report_org_id, start_date, end_date, **kwargs))
                if report_org_id == org_id and start_date == date(2026, 7, 1):
                    inventory_opening = next(
                        row for row in result["opening_movements"] if row["account"] == "41"
                    )
                    inventory_opening["amount"] = str(Decimal(inventory_opening["amount"]) + Decimal("0.01"))
                return result

            monkeypatch.setattr(onec_ledger_close.reports, "report", mismatched_opening_movements)

        async def close_state():
            async with factory() as session:
                entries = tuple((await session.execute(select(
                    Entry.id, Entry.source, Entry.operation, Entry.posting_date, Entry.digest, Entry.opening,
                ).where(Entry.organization_id == org_id).order_by(Entry.id))).all())
                lines = tuple((await session.execute(select(
                    Line.id, Line.entry_id, Line.account_code, Line.side, Line.amount, Line.dimensions,
                ).join(Entry, Entry.id == Line.entry_id).where(
                    Entry.organization_id == org_id,
                ).order_by(Line.id))).all())
                periods = tuple((await session.execute(select(
                    Period.month, Period.closed, Period.closed_generation, Period.generation, Period.evidence,
                ).where(Period.organization_id == org_id).order_by(Period.month))).all())
                close_receipts = await session.scalar(select(func.count(Audit.id)).where(
                    Audit.organization_id == org_id, Audit.action == onec_ledger_close.ACTION,
                ))
                opening_receipt = await session.get(OpeningImportReceipt, booked["opening_receipt_id"])
                return entries, lines, periods, close_receipts, (
                    opening_receipt.source_digest, opening_receipt.digest, opening_receipt.snapshot,
                )

        before_failed_close = await close_state()
        if case == "opening-receipt-mismatch":
            message = "Начальные остатки не подтверждены квитанцией ERP по исходному пакету"
        else:
            message = "В ERP не подтверждены контрольное сальдо или операции 1С за 2026-07"
        with pytest.raises(service.AccountingError, match=message):
            async with factory.begin() as session:
                await onec_ledger_close.finalize(session, org_id, "2026-Q3", key, digest)
        assert await close_state() == before_failed_close
        assert before_failed_close[3] == 0
        assert all(not row[1] and row[2] is None for row in before_failed_close[2])
        assert len(before_failed_close[0]) > 0 and len(before_failed_close[1]) > 0
        return

    if case == "missing-evidence":
        with pytest.raises(service.AccountingError, match=r"output_vat_register \(1\), непроведённых"):
            async with factory.begin() as session:
                await onec_ledger_close.finalize(session, org_id, "2026-Q3", key, digest)
        async with factory() as session:
            assert not await session.scalar(select(Audit.id).where(Audit.action == onec_ledger_close.ACTION))
            assert not await session.scalar(select(Period.id).where(Period.organization_id == org_id, Period.closed))
        return

    if case in {"historical-evidence", "historical-vat-return"}:
        sale_posting = next(row for row in package["book"]["source"]["ledger"]
                            if row["recorderType"] == "Document_sale")
        source_vat = _sales_register(sale_posting)
    if case == "historical-evidence":
        sale = source_vat["registers"]["registers"]["sales"]["rows"][0]
        sale["НДС"] = "2.00"
        with pytest.raises(service.AccountingError, match="не прошли сверку"):
            async with factory.begin() as session:
                await onec_vat_rehearsal.register(session, org_id, "2026-Q3", key, digest, source_vat)
        sale["НДС"] = "1.00"
        async with factory.begin() as session:
            vat_receipt = await onec_vat_rehearsal.register(session, org_id, "2026-Q3", key, digest, source_vat)

    if case == "historical-input-vat-purchase":
        async with factory.begin() as session:
            vat_receipt = await onec_vat_rehearsal.register(session, org_id, "2026-Q3", key, digest, source_vat)
            entries_after_registration = await session.scalar(select(func.count(Entry.id)).where(
                Entry.organization_id == org_id,
            ))
        assert vat_receipt["signed_cents"] == {"input_accrual": 200, "input_distribution": 200}
        assert vat_receipt["ledger_lines"] == {"input_accrual": 1, "input_distribution": 1}
        assert vat_receipt["purchase_events"] == 1

    if case == "historical-vat-return":
        return_posting = next(row for row in package["book"]["source"]["ledger"]
                              if row["recorderType"] == RETURN_TYPE)
        return_guid = return_posting["recorder"]
        sale_guid = sale_posting["recorder"]
        return_day = return_posting["period"][:10]
        sale_day = sale_posting["period"][:10]
        direct = source_vat["returns"]["directOData"]
        direct["returns"] = [{"ref": return_guid, "date": return_day}]
        direct["invoices"] = [{"ref": sale_guid, "date": sale_day, "posted": True,
                               "electronic": True, "sourceReturns": [str(uuid4())]}]
        with pytest.raises(service.AccountingError):
            async with factory.begin() as session:
                await onec_vat_rehearsal.register(session, org_id, "2026-Q3", key, digest, source_vat)
        async with factory() as session:
            assert await session.scalar(select(func.count(Audit.id)).where(
                Audit.organization_id == org_id, Audit.action == onec_vat_rehearsal.ACTION,
            )) == 0
        direct["invoices"][0]["sourceReturns"] = [return_guid]
        async with factory.begin() as session:
            vat_receipt = await onec_vat_rehearsal.register(session, org_id, "2026-Q3", key, digest, source_vat)
        assert vat_receipt["signed_cents"] == {"output_accrual": 100, "output_return": -100}
        assert vat_receipt["ledger_lines"] == {"output_accrual": 1, "output_return": 1}

    cash = None
    bank_transactions_before = None
    if case == "bank-cashflow":
        cash = _cash_register(package["book"]["source"]["ledger"][-1])
        cash["control"]["cashLegs"][0]["bynCents"] = 200
        with pytest.raises(service.AccountingError, match="Сверка денежных счетов"):
            async with factory.begin() as session:
                await onec_ledger_close.finalize(session, org_id, "2026-Q3", key, digest, historical_cash=cash)
        cash["control"]["cashLegs"][0]["bynCents"] = 100
    if case == "historical-customer-refund":
        cash = _cash_register(package["book"]["source"]["ledger"][-1], customer_refund=True)
        async with factory() as session:
            entries_before = await session.scalar(select(func.count(Entry.id)).where(Entry.organization_id == org_id))
            bank_transactions_before = await session.scalar(text("SELECT count(*) FROM finance.bank_transaction"))
        changed_primary = deepcopy(cash)
        changed_primary["primary"]["documents"][0]["ref"] = str(uuid4())
        with pytest.raises(service.AccountingError, match="Сверка денежных счетов 1С не пройдена"):
            async with factory.begin() as session:
                await onec_ledger_close.finalize(
                    session, org_id, "2026-Q3", key, digest, historical_cash=changed_primary,
                )
        async with factory() as session:
            assert await session.scalar(select(func.count(Audit.id)).where(
                Audit.organization_id == org_id, Audit.action == onec_ledger_close.ACTION,
            )) == 0
            assert not await session.scalar(select(Period.id).where(
                Period.organization_id == org_id, Period.closed,
            ))
            assert await session.scalar(select(func.count(Entry.id)).where(
                Entry.organization_id == org_id,
            )) == entries_before
            assert await session.scalar(text("SELECT count(*) FROM finance.bank_transaction")) == bank_transactions_before
    if case == "historical-supplier-payment":
        cash = _cash_register(package["book"]["source"]["ledger"][-1], supplier_payment=True)
        async with factory() as session:
            bank_transactions_before = await session.scalar(text("SELECT count(*) FROM finance.bank_transaction"))

    async with factory.begin() as session:
        closed = await onec_ledger_close.finalize(session, org_id, "2026-Q3", key, digest, historical_cash=cash)
    first = await api.get(closed["report_path"])
    assert first.status_code == 200 and first.json()["report"]["status"] == "closed_periods"
    assert first.headers["Cache-Control"] == "private, no-store"
    expected_inventory_close = 2600 if case == "historical-input-vat-purchase" else 1600
    assert first.json()["months"][-1]["closing_balances_cents"] == {"41": expected_inventory_close}
    saved_report = first.json()["report"]
    assert saved_report["statutory_certified"] is False
    assert saved_report["balance"]["difference"] == "0.00"
    assert {row["period_bucket"] for row in saved_report["balance_movements"]} == {"opening", "movement"}
    assert all(row["entry_id"] > 0 and row["line_id"] > 0 for row in saved_report["balance_movements"])
    if case == "department-map":
        inventory = [row for row in saved_report["balance_movements"] if row["account"] == "41"]
        assert len(inventory) == 16
        assert sum(row["period_bucket"] == "opening" for row in inventory) == 1
        assert all(row["dimensions"]["department"] == "Учебное подразделение" for row in inventory)
        assert all(row["dimensions"]["onec_department"] == department_ref for row in inventory)
        assert all("department" not in row["dimensions"]
                   for row in saved_report["balance_movements"] if row["account"] != "41")
        async with factory.begin() as session:
            replay = await onec_ledger_replay.book_source(
                session, org_id, key, digest, currencies, department_map=department_map,
            )
        assert replay == booked
    if case == "historical-evidence":
        assert first.json()["report"]["historical_vat"] == vat_receipt
        assert vat_receipt["signed_cents"] == {"output_accrual": 100}
    if case == "historical-input-vat-purchase":
        assert first.json()["report"]["historical_vat"] == vat_receipt
        path = closed["report_path"] + "/sources"
        for group, recorder_type, recorder, account, side in (
            ("input_accrual", purchase_type, purchase_ref, "18", "debit"),
            ("input_distribution", deduction_type, deduction_ref, "18", "credit"),
        ):
            sources = await api.get(path, params={
                "kind": "vat", "group": group, "digest": closed["digest"], "limit": 10,
            })
            assert sources.status_code == 200 and sources.headers["Cache-Control"] == "private, no-store"
            assert sources.json()["total"] == 1
            row, = sources.json()["rows"]
            assert (row["group"], row["cents"], row["date"], row["direction"],
                    row["recorder_type"], row["recorder"]) == (
                group, 200, "2026-07-27" if group == "input_accrual" else "2026-07-29",
                "Dr" if group == "input_accrual" else "Cr", recorder_type, recorder,
            )
            posting = await api.get(f"/accounting/organizations/{org_id}/entries/{row['entry_id']}")
            assert posting.status_code == 200 and posting.json()["source"] == row["posting_source"]
            line, = [line for line in posting.json()["lines"] if line["id"] == row["line_id"]]
            assert (line["account_code"], line["side"], line["amount"]) == (
                account, side, "2.00",
            )
        async with factory() as session:
            [saved_vat_audit] = (await session.scalars(select(Audit).where(
                Audit.organization_id == org_id, Audit.action == onec_vat_rehearsal.ACTION,
            ))).all()
        [purchase_event] = saved_vat_audit.detail["snapshot"]["purchase_events"]
        assert (purchase_event["recorder_type"], purchase_event["recorder"]) == (purchase_type, purchase_ref)
        assert {name: len(rows) for name, rows in purchase_event["evidence"].items()} == {
            "purchases": 1, "deductions": 1, "presented": 1,
        }
        assert all(
            row["СчетФактура"] == purchase_ref and row["СчетФактура_Type"] == "StandardODATA." + purchase_type
            and row["НДС"] == "2.00"
            for rows in purchase_event["evidence"].values() for row in rows
        )
    if case == "historical-vat-return":
        assert first.json()["report"]["historical_vat"] == vat_receipt
        path = closed["report_path"] + "/sources"
        params = {"kind": "vat", "group": "output_return", "digest": closed["digest"], "limit": 10}
        sources = await api.get(path, params=params)
        assert sources.status_code == 200 and sources.headers["Cache-Control"] == "private, no-store"
        assert sources.json()["total"] == 1
        row, = sources.json()["rows"]
        assert (row["group"], row["cents"], row["date"], row["direction"],
                row["recorder_type"], row["recorder"]) == (
            "output_return", -100, return_day, "Dr", RETURN_TYPE, return_guid,
        )
        assert row["entry_id"] > 0 and row["line_id"] > 0
        expected_source = onec_ledger_replay.entry_source(RETURN_TYPE, UUID(return_guid), return_day)
        assert row["posting_source"] == expected_source
        posting = await api.get(f"/accounting/organizations/{org_id}/entries/{row['entry_id']}")
        assert posting.status_code == 200 and posting.json()["source"] == expected_source
        registered_line, = [line for line in posting.json()["lines"] if line["id"] == row["line_id"]]
        assert (registered_line["account_code"], registered_line["side"], registered_line["amount"]) == (
            "90.02", "credit", "1.00",
        )
        assert {(line["account_code"], line["side"], line["amount"])
                for line in posting.json()["lines"]} == {
            ("90.02", "credit", "1.00"), ("68.02.1", "debit", "1.00"),
        }
    if case == "bank-cashflow":
        cashflow = first.json()["report"]["historical_cashflow"]
        assert cashflow["opening_cents"] == 0 and cashflow["closing_cents"] == 100
        assert cashflow["activities"]["operating"] == {
            "lines": 1, "net_cents": 100, "inflow_cents": 100, "outflow_cents": 0,
        }
        assert len(cashflow["details"]) == 1 and cashflow["details"][0]["line_id"] > 0
    if case == "historical-customer-refund":
        cashflow = first.json()["report"]["historical_cashflow"]
        assert cashflow["opening_cents"] == 100 and cashflow["closing_cents"] == 0
        assert cashflow["activities"]["operating"] == {
            "lines": 1, "net_cents": -100, "inflow_cents": 0, "outflow_cents": 100,
        }
        detail, = cashflow["details"]
        assert (detail["date"], detail["account"], detail["other_account"], detail["direction"],
                detail["cents"], detail["evidence"], detail["source_operation"]) == (
            "2026-08-26", "51", "62.01", "Cr", 100, "source_bank_document", "ВозвратОплатыКлиенту",
        )
    if case == "historical-supplier-payment":
        cashflow = first.json()["report"]["historical_cashflow"]
        assert cashflow["opening_cents"] == 100 and cashflow["closing_cents"] == 0
        assert cashflow["activities"]["operating"] == {
            "lines": 1, "net_cents": -100, "inflow_cents": 0, "outflow_cents": 100,
        }
        detail, = cashflow["details"]
        assert (detail["date"], detail["account"], detail["other_account"], detail["direction"],
                detail["cents"], detail["evidence"], detail["source_operation"]) == (
            "2026-08-26", "51", "76.09", "Cr", 100, "source_bank_document", "ОплатаПоставщику",
        )
        assert detail["entry_id"] > 0 and detail["line_id"] > 0
    if case in {"historical-evidence", "bank-cashflow"}:
        kind, group = ("vat", "output_accrual") if case == "historical-evidence" else ("cashflow", "operating")
        path = closed["report_path"] + "/sources"
        params = {"kind": kind, "group": group, "digest": closed["digest"], "limit": 1}
        query = {"digest": closed["digest"]}
        sources = await api.get(path, params=params)
        assert sources.status_code == 200 and sources.headers["Cache-Control"] == "private, no-store"
        assert sources.json()["total"] == 1
        row, = sources.json()["rows"]
        document_url = f"{path}/{kind}/{row['line_id']}/document"
        assert row["group"] == group and row["cents"] == 100
        assert row["has_archived_document"] is False
        posting = await api.get(f"/accounting/organizations/{org_id}/entries/{row['entry_id']}")
        assert posting.status_code == 200 and row["posting_source"] == posting.json()["source"]
        assert row["line_id"] in {line["id"] for line in posting.json()["lines"]}
        assert (await api.get(path, params={**params, "page": 2})).json() == {"total": 1, "rows": []}
        assert (await api.get(path, params={**params, "group": "other"})).json() == {"total": 0, "rows": []}
        assert (await api.get(path, params={**params, "digest": "0" * 64})).status_code == 409
        assert (await api.get(path.replace("2026-Q3", "2026-Q4"), params=params)).status_code == 404
        assert (await api.get(path, params=params, headers={"X-User": "unrelated-user"})).status_code in {401, 403}
        org_ref = str(uuid4())
        entity, guid = row["recorder_type"], row["recorder"]
        header = {"Ref_Key": guid, "DataVersion": "cutover-v1", "Date": f"{row['date']}T00:00:00",
                  "Posted": True, "DeletionMark": False, "Организация_Key": org_ref}

        first_revision = _held_revision(entity, {**header, "Number": "Archived document", "PrivateField": "never expose"})
        latest_header = {
            **header, "DataVersion": "current-v2",
            "Posted": case != "historical-evidence", "DeletionMark": case == "bank-cashflow",
        }
        archive_scope = {"actor": "historical-reviewer", "entity_scopes": {entity: BOUND},
                         "organization_sha256": sha256(org_ref.encode()).hexdigest(),
                         "period_start": datetime(2026, 7, 1), "period_end": datetime(2026, 10, 1)}
        evidence = {"organization_ref": org_ref, "book_digest": digest,
                    "headers": {"source": {"sets": {entity: {"rows": [header]}}}}}

        async with factory.begin() as session:
            session.add(SyncLink(entity_type="organization", entity_id=org_id, system="1c", external_ref=org_ref,
                                 origin="1c", direction="in", state="synced"))
            await session.flush()
            await session.run_sync(lambda sync: stage_documents(sync, "cutover-archive", [first_revision], **archive_scope))
            updated = _held_revision(entity, {**latest_header, "Number": "Changed after cutover"})
            await session.run_sync(lambda sync: stage_documents(sync, "cutover-archive", [updated], **archive_scope,
                                   expected_previous={(entity, guid): first_revision["source_sha256"]}))

        monkeypatch.setenv("ONEC_REPORT_COPY_DB_URL", factory.kw["bind"].url.render_as_string(hide_password=False))
        invalid_evidence = {**evidence, "headers": {"source": {"sets": {entity: {"rows": [latest_header]}}}}}
        invalid = await verify_target(
            org_id, "2026-Q3", closed["receipt_id"], closed["digest"], invalid_evidence, record=True,
        )
        assert invalid["summary"] == {kind: {"source_not_posted": 1}}
        assert not invalid["complete"] and not invalid["bindings"]
        assert (await api.get(document_url, params=query)).status_code == 404
        after_rejection = await api.get(closed["report_path"])
        assert after_rejection.status_code == 200 and after_rejection.json() == first.json()
        scope = expected_scope((1, 0), (1, 0))
        short = await verify_target(
            org_id, "2026-Q3", closed["receipt_id"], closed["digest"], evidence,
            record=True, expected_summary=scope,
        )
        assert short["summary"] == {kind: {"matched": 1}}
        assert short["expected_summary"] == scope and not short["scope_matches"] and not short["complete"]
        async with factory() as session:
            assert not await session.scalar(select(Audit.id).where(Audit.action == onec_report_documents.ACTION))

        async def record():
            async with factory.begin() as session:
                return await onec_report_documents.record_document_revisions(
                    session, org_id, "2026-Q3", closed["receipt_id"], closed["digest"], evidence,
                )

        found, repeated = await asyncio.gather(record(), record())
        assert found == repeated and found["complete"] and found["summary"] == {kind: {"matched": 1}}
        assert short["proof_digest"] == checksum(found)
        binding, = found["bindings"]
        assert binding["entry_id"] == row["entry_id"] and binding["line_id"] == row["line_id"]
        assert binding["edition"] == {"namespace": "cutover-archive", "revision_no": 1,
                                      "source_sha256": first_revision["source_sha256"], "data_version": "cutover-v1"}
        async with factory.begin() as session:
            with pytest.raises(service.AccountingError, match="другому пакету"):
                await onec_report_documents.verify_document_revisions(
                    session, org_id, "2026-Q3", closed["receipt_id"], closed["digest"], {**evidence, "book_digest": "0" * 64},
                )
            with pytest.raises(service.AccountingError, match="другому пакету"):
                await onec_report_documents.record_document_revisions(
                    session, org_id, "2026-Q3", closed["receipt_id"], closed["digest"], {**evidence, "book_digest": "0" * 64},
                )
            await session.run_sync(lambda sync: stage_documents(sync, "second-archive", [first_revision], **archive_scope))
            ambiguous = await onec_report_documents.verify_document_revisions(
                session, org_id, "2026-Q3", closed["receipt_id"], closed["digest"], evidence,
            )
            assert not ambiguous["complete"] and ambiguous["summary"] == {kind: {"ambiguous_edition": 1}}
            assert not ambiguous["bindings"]
            assert await onec_report_documents.record_document_revisions(
                session, org_id, "2026-Q3", closed["receipt_id"], closed["digest"], evidence,
            ) == found
            assert await session.scalar(select(func.count(Audit.id)).where(
                Audit.organization_id == org_id, Audit.action == onec_report_documents.ACTION,
            )) == 1
            session.add(User(username="historical-observer", full_name="Report observer", role="director"))
            session.add(AccessGrant(organization_id=org_id, subject="historical-observer", role="reader"))
        frozen_lines = await api.get(path, params=params)
        assert frozen_lines.json()["rows"][0]["has_archived_document"] is True
        document = await api.get(document_url, params=query)
        assert document.status_code == 200 and document.headers["Cache-Control"] == "private, no-store"
        assert document.json()["number"] == "Archived document" and document.json()["revision"] == 1
        assert document.json()["source_sha256"] == first_revision["source_sha256"]
        assert "PrivateField" not in document.text and "never expose" not in document.text
        assert (await api.get(document_url, params={"digest": "0" * 64})).status_code == 409
        assert (await api.get(f"{path}/{kind}/0/document", params=query)).status_code == 404
        assert (await api.get(document_url, params=query, headers={"X-User": "unrelated-user"})).status_code in {401, 403}
        assert (await api.get(document_url, params=query, headers={"X-User": "historical-observer"})).status_code == 403
        if case == "bank-cashflow":
            async with factory.begin() as session:
                session.add(User(username="historical-accountant", full_name="Synthetic accountant",
                                 role="accountant", status="active"))
                session.add(AccessGrant(organization_id=org_id, subject="historical-accountant", role="chief"))
            accountant_headers = {"X-User": "historical-accountant", "X-User-Roles": "accountant"}
            accountant_report = await api.get(closed["report_path"], headers=accountant_headers)
            assert accountant_report.status_code == 200
            assert accountant_report.json()["report"]["status"] == "closed_periods"
            accountant_sources = await api.get(path, params=params, headers=accountant_headers)
            assert accountant_sources.status_code == 200 and accountant_sources.json()["total"] == 1
            assert accountant_sources.json()["rows"][0]["has_archived_document"] is False
            denied_document = await api.get(document_url, params=query, headers=accountant_headers)
            assert denied_document.status_code == 403
    if case == "historical-customer-refund":
        path = closed["report_path"] + "/sources"
        params = {"kind": "cashflow", "group": "operating", "digest": closed["digest"], "limit": 10}
        sources = await api.get(path, params=params)
        assert sources.status_code == 200 and sources.headers["Cache-Control"] == "private, no-store"
        assert sources.json()["total"] == 1
        row, = sources.json()["rows"]
        assert (row["group"], row["cents"], row["date"], row["direction"], row["recorder_type"],
                row["recorder"], row["has_archived_document"]) == (
            "operating", 100, "2026-08-26", "Cr", "Document_СписаниеБезналичныхДенежныхСредств",
            package["book"]["source"]["ledger"][-1]["recorder"], False,
        )
        assert row["entry_id"] > 0 and row["line_id"] > 0
        expected_source = onec_ledger_replay.entry_source(
            row["recorder_type"], UUID(row["recorder"]), row["date"],
        )
        assert row["posting_source"] == expected_source
        posting = await api.get(f"/accounting/organizations/{org_id}/entries/{row['entry_id']}")
        assert posting.status_code == 200 and posting.json()["source"] == expected_source
        bank_line, = [line for line in posting.json()["lines"] if line["id"] == row["line_id"]]
        assert (bank_line["account_code"], bank_line["side"], bank_line["amount"]) == ("51", "credit", "1.00")
        assert {(line["account_code"], line["side"], line["amount"])
                for line in posting.json()["lines"]} == {
            ("51", "credit", "1.00"), ("62.01", "debit", "1.00"),
        }
    if case == "historical-supplier-payment":
        path = closed["report_path"] + "/sources"
        params = {"kind": "cashflow", "group": "operating", "digest": closed["digest"], "limit": 10}
        sources = await api.get(path, params=params)
        assert sources.status_code == 200 and sources.headers["Cache-Control"] == "private, no-store"
        assert sources.json()["total"] == 1
        row, = sources.json()["rows"]
        assert (row["group"], row["cents"], row["date"], row["direction"], row["recorder_type"],
                row["recorder"], row["has_archived_document"]) == (
            "operating", 100, "2026-08-26", "Cr", "Document_СписаниеБезналичныхДенежныхСредств",
            package["book"]["source"]["ledger"][-1]["recorder"], False,
        )
        expected_source = onec_ledger_replay.entry_source(row["recorder_type"], UUID(row["recorder"]), row["date"])
        assert row["posting_source"] == expected_source
        posting = await api.get(f"/accounting/organizations/{org_id}/entries/{row['entry_id']}")
        assert posting.status_code == 200 and posting.json()["source"] == expected_source
        bank_line, = [line for line in posting.json()["lines"] if line["id"] == row["line_id"]]
        assert (bank_line["account_code"], bank_line["side"], bank_line["amount"]) == ("51", "credit", "1.00")
        assert {(line["account_code"], line["side"], line["amount"])
                for line in posting.json()["lines"]} == {
            ("51", "credit", "1.00"), ("76.09", "debit", "1.00"),
        }
    missing = await api.get(closed["report_path"].replace("2026-Q3", "2026-Q4"))
    assert missing.status_code == 404
    if case == "bank-cashflow":
        revised_cash = deepcopy(cash)
        revised_cash["directory"]["articles"][0]["name"] = "Оплата заказа клиента"
        with pytest.raises(service.AccountingError, match="другому пакету движения денег 1С"):
            async with factory.begin() as session:
                await onec_ledger_close.finalize(session, org_id, "2026-Q3", key, digest, historical_cash=revised_cash)
    async with factory.begin() as session:
        assert await onec_ledger_close.finalize(session, org_id, "2026-Q3", key, digest, historical_cash=cash) == closed
        assert await session.scalar(select(func.count(Entry.id)).where(Entry.organization_id == org_id)) == booked["entries"] + 1
        periods = (await session.scalars(select(Period).where(Period.organization_id == org_id))).all()
        assert len(periods) == 3 and all(period.closed and period.closed_generation == period.generation for period in periods)
        with pytest.raises(service.AccountingError, match="новая сверка"):
            await onec_ledger_close.require_reopening_supported(session, org_id, "2026-08")
        if case in {"historical-evidence", "historical-vat-return", "historical-input-vat-purchase"}:
            assert await onec_vat_rehearsal.register(session, org_id, "2026-Q3", key, digest, source_vat) == vat_receipt
            assert await session.scalar(select(func.count(Audit.id)).where(
                Audit.organization_id == org_id, Audit.action == onec_vat_rehearsal.ACTION,
            )) == 1
        if case == "historical-input-vat-purchase":
            assert await session.scalar(select(func.count(Entry.id)).where(
                Entry.organization_id == org_id,
            )) == entries_after_registration
        if case == "historical-vat-return":
            assert await session.scalar(select(func.count(Audit.id)).where(
                Audit.organization_id == org_id, Audit.action == onec_ledger_close.ACTION,
            )) == 1
        if case in {"historical-customer-refund", "historical-supplier-payment"}:
            assert await session.scalar(select(func.count(Audit.id)).where(
                Audit.organization_id == org_id, Audit.action == onec_ledger_close.ACTION,
            )) == 1
            assert await session.scalar(text("SELECT count(*) FROM finance.bank_transaction")) == bank_transactions_before
    assert (await api.get(closed["report_path"])).json() == first.json()
