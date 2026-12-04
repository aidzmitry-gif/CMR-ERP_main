"""Prepare and post a dated BYN inventory expense reversal."""

import json
from collections import defaultdict
from decimal import Decimal
from itertools import batched
from uuid import uuid5

from sqlalchemy import select, text, tuple_
from sqlalchemy.exc import DBAPIError

from modules.accounting import input_vat_register, service
from modules.accounting.closing_commands import actual_posting, checksum
from modules.accounting.models import Entry, InputVatRegisterEntry, InventorySaleReceipt, Line
from modules.accounting.period_expense_reversal import ReversalInput
from modules.accounting.schemas import PostingInput
from modules.accounting.supplier_expense_calendar import today


def _adjustment(kind, source, amount):
    return {
        "kind": kind,
        "source_entry_id": source.entry_id,
        "source_line_id": source.id,
        "account": source.account_code,
        "dimensions": source.dimensions,
        "credit_byn": format(amount, ".2f"),
    }


async def reversal_basis(session, org, entry, package, position, *, split_basis=None):
    """Build an explanation from a verified package and its dated position."""
    calculation = package["preview"]["calculation"]
    if calculation["document"].get("expense_scope") not in (None, "itemized_inventory") or package["output_revisions"]:
        raise service.AccountingError("Расчёт сторно доступен для допрасходов по товарам без выпуска продукции.")
    if position.get("ordered_receipt_returns"):
        return await _ordered_freight_basis(session, org, entry, position)
    split_sales = [row for row in position["sale_lots"] if "shipment_receipt_id" in row]
    if split_sales and split_basis is None:
        raise service.AccountingError("Для сторно требуется сверить подписанные суммы по всем статьям выдачи.")
    sales = [row for row in position["sale_lots"] if "shipment_receipt_id" not in row and Decimal(row["amount_byn"])]
    sale_ids = {row["entry_id"] for row in sales}
    stock_ids = {row["source_line_id"] for row in position["remaining"]}
    ledger = (await session.scalars(select(Line).join(Entry).where(
        Entry.organization_id == org,
        (Line.entry_id.in_(sale_ids | {entry.id})) | (Line.id.in_(stock_ids)),
    ).order_by(Line.entry_id, Line.id))).all()
    by_id = {line.id: line for line in ledger}
    by_entry = defaultdict(list)
    for line in ledger:
        by_entry[line.entry_id].append(line)
    stock = []
    for remaining in position["remaining"]:
        line = by_id.get(remaining["source_line_id"])
        amount = Decimal(remaining["amount_byn"])
        if (line is None or line.entry_id != remaining["source_entry_id"] or line.side != "debit"
                or line.account_code != remaining["account"] or line.account_code.split(".")[0] not in {"10", "41"}
                or any(line.dimensions[key] != remaining[key] for key in ("warehouse", "sku", "lot"))
                or not amount or (amount < 0 and not split_sales)):
            raise service.AccountingError("Не подтверждена бухгалтерская строка остатка партии.")
        stock.append({
            **_adjustment("inventory", line, amount),
            "acquisition_entry_id": remaining.get("acquisition_entry_id", line.entry_id),
            "acquisition_line_id": remaining.get("acquisition_line_id", line.id),
        })

    sold = []
    for sale in sales:
        lines = by_entry[sale["entry_id"]]
        cost = await _sale_cost_line(session, sale, lines)
        sold.append({
            **_adjustment("sold", cost, Decimal(sale["amount_byn"])),
            "acquisition_entry_id": sale.get("acquisition_entry_id", sale["source_entry_id"]),
            "acquisition_line_id": sale.get("acquisition_line_id", sale["source_line_id"]),
            **({"inventory_source_entry_id": sale["source_entry_id"], "inventory_source_line_id": sale["source_line_id"]}
               if "acquisition_line_id" in sale else {}),
            "shipment_credit_line_id": sale.get("shipment_credit_line_id"),
        })

    original = by_entry[entry.id]
    count = len(package["command"]["accounts"]["excluded_costs"])
    excluded = original[-count-1:-1] if count else []
    if not original or original[-1].side != "credit" or original[-1].account_code.split(".")[0] != "60":
        raise service.AccountingError("Не подтверждена исходная сумма поставщика.")
    adjustments = stock + sold
    for line in excluded:
        root = line.account_code.split(".")[0]
        if line.side != "debit" or root not in {"18", "44", "90", "91"}:
            raise service.AccountingError("Не подтверждена строка НДС или расхода периода.")
        adjustments.append(_adjustment("vat" if root == "18" else "period", line, line.amount))
    supplier = original[-1]
    total = sum(Decimal(line["credit_byn"]) for line in adjustments)
    if split_sales:
        signed_lines = split_basis.adjustments(split_sales)
        total += sum(Decimal(row["amount_byn"]) * (1 if row["side"] == "credit" else -1) for row in signed_lines)
        for row in adjustments:
            amount = Decimal(row.pop("credit_byn"))
            row.update(side="credit" if amount > 0 else "debit", amount_byn=format(abs(amount), ".2f"))
        adjustments.extend(signed_lines)
    if total != supplier.amount:
        raise service.AccountingError("Суммы для сторно не сходятся с исходной суммой поставщика.")
    return {
        "as_of": position["as_of"],
        "expense_entry_id": entry.id,
        "original_supplier_byn": format(supplier.amount, ".2f"),
        "supplier_line_id": supplier.id,
        "lines": adjustments,
        "confirmation_available": False,
        **({"posting_blocked_reason": "Для проведения нужна независимая сверка статей в PostgreSQL."}
           if split_sales else {}),
    }


