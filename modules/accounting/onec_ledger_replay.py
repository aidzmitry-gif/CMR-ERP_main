"""Book original 1C journal rows in the marked PostgreSQL rehearsal."""

import json
import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import HTTPException
from sqlalchemy import and_, func, select, text

from modules.accounting import onec_inventory_scope, onec_ledger_intake, opening_import, service
from modules.accounting.closing_commands import checksum
from modules.accounting.financial_closing import canonical
from modules.accounting.models import Account, Audit, Entry, Line, Period, Policy
from modules.accounting.onec_ledger_source import EMPTY_REF, source_register
from modules.accounting.schemas import OPENING_RECORDED_VALUATION, ImportInput

OPERATION = "onec_ledger_replay"
PREFIX = "1c:ledger:"
RULE = "onec-ledger-replay-v1:"
ACTION = "onec_ledger_source_booked"
SIDES = {"Dr": "debit", "Cr": "credit"}
OPPOSITE = {"debit": "credit", "credit": "debit"}


def _department_names(payload, digest, department_map):
    if department_map is None:
        return {}
    if (not isinstance(department_map, dict)
            or set(department_map) != {"source_digest", "organization_unp", "departments"}
            or department_map["source_digest"] != digest
            or department_map["organization_unp"] != payload["opening"]["organizationUNP"]):
        raise service.AccountingError("Карта подразделений относится к другому пакету или юрлицу 1С.")
    departments = department_map["departments"]
    refs = {row["departmentRef"] for row in payload["opening"]["positions"]}
    refs.update(side["departmentRef"] for row in payload["book"]["source"]["ledger"]
                for side in row["sides"].values() if side is not None)
    refs.difference_update({None, "", EMPTY_REF})
    if not isinstance(departments, dict) or not departments or any(
        ref not in refs or not isinstance(name, str) or not 1 <= len(name) <= 200
        or name != name.strip() or not name.isprintable()
        for ref, name in departments.items()
    ):
        raise service.AccountingError("Карта подразделений содержит ссылку вне пакета или недопустимое значение ERP.")
    return dict(departments)


def _dimensions(row, departments=None):
    refs = {name: row[key] for name, key in (
        ("onec_currency", "currencyRef"), ("onec_department", "departmentRef"),
        ("onec_activity", "activityRef"), ("onec_account", "accountRef"),
    ) if row[key] and row[key] != EMPTY_REF}
    if departments and (department := departments.get(refs.get("onec_department"))):
        refs["department"] = department
    aliases = {"Catalog_Номенклатура": "sku", "Catalog_Склады": "warehouse"}
    for index, (kind, label, value) in enumerate(row["dimensions"], 1):
        if kind is not None and kind != EMPTY_REF:
            refs[f"onec_analytic_{index}"] = canonical([kind, label, value])
        if label in aliases and value and value != EMPTY_REF:
            refs[aliases[label]] = value
    return refs