async def _sale_cost_line(session, sale, lines):
    if "shipment_credit_line_id" in sale:
        for debit, credit in zip(lines, lines[1:]):
            if (credit.id == sale["shipment_credit_line_id"] and credit.side == "credit"
                    and credit.account_code == sale["account"] and credit.dimensions == sale["dimensions"]
                    and credit.quantity == Decimal(sale["quantity"]) and debit.amount == credit.amount
                    and debit.side == "debit" and debit.account_code.split(".")[:2] == ["90", "4"]):
                return debit
    else:
        receipt = await session.get(InventorySaleReceipt, sale["entry_id"])
        if receipt is not None:
            matches = [line for line in lines if line.side == "debit"
                       and line.account_code == receipt.command["expense_account"]
                       and line.dimensions == receipt.command["expense_dimensions"]]
            if len(matches) == 1:
                return matches[0]
    raise service.AccountingError("Не подтверждена строка себестоимости исходной продажи.")


async def schema_ready(session):
    return session.get_bind().dialect.name == "postgresql" and await session.scalar(text(
        "SELECT to_regclass('accounting.pool_expense_reversal') IS NOT NULL"))


async def period_expense_origin_lines(session, org_id, entry_ids):
    """Resolve only the period-expense portions of verified mixed-act reversals."""
    if not entry_ids or not await schema_ready(session):
        return {}
    originals = {}
    for batch in batched(sorted(entry_ids), 400):
        parameters = {"org": org_id, "entries": list(batch)}
        await session.execute(text("""
            SELECT accounting.verify_pool_expense_reversal(entry_id)
            FROM accounting.pool_expense_reversal
            WHERE organization_id=:org AND entry_id=ANY(CAST(:entries AS integer[]))
        """), parameters)
        traced = (await session.execute(text("""
            WITH numbered AS (
                SELECT id, entry_id, row_number() OVER (PARTITION BY entry_id ORDER BY id) AS ordinal
                FROM accounting.line WHERE entry_id=ANY(CAST(:entries AS integer[]))
            )
            SELECT n.id, (part.item->>'source_line_id')::integer
            FROM accounting.pool_expense_reversal r
            CROSS JOIN LATERAL jsonb_array_elements(r.basis->'lines') WITH ORDINALITY part(item, ordinal)
            JOIN numbered n ON n.entry_id=r.entry_id AND n.ordinal=part.ordinal
            JOIN accounting.line src ON src.id=(part.item->>'source_line_id')::integer
                AND src.entry_id=r.original_entry_id AND src.category='expense' AND src.side='debit'
            WHERE r.organization_id=:org AND r.entry_id=ANY(CAST(:entries AS integer[]))
              AND part.item->>'kind'='period'
        """), parameters)).all()
        by_id = {line.id: line for line in (await session.scalars(select(Line).where(
            Line.id.in_({source for _, source in traced})
        ))).all()} if traced else {}
        originals.update({reversal: by_id[source] for reversal, source in traced})
    return originals


async def original_entry_id(session, org, expense_id):
    if not await schema_ready(session):
        return None
    supports_legacy = await session.scalar(text(
        "SELECT to_regprocedure('accounting.legacy_fifo_expense_reversal_allowed(integer)') IS NOT NULL"
    ))
    legacy_scope = "OR accounting.legacy_fifo_expense_reversal_allowed(p.id)" if supports_legacy else ""
    return await session.scalar(text(f"""
        SELECT p.late_entry_id FROM accounting.late_pool_package p
        WHERE p.organization_id=:org AND (p.calculation->>'expense_id')::integer=:expense
        AND (p.calculation #>> '{{document,expense_scope}}'='itemized_inventory' {legacy_scope})
    """), {"org": org, "expense": expense_id})


async def _saved(session, org, *, original=None, key=None):
    condition = "original_entry_id=:value" if key is None else "request_key=CAST(:value AS uuid)"
    return (await session.execute(text(f"""
        SELECT * FROM accounting.pool_expense_reversal WHERE organization_id=:org AND {condition}
    """), {"org": org, "value": original if key is None else str(key)})).mappings().one_or_none()


async def result(session, saved):
    await session.execute(text("SELECT accounting.verify_pool_expense_reversal(:entry)"), {"entry": saved["entry_id"]})
    entry = await session.get(Entry, saved["entry_id"])
    posting = await actual_posting(session, entry)
    return {
        "expense_id": saved["basis"]["expense_id"], "original_entry_id": saved["original_entry_id"],
        "entry_id": entry.id, "principal": entry.actor, "request_key": str(saved["request_key"]),
        "basis_digest": saved["basis_digest"], "basis": saved["basis"], "command": saved["command"],
        "posting": posting.model_dump(mode="json"), "vat_links": saved["vat_links"], "posted": True,
    }


async def status(session, org, original):
    saved = await _saved(session, org, original=original)
    return await result(session, saved) if saved is not None else None


async def posted_as_of(session, org, original, on):
    if not await schema_ready(session):
        return None
    entry_id = await session.scalar(text("""
        SELECT e.id FROM accounting.pool_expense_reversal r JOIN accounting.entry e ON e.id=r.entry_id
        WHERE r.organization_id=:org AND r.original_entry_id=:original AND e.posting_date<=:on
    """), {"org": org, "original": original, "on": on})
    if entry_id is not None:
        await session.execute(text("SELECT accounting.verify_pool_expense_reversal(:entry)"), {"entry": entry_id})
    return entry_id


async def _supplier_debits(session, org, original, payable, command, basis):
    supports_payments = await session.scalar(text("""
        SELECT to_regprocedure('accounting.pool_expense_payment_basis(integer,integer,integer,integer,date)') IS NOT NULL
    """))
    if supports_payments:
        payments = await session.scalar(text("""
            SELECT accounting.pool_expense_payment_basis(:org,:original,:payable,NULL,:on)
        """), {"org": org, "original": original, "payable": payable.id, "on": command.posting_date})
        if issue := payments.get("error"):
            raise service.AccountingError(issue)
        basis["supplier_payments"] = payments
    else:
        has_settlements = await session.scalar(text("""
            SELECT EXISTS (
                SELECT 1 FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
                JOIN accounting.line payable ON payable.id=:payable
                WHERE e.organization_id=:org AND e.id<>:original AND l.account_code ~ '^60([.]|$)'
                  AND accounting.period_expense_reference(l.dimensions::jsonb,payable.dimensions::jsonb)
            )
        """), {"org": org, "original": original, "payable": payable.id})
        if has_settlements:
            raise service.AccountingError("Акт с оплатами требует расчёта требования к поставщику.")
        payments = {}

    paid = Decimal(payments.get("paid_byn", "0.00"))
    unpaid = payable.amount - paid
    claim = command.supplier_claim_account
    if paid and (claim is None or claim.split(".")[:2] != ["76", "3"]):
        raise service.AccountingError("Выберите действующий счёт требований к поставщикам 76.3.")
    if not paid and claim is not None:
        raise service.AccountingError("По акту без остатка оплаты требование к поставщику не возникает.")

    debits = [{"account": payable.account_code, "side": "debit", "amount": unpaid,
               "dimensions": payable.dimensions}] if unpaid else []
    if paid:
        dimensions = {key: payable.dimensions[key] for key in ("counterparty", "contract")}
        dimensions.update(settlement_document=f"{service.SUPPLIER_CLAIM_PREFIX}{original}",
                          supplier_claim_origin_id=str(original))
        debits.append({"account": claim, "side": "debit", "amount": paid, "dimensions": dimensions})
    return debits, service.PAID_POOL_EXPENSE_REVERSAL_RULE if supports_payments else service.POOL_EXPENSE_REVERSAL_RULE