def _opening_command(opening, policy_id, currencies, departments=None):
    cutover = opening["cutover"]
    source_digest = checksum(opening)
    lines, totals = [], Counter()
    for row in opening["positions"]:
        cents, nominal, quantity = (row[key] for key in ("amountBynCents", "foreignAmountCents", "quantityMilliunits"))
        polarity = {value > 0 for value in (cents, nominal, quantity) if value}
        if len(polarity) > 1:
            raise service.AccountingError("Стороны суммы, валютного номинала и количества в остатках 1С различаются.")
        side = "debit" if (cents or nominal or quantity) >= 0 else "credit"
        line = {"account": row["accountCode"], "side": side, "amount": Decimal(abs(cents)).scaleb(-2),
                "dimensions": _dimensions(row, departments)}
        if nominal:
            currency = currencies.get(row["currencyRef"], "")
            if not re.fullmatch(r"[A-Z]{3}", currency) or currency == "BYN":
                raise service.AccountingError("Для начальных валютных остатков 1С нет подтверждённого соответствия.")
            line.update(currency=currency, original_amount=Decimal(abs(nominal)).scaleb(-2),
                        rate_source=OPENING_RECORDED_VALUATION)
        if quantity:
            line["quantity"] = Decimal(abs(quantity)).scaleb(-3)
        lines.append(line)
        totals[row["scope"], side] += abs(cents)

    entry = {
        "source": f"1c:opening:{cutover}", "source_version": 1, "operation": "opening",
        "document_date": cutover, "operation_date": cutover, "posting_date": cutover, "policy_id": policy_id,
        "rule_version": "onec-opening-replay-v1", "explanation": "Начальные остатки по сверенной книге 1С",
        "opening": True, "lines": lines,
    }
    return ImportInput(
        batch="1С · начальные остатки", request_key=uuid5(NAMESPACE_URL, entry["source"] + ":" + source_digest),
        protocol_version="opening-balance-v2", source_system="1c:ledger", source_digest=source_digest,
        cutover_date=cutover, evidence="Сверенная книга 1С и контрольные остатки на дату перехода",
        expected_entry_count=1, expected_line_count=len(lines), entries=[entry],
        expected_debit_byn=Decimal(totals["balance", "debit"]).scaleb(-2),
        expected_credit_byn=Decimal(totals["balance", "credit"]).scaleb(-2),
        expected_off_balance_debit_byn=Decimal(totals["offBalance", "debit"]).scaleb(-2),
        expected_off_balance_credit_byn=Decimal(totals["offBalance", "credit"]).scaleb(-2),
    )


def _decimal(value, scale):
    if value is None:
        return None
    result = Decimal(value)
    if not result.is_finite() or result != result.quantize(Decimal(1).scaleb(-scale)):
        raise service.AccountingError("Точность исходного числа 1С превышает точность регистра ERP.")
    return result


def _line_fields(row, direction, side, currencies, departments):
    native_side = SIDES[direction]
    cents = row["bynCents"]
    factor = -1 if cents < 0 else 1
    nominal = _decimal(side["foreignAmount"], 2)
    quantity = _decimal(side["quantity"], 6)
    currency = "BYN" if nominal is None else currencies.get(side["currencyRef"], "")
    if not re.fullmatch(r"[A-Z]{3}", currency) or (nominal is not None and currency == "BYN"):
        raise service.AccountingError("Для валютного номинала 1С отсутствует подтверждённое соответствие валюты.")
    return {
        "account_code": side["account"],
        "side": native_side if factor == 1 else OPPOSITE[native_side],
        "amount": Decimal(abs(cents)).scaleb(-2),
        "quantity": quantity * factor if quantity is not None else None,
        "currency": currency,
        "original_amount": nominal * factor if nominal is not None else None,
        "rate_source": "onec-ledger-v1:recorded-value" if nominal is not None else None,
        "dimensions": _dimensions(side, departments),
    }


def _plan(book, currencies, departments=None):
    indexed, _ = source_register(book)
    for (kind, recorder), numbered in sorted(indexed.items()):
        by_day = defaultdict(list)
        for number, row in sorted(numbered.items()):
            day = date.fromisoformat(row["period"][:10])
            by_day[day].extend(
                (number, direction, _line_fields(row, direction, row["sides"][direction], currencies, departments))
                for direction in SIDES if row["sides"][direction] is not None
            )
        for day, expected in sorted(by_day.items()):
            yield entry_source(kind, recorder, day.isoformat()), day, expected


def _recorder_prefix(kind, recorder):
    return f"{PREFIX}{checksum(kind)[:16]}:{recorder}:"


def entry_source(kind, recorder, day):
    return f"{_recorder_prefix(kind, recorder)}{day}"


async def historical_recorder_entry(session, org_id, kind, recorder):
    return await session.scalar(select(Entry.id).where(
        Entry.organization_id == org_id, Entry.operation == OPERATION,
        Entry.opening.is_(False), Entry.source.startswith(_recorder_prefix(kind, recorder), autoescape=True),
    ).limit(1))


async def guard_native_purchase(session, org_id, source):
    """Block fresh posting of a receipt whose immutable origin is already in the book."""
    prefix = "procurement:receipt:"
    if not isinstance(source, str) or not source.startswith(prefix) or not source[len(prefix):].isdigit():
        return
    from modules.accounting.onec_purchase_import import (
        STAGED_PURCHASE_PREFIX,
        purchase_source_key,
        staged_purchase_key,
    )
    from modules.integrations.purchase_source import ENTITY
    from modules.procurement.receipt_documents import ReceiptDocument, ReceiptRevision

    original = (await session.execute(select(
        ReceiptDocument.source_key, ReceiptRevision.document["explanation"].as_string(),
    ).join(ReceiptRevision, and_(ReceiptRevision.receipt_id == ReceiptDocument.id, ReceiptRevision.version == 1))
      .where(ReceiptDocument.organization_id == org_id, ReceiptDocument.id == int(source[len(prefix):])))).one_or_none()
    if original is None:
        return
    key, explanation = original
    if key.startswith(STAGED_PURCHASE_PREFIX):
        try:
            if not isinstance(explanation, str) or not explanation.startswith("1C staged "):
                raise ValueError
            facts = json.loads(explanation.removeprefix("1C staged "))
            ref, namespace = facts["guid"], facts["namespace"]
            recorder = UUID(ref)
            if (not recorder.int or facts["entity"] != ENTITY or facts["organization_id"] != org_id
                    or not isinstance(namespace, str) or key not in {
                        staged_purchase_key(ENTITY, ref, namespace), staged_purchase_key(ENTITY, ref.upper(), namespace),
                    }):
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise HTTPException(409, "Не подтверждён исходный идентификатор поступления из 1С.") from exc
    else:
        label = f"Импорт из 1С {ENTITY}; Ref_Key="
        if not key.startswith("onec:purchase:") or not isinstance(explanation, str) or not explanation.startswith(label):
            return
        ref = explanation.removeprefix(label)
        if key != purchase_source_key(ENTITY, ref):
            return
        try:
            recorder = UUID(ref)
        except ValueError:
            return
    if await historical_recorder_entry(session, org_id, ENTITY, recorder) is not None:
        raise HTTPException(409, "Поступление уже отражено в исторической книге 1С. Повторное проведение заблокировано.")


async def guard_native_expense(session, org_id, source):
    """Block fresh posting of an exchange expense already present in the book."""
    prefix = "procurement:additional-expense:"
    if not isinstance(source, str) or not source.startswith(prefix) or not source[len(prefix):].isdigit():
        return
    from modules.integrations.purchase_source import ENTITY, SERVICE_EXPENSE_ENTITY
    from modules.procurement.additional_expenses import (
        ONEC_PURCHASE_EXPENSE_PREFIX,
        ONEC_SERVICES_EXPENSE_PREFIX,
        AdditionalExpenseDocument,
    )

    key = await session.scalar(select(AdditionalExpenseDocument.source_key).where(
        AdditionalExpenseDocument.organization_id == org_id,
        AdditionalExpenseDocument.id == int(source[len(prefix):]),
    ))
    if key is None:
        return
    kind, separator, identity = key.partition(":")
    entity = {
        ONEC_PURCHASE_EXPENSE_PREFIX: ENTITY,
        ONEC_SERVICES_EXPENSE_PREFIX: SERVICE_EXPENSE_ENTITY,
    }.get(kind + separator)
    if entity is None:
        return
    base_digest, _, ref = identity.partition(":")
    try:
        recorder = UUID(ref)
        if not recorder.int or re.fullmatch(r"[a-f0-9]{64}", base_digest) is None:
            raise ValueError
    except ValueError as exc:
        raise HTTPException(409, "Не подтверждён исходный идентификатор акта из 1С.") from exc
    if await historical_recorder_entry(session, org_id, entity, recorder) is not None:
        raise HTTPException(409, "Акт уже отражён в исторической книге 1С. Повторное проведение заблокировано.")


async def _receipt_for(session, org_id, receipt_id):
    return (await session.scalars(select(Audit).where(
        Audit.organization_id == org_id, Audit.actor == onec_ledger_intake.ACTOR, Audit.action == ACTION,
        Audit.detail["receipt_id"].as_integer() == receipt_id,
    ))).one_or_none()