async def _routed_freight_basis(session, org, entry, command):
    if command.posting_date > today():
        raise service.AccountingError("Для расчёта нужна дата не позднее сегодняшней.")
    lines = (await session.scalars(select(Line).where(Line.entry_id == entry.id).order_by(Line.id))).all()
    if not lines or lines[-1].side != "credit" or lines[-1].account_code.split(".")[0] != "60":
        raise service.AccountingError("Не подтверждена исходная сумма поставщика.")
    try:
        async with session.begin_nested():
            adjustments = await session.scalar(text("""
                SELECT accounting.monetary_freight_reversal_lines(:org,p.id,:cutoff,NULL)
                FROM accounting.late_pool_package p
                WHERE p.organization_id=:org AND p.late_entry_id=:expense
            """), {"org": org, "expense": entry.id, "cutoff": command.posting_date})
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "P0001":
            raise
        raise service.AccountingError(
            "Сторно доступно для последнего действующего расхода до следующего движения товара."
        ) from exc
    if not adjustments:
        raise service.AccountingError("Не подтверждены исходные строки стоимости для сторно.")
    payable = lines[-1]
    return {
        "method": "signed_fifo",
        "as_of": command.posting_date.isoformat(),
        "expense_entry_id": entry.id,
        "original_supplier_byn": format(payable.amount, ".2f"),
        "supplier_line_id": payable.id,
        "lines": adjustments,
    }


async def _ordered_freight_basis(session, org, entry, position):
    from modules.accounting.shipment_return_split import PHYSICAL_FREIGHT_RULE

    if not await session.scalar(text("""
        SELECT to_regprocedure('accounting.ordered_freight_reversal_facts(integer,integer,date,integer)') IS NOT NULL
    """)):
        raise service.AccountingError("Для сторно доставки после возврата нужно подтвердить доли по каждой приёмке.")
    try:
        async with session.begin_nested():
            basis = await session.scalar(text("""
                SELECT accounting.split_pool_reversal_basis(:org,:entry,CAST(:cutoff AS date),
                    greatest((SELECT max(id) FROM accounting.entry WHERE organization_id=:org),
                             (SELECT max(registration_token) FROM accounting.monetary_return_fifo_source))+1)
            """), {"org": org, "entry": entry.id, "cutoff": position["as_of"]})
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "P0001":
            raise
        message = getattr(getattr(exc.orig, "diag", None), "message_primary", None)
        if message == "Reverse the latest active ordered freight first":
            raise service.AccountingError("Сначала сторнируйте более поздний акт доставки по этой закупке.") from exc
        raise service.AccountingError("Расчёт сторно доставки по возвращённым партиям не сошёлся.") from exc
    return {**basis, "method": "signed_fifo", "return_allocation": PHYSICAL_FREIGHT_RULE,
            "as_of": position["as_of"], "expense_entry_id": entry.id, "confirmation_available": False}


async def _weighted_freight_basis(session, org, entry, on):
    if on < entry.posting_date or on > today():
        raise service.AccountingError("Укажите дату от проведения расхода до сегодняшнего дня.")
    if session.get_bind().dialect.name != "postgresql" or not await session.scalar(text("""
        SELECT to_regprocedure('accounting.weighted_freight_reversal_basis(integer,integer,date,integer)') IS NOT NULL
    """)):
        raise service.AccountingError("Сторно по средней стоимости требует подтверждённого расчёта в PostgreSQL.")
    try:
        async with session.begin_nested():
            return await session.scalar(text("""
                SELECT accounting.weighted_freight_reversal_basis(:org,:expense,:cutoff,NULL)
            """), {"org": org, "expense": entry.id, "cutoff": on})
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) not in {"P0001", "P0002", "P0003"}:
            raise
        message = getattr(getattr(exc.orig, "diag", None), "message_primary", None)
        if message == "Reverse the latest active weighted freight first":
            raise service.AccountingError("Сначала сторнируйте более поздний акт доставки по этому товару.") from exc
        raise service.AccountingError("Проводки по запасам, выдачам и возвратам не прошли сверку для сторно.") from exc