async def booked_source(session, org_id, receipt_id, digest):
    booked = await _receipt_for(session, org_id, receipt_id)
    if booked is None or booked.detail["source_digest"] != digest:
        raise service.AccountingError("Сначала проведите сверенную книгу 1С.")
    return booked.detail


async def _prepare_entries(session, org_id, payload, cutover, digest, currencies, departments):
    book = payload["book"]["source"]
    accounts = defaultdict(list)
    for account in await session.scalars(select(Account).where(
        Account.organization_id == org_id,
    ).order_by(Account.valid_from.desc())):
        accounts[account.code].append(account)
    policies = (await session.scalars(select(Policy).where(
        Policy.organization_id == org_id,
    ).order_by(Policy.effective_from.desc()))).all()
    initial = next((policy for policy in policies if policy.effective_from <= cutover), None)
    if initial is None or not initial.normative_verified:
        raise service.AccountingError("В книге репетиции отсутствует применимая подтверждённая учётная политика.")

    pending = []
    account_blockers = set()
    missing_analytics = None
    for source, day, fields in _plan(book, currencies, departments):
        policy = next((policy for policy in policies if policy.effective_from <= day), None)
        if policy is None or not policy.normative_verified:
            raise service.AccountingError("В книге репетиции отсутствует применимая подтверждённая учётная политика.")
        lines = []
        for _, _, item in fields:
            account = next((row for row in accounts[item["account_code"]] if row.valid_from <= day), None)
            source_account = book["accountMetaByRef"][item["dimensions"]["onec_account"]]
            if account is None:
                account_blockers.add((item["account_code"], "missing"))
                continue
            if (account.category == "off_balance") != source_account["OffBalance"]:
                account_blockers.add((item["account_code"], "off_balance_mismatch"))
                continue
            available = set(item["dimensions"])
            missing = set(account.required_dimensions) - available
            if missing:
                if missing_analytics is None:
                    missing_analytics = service.MissingPostingAnalytics(account, missing, available)
                continue
            lines.append({**item, "account_id": account.id, "account_title": account.title,
                          "category": account.category, "cash": account.cash})
        entry = Entry(organization_id=org_id, source=source, source_version=1, operation=OPERATION,
                      document_date=day, operation_date=day, posting_date=day, policy_id=policy.id,
                      rule_version=RULE + digest, explanation="1С · исторические записи по регистратору",
                      opening=False, digest=checksum([source, day.isoformat(), digest]), actor=onec_ledger_intake.ACTOR)
        pending.append((entry, lines))

    if account_blockers:
        return None, None, [
            {"account_code": code, "reason": reason} for code, reason in sorted(account_blockers)
        ]
    if missing_analytics is not None:
        raise missing_analytics
    return _opening_command(payload["opening"], initial.id, currencies, departments), pending, []


async def _prepare_destination(session, org, payload, cutover, through, digest, currencies, departments, inventory_map):
    org_id = org.id
    posted, historical = (await session.execute(select(
        func.count(), func.count().filter(Entry.operation == OPERATION),
    ).where(Entry.organization_id == org_id, Entry.posting_date >= cutover, Entry.opening.is_(False)))).one()
    closed_months = list(await session.scalars(select(Period.month).where(
        Period.organization_id == org_id, Period.month >= cutover.strftime("%Y-%m"), Period.closed.is_(True),
    ).order_by(Period.month)))
    result = {
        "organization_id": org_id, "cutover": cutover.isoformat(), "through": through.isoformat(),
        "source_digest": digest, "posted_since_cutover": posted, "historical_posted_since_cutover": historical,
        "closed_months": closed_months,
    }
    blockers = []
    if posted:
        blockers.append("existing_postings")
    if closed_months:
        blockers.append("closed_periods")
    if blockers:
        return {**result, "status": "blocked", "blockers": blockers}, None

    opening, pending, account_blockers = await _prepare_entries(
        session, org_id, payload, cutover, digest, currencies, departments,
    )
    if account_blockers:
        return {**result, "status": "blocked", "blockers": ["historical_chart_accounts"],
                "account_blockers": account_blockers}, None

    opening_review = await opening_import.preview(session, org_id, opening)
    opening_id = opening_review.get("receipt_id")
    if opening_id is not None:
        confirmed_opening = await opening_import.read_receipt(session, org_id, opening_id)
        if confirmed_opening is None or confirmed_opening["digest"] != opening_review["digest"]:
            raise service.AccountingError("Квитанция начальных остатков не совпадает с проводкой.")
    destination = (await session.execute(text("""
        SELECT current_database(), oid, host(inet_server_addr()), inet_server_port()
        FROM pg_database WHERE datname=current_database()
    """))).one()
    chart = {line["account_id"]: [line["account_code"], line["account_title"], line["category"], line["cash"]]
             for _, lines in pending for line in lines}
    plan = {"version": 1, "destination": list(destination), "organization_id": org.id,
            "organization_generation": org.generation, "source_digest": digest,
            "currencies": currencies, "opening_command": opening_review["command_digest"],
            "opening_receipt": opening_id,
            "entry_policies": [entry.policy_id for entry, _ in pending], "account_snapshots": chart}
    if departments:
        plan["departments"] = departments
    if inventory_map is not None:
        plan["inventory_skus"] = inventory_map
    result.update(status="compatible", blockers=[], plan_sha256=checksum(plan),
                  opening_rows=opening_review["control_totals"]["line_count"],
                  opening_already_confirmed=opening_review.get("already_confirmed", False),
                  source_entries=len(pending), source_lines=sum(len(lines) for _, lines in pending))
    return result, (opening, pending)


async def preview_destination(session, org_id, payload, digest, currencies, *, department_map=None,
                              inventory_sku_map=None, include_opening_command=False):
    """Check compatibility with a new historical import on a stable read-only snapshot."""
    if session.get_bind().dialect.name != "postgresql" or not session.info.get("accounting_read_only_snapshot"):
        raise service.AccountingError("Для проверки книги требуется снимок PostgreSQL только для чтения.")
    org = await service.lock_organization(session, org_id)
    payload, cutover, through, _ = onec_ledger_intake.verified_payload(payload, digest, org.unp)
    departments = _department_names(payload, digest, department_map)
    inventory_map = await onec_inventory_scope.validate_map(session, payload, digest, inventory_sku_map)
    result, prepared = await _prepare_destination(session, org, payload, cutover, through, digest, currencies,
                                                  departments, inventory_map)
    if include_opening_command and prepared is not None:
        result["opening_command"] = prepared[0].model_dump(mode="json")
    return {**result, "read_only": True}