async def preview(session, org, original, command, procurement):
    from modules.accounting.late_pool_cost import load_package
    from modules.accounting.late_pool_position import position
    from modules.accounting.late_pool_split_basis import SplitReversalBasis

    organization = await service.lock_organization(session, org)
    if await _saved(session, org, original=original) is not None:
        raise service.AccountingError("Сторно этого акта уже проведено.")
    package = await load_package(session, org, original)
    calculation = package["preview"]["calculation"]
    destinations = calculation["destinations"]
    routed = any("return_origin_shipment_id" in row for row in destinations)
    weighted = calculation["inventory_method"] == "weighted_average"
    if routed:
        supports_routed = await session.scalar(text("""
            SELECT to_regprocedure('accounting.monetary_freight_reversal_supported(jsonb)') IS NOT NULL
        """))
        eligible = supports_routed and await session.scalar(text("""
            SELECT accounting.monetary_freight_reversal_supported(CAST(:calculation AS jsonb))
        """), {"calculation": json.dumps(calculation)})
        if not eligible:
            raise service.AccountingError("Для сторно этого расхода нужна проверка стоимости возвратной партии.")
    if command.document_reference == calculation["document"]["invoice_reference"]:
        raise service.AccountingError("Укажите отдельный номер документа сторно.")
    entry = await session.get(Entry, original)
    signed = weighted or routed or any(row["kind"] == "shipment_split" for row in destinations)
    if routed:
        basis = await _routed_freight_basis(session, org, entry, command)
    elif weighted:
        basis = await _weighted_freight_basis(session, org, entry, command.posting_date)
    else:
        split_basis = None
        if signed:
            if not await session.scalar(text(
                    "SELECT to_regprocedure('accounting.requires_signed_fifo_reversal(jsonb)') IS NOT NULL")):
                raise service.AccountingError("Для сторно требуется сверить подписанные суммы по всем статьям выдачи.")
            split_basis = SplitReversalBasis()
        current = await position(session, org, entry, package, command.posting_date, procurement,
                                 split_basis=split_basis)
        basis = await reversal_basis(session, org, entry, package, current, split_basis=split_basis)
        signed = signed or basis.get("method") == "signed_fifo"
    if signed and not weighted and not routed and "return_allocation" not in basis:
        basis.update(method="signed_fifo")
        basis.pop("posting_blocked_reason", None)
        try:
            async with session.begin_nested():
                await session.execute(text("""
                    SELECT accounting.validate_split_pool_reversal_basis(
                        :org,:expense,:cutoff,
                        (SELECT max(id)+1 FROM accounting.entry WHERE organization_id=:org),CAST(:basis AS jsonb))
                """), {"org": org, "expense": original, "cutoff": command.posting_date, "basis": json.dumps(basis)})
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) != "P0001":
                raise
            raise service.AccountingError("Подписанные суммы и источники расходов не прошли сверку журнала.") from exc
    payable = await session.get(Line, basis["supplier_line_id"])
    debits, rule = await _supplier_debits(session, org, original, payable, command, basis)
    scopes = {(pool["account"], pool["warehouse"], pool["sku"])
              for pool in calculation["pools"]}
    if not routed and scopes and await session.scalar(select(Line.id).join(Entry).where(
            Entry.organization_id == org, Entry.posting_date > command.posting_date,
            tuple_(Line.account_code, Line.dimensions["warehouse"].as_string(),
                   Line.dimensions["sku"].as_string()).in_(scopes)).limit(1)):
        raise service.AccountingError("Сторно должно учитывать последующие движения этих партий.")
    vat_lines = {row["source_line_id"] for row in basis["lines"] if row["kind"] == "vat"}
    if bool(command.vat) != bool(vat_lines):
        raise service.AccountingError("Укажите основание корректировки входного НДС по исходному акту.")
    registrations = dict((await session.execute(select(InputVatRegisterEntry.line_id, InputVatRegisterEntry.id).where(
        InputVatRegisterEntry.organization_id == org, InputVatRegisterEntry.entry_id == original,
        InputVatRegisterEntry.line_id.in_(vat_lines),
        InputVatRegisterEntry.finalizes_id.is_(None),
    ))).all())
    if registrations.keys() != vat_lines:
        raise service.AccountingError("Сначала классифицируйте исходные строки входного НДС.")
    basis.update(expense_id=package["expense_id"], generation=organization.generation,
                 original_vat={str(key): value for key, value in registrations.items()})
    posting = PostingInput(
        source=f"{service.POOL_EXPENSE_REVERSAL_PREFIX}{original}", source_version=1,
        operation=service.POOL_EXPENSE_REVERSAL, rule_version=rule,
        correction_of=original, posting_date=command.posting_date, operation_date=command.posting_date,
        document_date=command.posting_date, policy_id=command.policy_id, explanation=command.reason,
        lines=[{"account": row["account"], "side": row["side"] if signed else "credit",
                "amount": row["amount_byn"] if signed else row["credit_byn"],
                "dimensions": row["dimensions"]} for row in basis["lines"]]
              + debits,
    )
    accounts, _ = await service.validate_posting(session, org, posting, pool_expense_reversal=True)
    if command.supplier_claim_account is not None:
        claim = accounts[command.supplier_claim_account]
        if claim.category != "asset" or claim.cash or claim.currency_tracking or claim.quantity_tracking:
            raise service.AccountingError("Для требования нужен счёт активов в BYN без кассового и складского учёта.")
    basis["confirmation_available"] = True
    return basis, posting, checksum({"command": command.model_dump(mode="json"), "basis": basis,
                                     "posting": service.digest(posting)})