async def book_cutover(session, org_id, payload, digest, currencies, expected_plan, *, department_map=None,
                       inventory_sku_map=None):
    """Post a reviewed cutover under the operator's PostgreSQL account in one transaction."""
    if session.get_bind().dialect.name != "postgresql" or not re.fullmatch(r"[0-9a-f]{64}", expected_plan):
        raise service.AccountingError("Нужна точная контрольная сумма проверенного плана переноса PostgreSQL.")
    org = await service.lock_organization(session, org_id)
    payload, cutover, through, summary = onec_ledger_intake.verified_payload(payload, digest, org.unp)
    departments = _department_names(payload, digest, department_map)
    existing = await onec_ledger_intake._admission_for_period(session, org_id, cutover, through)
    if existing is not None:
        if existing.detail.get("cutover_plan_sha256") != expected_plan or existing.detail["digest"] != digest:
            raise service.AccountingError("Для этого периода уже зарегистрирован другой перенос 1С.")
        await onec_ledger_intake.read_booked_source(session, org_id, existing.id, digest)
        booked = await booked_source(session, org_id, existing.id, digest)
        if booked["currencies"] != currencies:
            raise service.AccountingError("В повторе переноса изменилось соответствие валют.")
        if booked.get("departments", {}) != departments:
            raise service.AccountingError("В повторе переноса изменилась карта подразделений 1С.")
        saved = booked.get("inventory_skus")
        expected_map = None if saved is None else {
            "source_digest": digest, "organization_unp": org.unp,
            "namespace": saved["namespace"], "sku_ids": saved["sku_ids"],
        }
        if checksum(expected_map) != checksum(inventory_sku_map):
            raise service.AccountingError("В повторе переноса изменилась карта товаров 1С.")
        return booked["result"]

    inventory_map = await onec_inventory_scope.validate_map(
        session, payload, digest, inventory_sku_map, for_posting=True,
    )
    preview, prepared = await _prepare_destination(session, org, payload, cutover, through, digest, currencies,
                                                    departments, inventory_map)
    if prepared is None or preview["plan_sha256"] != expected_plan:
        raise service.AccountingError("Состояние книги изменилось. Нужна повторная проверка плана переноса.")
    if not preview["opening_already_confirmed"]:
        raise service.AccountingError("Сначала примите начальные остатки штатным импортом.")
    receipt = await onec_ledger_intake._record_admission(
        session, org_id, payload, cutover, through, summary, digest, cutover_plan=expected_plan,
    )
    result = await _post_prepared(session, org, receipt, digest, currencies, prepared, departments, inventory_map)
    actor = await session.scalar(text("SELECT current_user"))
    service.audit(session, org_id, actor, onec_ledger_intake.CUTOVER_BOOKED_ACTION, {
        "plan_sha256": expected_plan, "source_digest": digest, "receipt_id": receipt["receipt_id"],
    })
    await session.flush()
    return result


async def book_source(session, org_id, receipt_id, digest, currencies, *, department_map=None):
    receipt, payload = await onec_ledger_intake.read_source(session, org_id, receipt_id, digest)
    org = await service.lock_organization(session, org_id)
    departments = _department_names(payload, digest, department_map)
    previous = await _receipt_for(session, org_id, receipt_id)
    if previous is not None:
        if previous.detail["source_digest"] != digest or previous.detail["currencies"] != currencies:
            raise service.AccountingError("Повтор переноса книги 1С содержит другие исходные данные.")
        if previous.detail.get("departments", {}) != departments:
            raise service.AccountingError("В повторе переноса изменилась карта подразделений 1С.")
        return previous.detail["result"]
    cutover = date.fromisoformat(receipt["cutover"])
    await service.require_open_posting_period(session, org_id, cutover)
    if await session.scalar(select(Entry.id).where(
        Entry.organization_id == org_id, Entry.posting_date >= cutover, Entry.opening.is_(False),
    ).limit(1)) is not None:
        raise service.AccountingError("Для репетиции требуется книга без операций с даты переноса.")
    opening, pending, account_blockers = await _prepare_entries(
        session, org_id, payload, cutover, digest, currencies, departments,
    )
    if account_blockers:
        account_code = account_blockers[0]["account_code"]
        raise service.AccountingError(f"В книге репетиции отсутствует исходный счёт {account_code}.")
    return await _post_prepared(session, org, receipt, digest, currencies, (opening, pending), departments)


async def _post_prepared(session, org, receipt, digest, currencies, prepared, departments, inventory_map=None):
    org_id = org.id
    receipt_id = receipt["receipt_id"]
    command, pending = prepared
    opening = await opening_import.confirm(session, org_id, command, onec_ledger_intake.ACTOR)
    session.add_all(entry for entry, _ in pending)
    await session.flush()
    session.add_all(Line(entry_id=entry.id, **item) for entry, lines in pending for item in lines)
    for month in receipt["review"]["months"]:
        await service.period_for(session, org_id, month)
    for period in await session.scalars(select(Period).where(
        Period.organization_id == org_id, Period.month >= receipt["cutover"][:7],
    )):
        period.generation += 1
        period.evidence = {}
    org.generation += 1
    result = {"receipt_id": receipt_id, "digest": digest, "opening_receipt_id": opening["receipt_id"],
              "opening_lines": opening["control_totals"]["line_count"], "entries": len(pending),
              "lines": sum(len(lines) for _, lines in pending)}
    detail = {
        "receipt_id": receipt_id, "source_digest": digest, "currencies": dict(currencies), "result": result,
    }
    if departments:
        detail["departments"] = departments
    if inventory_map is not None:
        detail["inventory_skus"] = inventory_map
        await onec_inventory_scope.record_scope(
            session, org_id, receipt_id, digest, inventory_map,
            [*opening["entry_ids"], *(entry.id for entry, _ in pending)],
        )
    service.audit(session, org_id, onec_ledger_intake.ACTOR, ACTION, detail)
    await session.flush()
    return result


async def verified_lines(session, org_id, rows, through):
    grouped = defaultdict(dict)
    for entry, line in rows:
        if entry.operation == OPERATION:
            grouped[entry.rule_version].setdefault(entry.source, (entry, []))[1].append(line)
    if not grouped:
        return {}
    records = (await session.scalars(select(Audit).where(
        Audit.organization_id == org_id, Audit.actor == onec_ledger_intake.ACTOR, Audit.action == ACTION,
    ))).all()
    proofs = {RULE + row.detail["source_digest"]: row.detail for row in records}
    if not grouped.keys() <= proofs.keys() or len(proofs) != len(records):
        raise service.AccountingError("Историческим проводкам 1С не соответствует подтверждённая загрузка.")
    result = {}
    for rule, entries in grouped.items():
        proof = proofs[rule]
        _, payload = await onec_ledger_intake.read_booked_source(
            session, org_id, proof["receipt_id"], proof["source_digest"],
        )
        for source, day, expected in _plan(payload["book"]["source"], proof["currencies"], proof.get("departments")):
            if day > through:
                continue
            if source not in entries:
                raise service.AccountingError("В книге ERP отсутствует часть исторических проводок 1С.")
            entry, lines = entries.pop(source)
            if (day != entry.posting_date or len(lines) != len(expected)
                    or entry.digest != checksum([source, day.isoformat(), proof["source_digest"]])):
                raise service.AccountingError("Состав исторической проводки ERP отличается от 1С.")
            for line, (number, direction, fields) in zip(sorted(lines, key=lambda value: value.id), expected, strict=True):
                if any(getattr(line, key) != value for key, value in fields.items()):
                    raise service.AccountingError("Строка исторической проводки ERP отличается от 1С.")
                native_side = SIDES[direction]
                factor = -1 if native_side != line.side else 1
                result[line.id] = (native_side, line.amount * factor, number,
                                   (line.original_amount or Decimal(0)) * factor, (line.quantity or Decimal(0)) * factor)
        if entries:
            raise service.AccountingError("В книге ERP есть лишняя историческая проводка.")
    return result


async def verified_control_postings(session, org_id, through, source_digest):
    rows = (await session.execute(select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id, Entry.operation == OPERATION, Entry.posting_date <= through,
    ).order_by(Entry.id, Line.id))).all()
    verified = await verified_lines(session, org_id, rows, through)
    return [(entry, line, verified[line.id]) for entry, line in rows if entry.rule_version == RULE + source_digest]


def bind_control_references(postings, claims):
    """Resolve source posting references to the original, already verified ERP lines."""
    target = {}
    for entry, line, (direction, amount, number, _, _) in postings:
        key = (entry.source, number, direction, line.account_code, line.dimensions["onec_account"], int(amount * 100))
        if key in target:
            raise service.AccountingError("Неоднозначная строка книги ERP для регистра 1С.")
        target[key] = (entry.id, line.id)
    used = set()
    for kind, recorder, line in claims:
        key = (entry_source(kind, UUID(recorder), line["date"]), line["number"], SIDES[line["direction"]],
               line["account"], line["account_ref"], line["cents"])
        binding = target.get(key)
        if binding is None or binding[1] in used:
            raise service.AccountingError("Связь регистра 1С со строкой книги ERP не подтверждена.")
        line["entry_id"], line["line_id"] = binding
        used.add(binding[1])


async def bind_control_lines(session, org_id, through, source_digest, claims):
    postings = await verified_control_postings(session, org_id, through, source_digest)
    bind_control_references(postings, claims)