async def _register_vat(session, org, basis, entry, data, actor):
    if data.vat is None:
        return []
    new_lines = (await session.scalars(select(Line.id).where(Line.entry_id == entry.id).order_by(Line.id))).all()
    links = []
    for line_id, row in zip(new_lines[:len(basis["lines"])], basis["lines"], strict=True):
        if row["kind"] != "vat":
            continue
        old = basis["original_vat"][str(row["source_line_id"])]
        command = input_vat_register.InputVatRegisterInput(
            request_key=uuid5(data.request_key, f"vat:{old}"), entry_id=entry.id, line_id=line_id,
            expected_entry_digest=entry.digest, tax_period=entry.posting_date.strftime("%Y-%m"),
            invoice_reference=data.document_reference, deduction_status="not_eligible", **data.vat.model_dump())
        plan = await input_vat_register.prepare_register(session, org, command)
        new = await input_vat_register.confirm_register(session, org,
            input_vat_register.InputVatRegisterConfirmInput(**command.model_dump(), digest=plan["digest"]), actor)
        links.append({"original_register_id": old, "reversal_register_id": new.id})
    return links


async def confirm(session, org, original, data, actor, procurement, event_bus):
    await service.lock_organization(session, org)
    command = ReversalInput.model_validate(data.model_dump(include=set(ReversalInput.model_fields)))
    saved = await _saved(session, org, key=data.request_key)
    if saved is not None:
        entry = await session.get(Entry, saved["entry_id"])
        if (saved["original_entry_id"] != original or saved["command"] != command.model_dump(mode="json")
                or entry.actor != actor or saved["basis_digest"] != data.expected_basis_digest):
            raise service.AccountingError("Повтор команды сторно отличается от сохранённой операции.")
        return await result(session, saved)
    basis, posting, digest = await preview(session, org, original, command, procurement)
    if digest != data.expected_basis_digest:
        raise service.AccountingError("Основание сторно изменилось. Откройте расчёт заново.")
    entry = await service.post(session, org, posting, actor, event_bus, pool_expense_reversal=True)
    links = await _register_vat(session, org, basis, entry, data, actor)
    await session.execute(text("""
        INSERT INTO accounting.pool_expense_reversal
            (entry_id,original_entry_id,organization_id,request_key,command,basis,basis_digest,vat_links)
        VALUES (:entry,:original,:org,CAST(:key AS uuid),CAST(:command AS jsonb),CAST(:basis AS jsonb),
                :digest,CAST(:links AS jsonb))
    """), {"entry": entry.id, "original": original, "org": org, "key": str(data.request_key),
           "command": command.model_dump_json(), "basis": json.dumps(basis),
           "digest": digest, "links": json.dumps(links)})
    return await status(session, org, original)
