"""Organization-locked draft catalog and budget commands; no postings or imports."""

import hashlib
import json
import re
from calendar import monthrange
from datetime import date, datetime, timezone
from decimal import Decimal
from itertools import batched

from sqlalchemy import func, or_, select, text

from modules.accounting import service
from modules.accounting.expense_models import (
    ExpenseArticle,
    ExpenseArticleAttribution,
    ExpenseBudget,
    ExpenseBudgetApproval,
    ExpenseBudgetLine,
    ExpenseCatalog,
    ExpenseCommandReceipt,
    ExpenseGroup,
)
from modules.accounting.models import (
    BankImportReceipt,
    Entry,
    LateCostReceipt,
    Line,
    Period,
    Policy,
)

APPROVAL_BLOCKER = "Утверждение доступно только главному бухгалтеру после проверки версии бюджета."
INCOME_GROUP = "budget_income"
INCOME_ARTICLES = {
    "budget_goods_sales": "Продажа товаров",
    "budget_service_sales": "Оказание услуг",
    "budget_other_ledger_income": "Прочие доходы книги",
}
CASHFLOW_GROUP = "budget_cashflow"
CASHFLOW_ARTICLES = {
    "budget_cash_operating_inflow": "Поступления от текущей деятельности",
    "budget_cash_operating_outflow": "Выплаты по текущей деятельности",
    "budget_cash_investing_inflow": "Поступления от инвестиционной деятельности",
    "budget_cash_investing_outflow": "Выплаты по инвестиционной деятельности",
    "budget_cash_financing_inflow": "Поступления от финансовой деятельности",
    "budget_cash_financing_outflow": "Выплаты по финансовой деятельности",
}
BUDGET_TEMPLATES = {
    "income_template": (INCOME_GROUP, "Доходы", INCOME_ARTICLES),
    "cashflow_template": (CASHFLOW_GROUP, "Движение денег", CASHFLOW_ARTICLES),
}
BUILTIN_GROUPS = {group for group, _, _ in BUDGET_TEMPLATES.values()}
BUILTIN_ARTICLES = set(INCOME_ARTICLES) | set(CASHFLOW_ARTICLES)


def budget_only_group(session):
    if session.get_bind().dialect.name == "postgresql":
        # Older databases lack the markers, and an old group's code may match a template name.
        row = func.to_jsonb(ExpenseGroup.__table__.table_valued())
        return or_(func.jsonb_extract_path_text(row, INCOME_GROUP).is_not_distinct_from("true"),
                   func.jsonb_extract_path_text(row, CASHFLOW_GROUP).is_not_distinct_from("true"))
    return or_(ExpenseGroup.budget_income.is_(True), ExpenseGroup.budget_cashflow.is_(True))


async def budget_only_article_ids(session, org_id, article_ids):
    return set(await session.scalars(select(ExpenseArticle.id).join(
        ExpenseGroup, (ExpenseGroup.id == ExpenseArticle.group_id)
        & (ExpenseGroup.organization_id == ExpenseArticle.organization_id),
    ).where(ExpenseArticle.organization_id == org_id, ExpenseArticle.id.in_(article_ids), budget_only_group(session))))


def active_expense_articles(session, org_id):
    return select(ExpenseArticle).join(
        ExpenseGroup, (ExpenseGroup.id == ExpenseArticle.group_id)
        & (ExpenseGroup.organization_id == ExpenseArticle.organization_id),
    ).where(ExpenseArticle.organization_id == org_id,
            ExpenseArticle.active.is_(True), ExpenseGroup.active.is_(True), ~budget_only_group(session))


def digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class Conflict(ValueError):
    pass


def _expense_article_id(value):
    """Read a strict article id from JSON dimensions.

    The posting API transports dimension values as strings, while older direct
    model fixtures stored integers. Support both representations without
    guessing from booleans, zero, signed or non-decimal values.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]*", value):
        return int(value)
    return None


async def validate_late_cost_articles(session, org_id, costs):
    assignments = []
    for cost in costs:
        article = cost.dimensions.get("expense_article_id", "")
        if len(article) <= 10 and (article_id := _expense_article_id(article)) is not None and article_id <= 2_147_483_647:
            assignments.append((article_id, cost.dimensions.get("expense_source_line")))
    if not assignments:
        return
    budget_articles = await budget_only_article_ids(session, org_id, {article_id for article_id, _ in assignments})
    for article_id, line in assignments:
        if article_id in budget_articles:
            instruction = f"Для строки {line} выберите статью расходов." if line else "Выберите статью расходов."
            raise service.AccountingError(f"{instruction} Статья №{article_id} используется только в бюджете.")


def verified_receipt(row):
    receipt = row.receipt
    if not isinstance(receipt, dict):
        raise Conflict("Сохранённая квитанция не прошла проверку целостности")
    unsigned = {k: v for k, v in receipt.items() if k != "receipt_digest"}
    if (
        receipt.get("organization_id") != row.organization_id
        or receipt.get("principal") != row.actor
        or receipt.get("kind") != row.kind
        or receipt.get("request_key") != row.request_key
        or receipt.get("command_hash") != row.command_hash
        or digest(receipt.get("command")) != row.command_hash
        or digest(unsigned) != receipt.get("receipt_digest")
        or digest(receipt.get("result")) != receipt.get("result_digest")
    ):
        raise Conflict("Сохранённая квитанция не прошла проверку целостности")
    return receipt


async def catalog(session, org_id, *, include_income=False, include_cashflow=False):
    head = await session.get(ExpenseCatalog, org_id, populate_existing=True)
    group_scope = [ExpenseGroup.organization_id == org_id]
    if not include_income:
        group_scope.append(ExpenseGroup.budget_income.is_(False))
    if not include_cashflow:
        group_scope.append(ExpenseGroup.budget_cashflow.is_(False))
    groups = (
        await session.scalars(
            select(ExpenseGroup)
            .where(*group_scope)
            .order_by(ExpenseGroup.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    articles = (
        await session.scalars(
            select(ExpenseArticle)
            .join(ExpenseGroup, (ExpenseGroup.organization_id == ExpenseArticle.organization_id)
                  & (ExpenseGroup.id == ExpenseArticle.group_id))
            .where(ExpenseArticle.organization_id == org_id)
            .where(*group_scope)
            .order_by(ExpenseArticle.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    return {
        "revision": head.revision if head else 0,
        "groups": [
            {
                "id": g.id, "code": g.code, "title": g.title, "active": g.active,
                **({"budget_income": True} if g.budget_income else {}),
                **({"budget_cashflow": True} if g.budget_cashflow else {}),
            }
            for g in groups
        ],
        "articles": [
            {
                "id": a.id,
                "group_id": a.group_id,
                "code": a.code,
                "title": a.title,
                "active": a.active,
            }
            for a in articles
        ],
    }


async def budget_payload(session, budget):
    lines = (
        await session.scalars(
            select(ExpenseBudgetLine)
            .where(ExpenseBudgetLine.budget_id == budget.id)
            .order_by(ExpenseBudgetLine.article_id)
        )
    ).all()
    return {
        "id": budget.id,
        "year": budget.year,
        "currency": budget.currency,
        "basis": budget.basis,
        "revision": budget.revision,
        "state": budget.state,
        "catalog_revision": budget.catalog_revision,
        "actor": budget.actor,
        "evidence": budget.evidence,
        "lines": [
            {
                "article_id": row.article_id,
                "months": row.months,
                "article_snapshot": row.article_snapshot,
            }
            for row in lines
        ],
    }


async def budgets(session, org_id, year, currency, basis):
    rows = (
        await session.scalars(
            select(ExpenseBudget)
            .where(
                ExpenseBudget.organization_id == org_id,
                ExpenseBudget.year == year,
                ExpenseBudget.currency == currency,
                ExpenseBudget.basis == basis,
            )
            .order_by(ExpenseBudget.revision.desc())
            .execution_options(populate_existing=True)
        )
    ).all()
    return [await budget_payload(session, row) for row in rows]


def _approval_result(approval):
    """Serialize the immutable approval without re-reading mutable state."""
    return {
        "budget_id": approval.budget_id,
        "budget_revision": approval.budget_revision,
        "approved_by": approval.actor,
        "approved_at": approval.approved_at.isoformat() if approval.approved_at else None,
        "evidence": approval.evidence,
        "approval_digest": approval.approval_digest,
        "budget": approval.budget_snapshot,
    }


async def approved_budget(session, org_id, year, currency, basis, *, revision=None):
    """Return the newest approved version for an exact organization/book."""
    selected = () if revision is None else (ExpenseBudgetApproval.budget_revision == revision,)
    row = (
        await session.execute(
            select(ExpenseBudgetApproval)
            .join(
                ExpenseBudget,
                (ExpenseBudget.organization_id == ExpenseBudgetApproval.organization_id)
                & (ExpenseBudget.id == ExpenseBudgetApproval.budget_id),
            )
            .where(
                ExpenseBudgetApproval.organization_id == org_id,
                ExpenseBudget.year == year,
                ExpenseBudget.currency == currency,
                ExpenseBudget.basis == basis,
                *selected,
            )
            .order_by(ExpenseBudget.revision.desc(), ExpenseBudgetApproval.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return _approval_result(row) if row else None


def _month_bounds(year, month):
    try:
        first = date(year, month, 1)
    except (TypeError, ValueError) as exc:
        raise Conflict("Месяц должен быть от 1 до 12") from exc
    return first, first.replace(day=monthrange(year, month)[1])


def _money(value: Decimal) -> str:
    return format(value, ".2f")


async def budget_commitments(session, org_id, year, month):
    from modules.accounting import supplier_expense_calendar

    first, last = _month_bounds(year, month)
    today = supplier_expense_calendar.today()
    as_of = min(today, last) if first <= today else None
    unknown = {"as_of": as_of.isoformat() if as_of else None, "amount": None, "coverage": "unknown"}
    if as_of is None:
        return {**unknown, "reason": "Факт появится с начала выбранного месяца."}
    if not await supplier_expense_calendar.schema_ready(session):
        return {**unknown, "reason": "Календарь обязательств в этой книге недоступен."}

    snapshot = await supplier_expense_calendar.calendar(session, org_id, as_of, include_uncovered=True)
    if snapshot["ledger_reconciliation"] != "matched":
        return {**unknown, "reason": "Требуется сверка календаря поставщиков с ОСВ."}
    payables = snapshot["payables"]
    confirmed = [row for row in payables if row["source"] is not None and row["outstanding"] is not None]
    byn = [row for row in payables if row["currency"] == "BYN" and row["outstanding"] is not None]
    unresolved = snapshot["uncovered_supplier_positions"]
    unresolved_count = len(payables) - len(confirmed) + len(unresolved)
    amount = _money(sum((Decimal(row["outstanding"]) for row in byn), Decimal("0"))) if byn or not unresolved_count else None
    coverage = "unknown" if amount is None else "partial" if unresolved_count else "complete"
    reason = (
        f"Позиций поставщиков на сверке: {unresolved_count}. В сумме только подтверждённые остатки по документам расходов."
        if unresolved_count else "Остатки по документам расходов сверены с ОСВ."
    )
    foreign = {key: value for key, value in snapshot["payable_totals_by_currency"].items() if key != "BYN"}
    if foreign:
        reason += " Отдельно в валюте: " + ", ".join(f"{value} {key}" for key, value in foreign.items()) + "."
    return {**unknown, "amount": amount, "coverage": coverage, "reason": reason,
            "rows": payables, "uncovered_supplier_positions": unresolved, "foreign_totals": foreign}


def _expense_source_snapshot(entry, line):
    dimensions = line.dimensions if isinstance(line.dimensions, dict) else {}
    return {
        "entry_id": entry.id,
        "source": entry.source,
        "source_version": entry.source_version,
        "operation": entry.operation,
        "posting_date": entry.posting_date.isoformat(),
        "policy_id": entry.policy_id,
        "entry_digest": entry.digest,
        "line_id": line.id,
        "account_code": line.account_code,
        "account_title": line.account_title,
        "category": line.category,
        "cash": line.cash,
        "side": line.side,
        "amount": _money(line.amount),
        "currency": line.currency,
        "dimensions": dimensions,
    }


def _article_snapshot(article, group):
    return {
        "id": article["id"],
        "code": article["code"],
        "title": article["title"],
        "group_id": article["group_id"],
        "group": (
            {
                "id": group["id"],
                "code": group["code"],
                "title": group["title"],
                "active": group["active"],
            }
            if group is not None
            else None
        ),
    }


def verified_attribution_receipt(row):
    """Reject a corrupted attribution before it changes a reporting view."""
    receipt = row.receipt
    result = receipt.get("result") if isinstance(receipt, dict) else None
    unsigned = {key: value for key, value in receipt.items() if key != "receipt_digest"} if isinstance(receipt, dict) else None
    if (
        not isinstance(result, dict)
        or receipt.get("organization_id") != row.organization_id
        or receipt.get("principal") != row.actor
        or receipt.get("kind") != "expense_article_attribution"
        or receipt.get("request_key") != row.request_key
        or receipt.get("command_hash") != row.command_hash
        or digest(receipt.get("command")) != row.command_hash
        or digest(unsigned) != receipt.get("receipt_digest")
        or digest(result) != receipt.get("result_digest")
        or result.get("source_entry_id") != row.source_entry_id
        or result.get("source_line_id") != row.source_line_id
        or result.get("article_id") != row.article_id
        or result.get("supersedes_id") != row.supersedes_id
        or result.get("basis_digest") != row.basis_digest
        or result.get("effective_date") != row.effective_date.isoformat()
        or result.get("evidence") != row.evidence
        or result.get("explanation") != row.explanation
        or result.get("source_snapshot") != row.source_snapshot
        or result.get("article_snapshot") != row.article_snapshot
    ):
        raise Conflict("Сохранённая квитанция атрибуции не прошла проверку целостности")
    return receipt


async def _latest_attributions(session, org_id, line_ids):
    latest = {}
    # A month of expenses can exceed the database's bind parameter limit.
    for batch in batched(set(line_ids), 900):
        rows = (
            await session.scalars(
                select(ExpenseArticleAttribution)
                .where(
                    ExpenseArticleAttribution.organization_id == org_id,
                    ExpenseArticleAttribution.source_line_id.in_(batch),
                )
                .order_by(
                    ExpenseArticleAttribution.source_line_id,
                    ExpenseArticleAttribution.id.desc(),
                )
                .execution_options(populate_existing=True)
            )
        ).all()
        for row in rows:
            latest.setdefault(row.source_line_id, row)
    return latest


async def _attribution_basis(session, org_id, data):
    row = (
        await session.execute(
            select(Entry, Line)
            .join(Line, Line.entry_id == Entry.id)
            .where(Entry.organization_id == org_id, Line.id == data.source_line_id)
        )
    ).one_or_none()
    if row is None:
        raise Conflict("Строка расхода не найдена в выбранной организации")
    entry, line = row
    if line.category != "expense" or line.currency != "BYN":
        raise Conflict("Атрибуция доступна только для расходной строки в BYN")
    if data.effective_date != entry.posting_date:
        raise Conflict("Дата атрибуции должна совпадать с датой отражения исходной проводки")
    policy = await session.scalar(
        select(Policy).where(
            Policy.id == entry.policy_id,
            Policy.organization_id == org_id,
            Policy.effective_from <= entry.posting_date,
        )
    )
    if policy is None:
        raise Conflict("Для исходной строки не найдена применимая учётная политика")
    month = entry.posting_date.strftime("%Y-%m")
    period = await session.scalar(
        select(Period).where(Period.organization_id == org_id, Period.month == month)
    )
    if period is not None and period.closed:
        raise Conflict("Период исходной строки закрыт")
    current = await catalog(session, org_id)
    articles = {item["id"]: item for item in current["articles"]}
    groups = {item["id"]: item for item in current["groups"]}
    article = articles.get(data.article_id)
    group = groups.get(article["group_id"]) if article is not None else None
    if article is None or group is None or not article["active"] or not group["active"]:
        raise Conflict("Статья расходов недоступна в выбранной организации")
    latest = await _latest_attributions(session, org_id, [line.id])
    prior = latest.get(line.id)
    dimensions = line.dimensions if isinstance(line.dimensions, dict) else {}
    direct_article_id = _expense_article_id(dimensions.get("expense_article_id"))
    if direct_article_id in articles and prior is None:
        raise Conflict("Исходная строка уже имеет явную статью расходов")
    source_snapshot = _expense_source_snapshot(entry, line)
    article_snapshot = _article_snapshot(article, group)
    basis_digest = digest(
        {
            "source_snapshot": source_snapshot,
            "article_snapshot": article_snapshot,
            "catalog_revision": current["revision"],
            "supersedes_id": prior.id if prior is not None else None,
        }
    )
    return {
        "entry": entry,
        "line": line,
        "prior": prior,
        "source_snapshot": source_snapshot,
        "article_snapshot": article_snapshot,
        "basis_digest": basis_digest,
    }


async def preview_attribution(session, org_id, data):
    """Return a no-write snapshot a user must present on confirmation."""
    await service.lock_organization(session, org_id)
    basis = await _attribution_basis(session, org_id, data)
    return {
        "source_entry_id": basis["entry"].id,
        "source_line_id": basis["line"].id,
        "article_id": data.article_id,
        "supersedes_id": basis["prior"].id if basis["prior"] is not None else None,
        "effective_date": data.effective_date.isoformat(),
        "basis_digest": basis["basis_digest"],
        "source_snapshot": basis["source_snapshot"],
        "article_snapshot": basis["article_snapshot"],
    }


async def confirm_attribution(session, org_id, actor, data):
    """Append one attribution receipt without mutating its source posting."""
    await service.lock_organization(session, org_id)
    command = data.model_dump(mode="json")
    checksum = digest(command)
    prior_request = await session.scalar(
        select(ExpenseArticleAttribution).where(
            ExpenseArticleAttribution.organization_id == org_id,
            ExpenseArticleAttribution.request_key == str(data.request_key),
        )
    )
    if prior_request is not None:
        if prior_request.actor != actor or prior_request.command_hash != checksum:
            raise Conflict("UUID уже использован другой командой или пользователем")
        receipt = verified_attribution_receipt(prior_request)
        if receipt.get("command") != command:
            raise Conflict("Сохранённая квитанция атрибуции не прошла проверку целостности")
        return receipt
    basis = await _attribution_basis(session, org_id, data)
    if data.expected_basis_digest != basis["basis_digest"]:
        raise Conflict("Основание атрибуции изменилось. Обновите предварительный просмотр")
    result = {
        "source_entry_id": basis["entry"].id,
        "source_line_id": basis["line"].id,
        "article_id": data.article_id,
        "supersedes_id": basis["prior"].id if basis["prior"] is not None else None,
        "effective_date": data.effective_date.isoformat(),
        "basis_digest": basis["basis_digest"],
        "evidence": data.evidence,
        "explanation": data.explanation,
        "source_snapshot": basis["source_snapshot"],
        "article_snapshot": basis["article_snapshot"],
    }
    receipt = {
        "organization_id": org_id,
        "principal": actor,
        "kind": "expense_article_attribution",
        "request_key": str(data.request_key),
        "command": command,
        "command_hash": checksum,
        "result": result,
        "result_digest": digest(result),
    }
    receipt["receipt_digest"] = digest(receipt)
    session.add(
        ExpenseArticleAttribution(
            organization_id=org_id,
            source_entry_id=basis["entry"].id,
            source_line_id=basis["line"].id,
            article_id=data.article_id,
            supersedes_id=basis["prior"].id if basis["prior"] is not None else None,
            request_key=str(data.request_key),
            actor=actor,
            command_hash=checksum,
            basis_digest=basis["basis_digest"],
            effective_date=data.effective_date,
            evidence=data.evidence,
            explanation=data.explanation,
            source_snapshot=basis["source_snapshot"],
            article_snapshot=basis["article_snapshot"],
            receipt=receipt,
        )
    )
    service.audit(
        session,
        org_id,
        actor,
        "expense_article_attribution",
        {"request_key": str(data.request_key), "receipt_digest": receipt["receipt_digest"]},
    )
    await session.flush()
    return receipt


async def attribution_receipt(session, org_id, actor, request_key):
    row = await session.scalar(
        select(ExpenseArticleAttribution).where(
            ExpenseArticleAttribution.organization_id == org_id,
            ExpenseArticleAttribution.request_key == str(request_key),
        )
    )
    if row is None or row.actor != actor:
        return None
    return verified_attribution_receipt(row)


async def _resolved_expense_articles(session, org_id, lines, current):
    articles = {item["id"]: item for item in current["articles"]}
    groups = {item["id"]: item for item in current["groups"]}
    latest = await _latest_attributions(session, org_id, [line.id for line in lines])
    resolved = {}
    for line in lines:
        attribution = latest.get(line.id)
        if attribution is not None:
            receipt = verified_attribution_receipt(attribution)
            snapshot = receipt["result"].get("article_snapshot")
            if not isinstance(snapshot, dict):
                raise Conflict("Сохранённая квитанция атрибуции не прошла проверку целостности")
            resolved[line.id] = (snapshot, attribution.id, receipt["receipt_digest"])
            continue
        dimensions = line.dimensions if isinstance(line.dimensions, dict) else {}
        article = articles.get(_expense_article_id(dimensions.get("expense_article_id")))
        if article is not None:
            resolved[line.id] = (_article_snapshot(article, groups.get(article["group_id"])), None, None)
    return resolved


async def _direct_supplier_bank_sources(session, org_id, first, last, already_linked):
    from modules.accounting import supplier_expense_calendar, supplier_expense_claims

    if not await supplier_expense_calendar.schema_ready(session):
        return {}
    receipt = BankImportReceipt
    rows = (await session.execute(select(receipt, Line).join(Entry, Entry.id == receipt.entry_id)
        .join(Line, Line.entry_id == Entry.id).where(
            Entry.organization_id == org_id, receipt.organization_id == org_id,
            Entry.operation == "bank_settlement", Entry.posting_date >= first, Entry.posting_date <= last,
            receipt.digest == Entry.digest, receipt.posting_date == Entry.posting_date,
            or_(receipt.settlement_account == "60", receipt.settlement_account.startswith("60.")),
            Line.cash.is_(True), Line.side == "credit", Line.currency == "BYN", Line.account_code == receipt.bank_account,
            Line.amount == receipt.amount, Entry.id.notin_(already_linked),
        ))).all()
    candidates = {}
    duplicates = set()
    for bank, line in rows:
        if bank.entry_id in candidates:
            duplicates.add(bank.entry_id)
        candidates[bank.entry_id] = {
            "bank_source_id": bank.source_transaction_id, "posting_date": bank.posting_date.isoformat(),
            "statement_date": bank.operation_date.isoformat(), "currency": "BYN", "amount": _money(line.amount),
        }
    for entry_id in duplicates:
        candidates.pop(entry_id)
    claims = await supplier_expense_claims.cash_sources(
        session, org_id, first, last, {entry_id: Decimal(row["amount"]) for entry_id, row in candidates.items()},
    )
    open_candidates = {entry_id: row for entry_id, row in candidates.items() if entry_id not in claims}
    if open_candidates:
        snapshot = await supplier_expense_calendar.calendar(session, org_id, last, include_settled=True)
        payables = snapshot["payables"]
        matches = (
            supplier_expense_calendar.direct_bank_payment_matches(payables, open_candidates)
            if snapshot["ledger_reconciliation"] == "matched" else {}
        )
        relevant = {row["entry_id"] for payable in payables for row in payable["payments"]
                    if not row.get("settlement_kind")}
        relevant.update(entry_id for payable in payables for entry_id in payable["unassigned_payment_entry_ids"])
        claims.update({
            entry_id: {"expense_entry_id": matches[entry_id][0]["entry_id"] if entry_id in matches else None}
            for entry_id in open_candidates if entry_id in relevant
        })
    for entry_id, bank in candidates.items():
        if entry_id in claims:
            claims[entry_id].update(
                statement_id=bank["bank_source_id"], statement_date=bank["statement_date"],
                amount=Decimal(bank["amount"]), side="credit",
            )
    return claims


async def _bank_expense_sources(session, org_id, first, last, current):
    from modules.accounting import supplier_plan_bank

    payments = await supplier_plan_bank.fulfillment(session, org_id, as_of=last, posting_from=first)
    returns = await supplier_plan_bank.payment_returns(session, org_id, as_of=last, posting_from=first)
    sources = {
        row["entry_id"]: {
            "expense_entry_id": row["expense_entry_id"], "statement_id": row["statement_id"],
            "statement_date": row["statement_on"], "amount": Decimal(row["actual_byn"]), "side": "credit",
        }
        for row in payments.values() if row["cash_currency"] == "BYN"
    }
    sources.update({
        entry_id: {
            "expense_entry_id": row["expense_entry_id"], "statement_id": row["statement_id"],
            "statement_date": row["statement_on"], "amount": Decimal(row["amount"]), "side": "debit",
            "original_payment_entry_id": row["original_entry_id"],
        }
        for entry_id, row in returns.items()
    })
    sources.update(await _direct_supplier_bank_sources(session, org_id, first, last, sources))
    origins = {row["expense_entry_id"] for row in sources.values() if row["expense_entry_id"] is not None}
    return sources, await classify_supplier_expense_articles(session, org_id, origins, current)


async def classify_supplier_expense_articles(session, org_id, origins, current):
    """Recognize an unambiguous budget article for the entire BYN obligation."""
    classified = {}
    for ids in batched(sorted(origins), 500):
        lines = (await session.scalars(select(Line).join(Entry, Line.entry_id == Entry.id).where(
            Entry.organization_id == org_id, Entry.id.in_(ids),
        ).order_by(Line.id))).all()
        matches = await _resolved_expense_articles(session, org_id, lines, current)
        by_entry = {}
        for line in lines:
            by_entry.setdefault(line.entry_id, []).append(line)
        for entry_id, origin_lines in by_entry.items():
            debits = [line for line in origin_lines if line.side == "debit"]
            credits = [line for line in origin_lines if line.side == "credit"]
            if (len(credits) != 1 or credits[0].category != "liability"
                    or credits[0].account_code.split(".")[0] != "60"
                    or any(line.currency != "BYN" or line.cash for line in origin_lines)
                    or sum((line.amount for line in debits), Decimal("0")) != credits[0].amount):
                continue
            allocations = [matches.get(line.id) for line in debits]
            if not allocations or any(match is None for match in allocations):
                continue
            article_ids = {match[0]["id"] for match in allocations}
            if len(article_ids) == 1:
                classified[entry_id] = (
                    allocations[0][0],
                    [{"line_id": line.id, "attribution_id": match[1], "attribution_digest": match[2]}
                     for line, match in zip(debits, allocations, strict=True)],
                )
    return classified


async def _actual_query(session, org_id, year, month, basis, current, *, from_on=None, through=None):
    first, last = _month_bounds(year, month)
    first = max(first, from_on) if from_on is not None else first
    last = min(last, through) if through is not None else last
    sources, classified = {}, {}
    scope = Line.category == "expense"
    if basis == "cash":
        if first <= last:
            sources, classified = await _bank_expense_sources(session, org_id, first, last, current)
        scope = Line.cash.is_(True) & or_(scope, Entry.id.in_(sources))
    query = select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
        Entry.organization_id == org_id,
        Entry.posting_date >= first,
        Entry.posting_date <= last,
        Entry.operation.notin_(("period_close", "period_reopen")),
        scope,
        Line.currency == "BYN",
    )
    return query, sources, classified


async def _resolved_actual_articles(session, org_id, rows, current, *, trace_period_sources=False):
    from modules.accounting import late_pool_reversal, period_expense_reversal

    resolved = await _resolved_expense_articles(session, org_id, [line for _, line in rows], current)
    candidates = {entry.id for entry, line in rows if entry.operation == service.PERIOD_EXPENSE_REVERSAL
                  and line.category == "expense" and line.side == "credit"
                  and (trace_period_sources or line.id not in resolved)}
    originals = await period_expense_reversal.expense_origin_lines(session, org_id, candidates)
    if trace_period_sources:
        mixed = {entry.id for entry, line in rows if entry.operation == service.POOL_EXPENSE_REVERSAL
                 and line.side == "credit" and isinstance(line.dimensions, dict)
                 and line.dimensions.get("expense_source_line")}
        originals.update(await late_pool_reversal.period_expense_origin_lines(session, org_id, mixed))
    if not originals:
        return resolved, {}, {}
    relevant = {line.id: originals[line.id] for _, line in rows
                if line.id in originals and line.id not in resolved}
    inherited = await _resolved_expense_articles(session, org_id, relevant.values(), current)
    origin_ids = {}
    for line_id, original in relevant.items():
        if original.id in inherited:
            resolved[line_id] = inherited[original.id]
            origin_ids[line_id] = original.id
    return resolved, origin_ids, originals


def _actual_row(entry, line, resolved, sources, classified, origin_ids):
    bank = sources.get(entry.id)
    if bank is None:
        evidence = {"original_expense_line_id": origin_ids[line.id]} if line.id in origin_ids else {}
        return resolved.get(line.id), line.amount if line.side == "debit" else -line.amount, evidence
    if line.side != bank["side"] or line.amount != bank["amount"]:
        return None, line.amount, {}
    evidence = {key: value for key, value in bank.items() if key not in ("amount", "side")}
    origin = classified.get(bank["expense_entry_id"])
    if origin is None:
        return None, line.amount, evidence
    article, allocations = origin
    evidence["expense_lines"] = allocations
    return (article, None, None), line.amount if line.side == "credit" else -line.amount, evidence


async def _period_expense_sources(session, org_id, rows, reversal_origins):
    """Link accrual lines to the immutable procurement revision behind the entry."""
    originals = {**reversal_origins, **{
        line.id: line for entry, line in rows
        if entry.operation == "inventory_late_cost" and line.category == "expense" and line.side == "debit"
    }}
    originals = {line_id: line for line_id, line in originals.items() if isinstance(line.dimensions, dict)}
    entry_ids = {line.entry_id for line in originals.values()}
    references = {}
    header_entries = set()
    document = LateCostReceipt.calculation["history"]["document"]
    for batch in batched(entry_ids, 400):
        receipts = await session.execute(select(
            LateCostReceipt.entry_id, LateCostReceipt.expense_id, LateCostReceipt.source_version,
            document, Entry.source, Entry.source_version,
        ).join(Entry, Entry.id == LateCostReceipt.entry_id).where(
            LateCostReceipt.organization_id == org_id, Entry.organization_id == org_id,
            Entry.operation == "inventory_late_cost", LateCostReceipt.entry_id.in_(batch),
            document["expense_scope"].as_string() == "period",
        ))
        for entry_id, expense_id, version, original_document, source, entry_version in receipts:
            reference = original_document.get("invoice_reference")
            if (isinstance(reference, str) and reference and source == f"procurement:additional-expense:{expense_id}"
                    and version == entry_version):
                references[entry_id] = {
                    "entry_id": entry_id, "expense_id": expense_id, "source_version": version,
                    "document_reference": reference,
                }
                if "expense_lines" not in original_document:
                    header_entries.add(entry_id)
    itemized_entry_ids = {line.entry_id for line in originals.values() if line.dimensions.get("expense_source_line")}
    unlinked_entry_ids = itemized_entry_ids - references.keys()
    if unlinked_entry_ids and session.get_bind().dialect.name == "postgresql" and await session.scalar(text(
        "SELECT to_regclass('accounting.late_pool_package') IS NOT NULL"
    )):
        for batch in batched(sorted(unlinked_entry_ids), 400):
            receipts = await session.execute(text("""
                SELECT p.late_entry_id, (p.calculation->>'expense_id')::integer,
                       (p.calculation->>'source_version')::integer,
                       p.calculation #>> '{document,invoice_reference}', e.source, e.source_version,
                       accounting.verify_late_pool_package(p.id)
                FROM accounting.late_pool_package p JOIN accounting.entry e ON e.id=p.late_entry_id
                WHERE p.organization_id=:org AND e.organization_id=:org
                  AND p.late_entry_id=ANY(CAST(:entries AS integer[]))
                  AND e.operation='inventory_late_cost' AND e.rule_version='late-cost-pool-v3'
                  AND p.calculation #>> '{document,expense_scope}'='itemized_inventory'
            """), {"org": org_id, "entries": list(batch)})
            for entry_id, expense_id, version, reference, source, entry_version, _ in receipts:
                if reference and source == f"procurement:additional-expense:{expense_id}" and version == entry_version:
                    references[entry_id] = {
                        "entry_id": entry_id, "expense_id": expense_id, "source_version": version,
                        "document_reference": reference,
                    }
    sources = {}
    for line_id, original in originals.items():
        reference = references.get(original.entry_id)
        dimensions = original.dimensions
        number = dimensions.get("expense_source_line")
        if reference and isinstance(number, str) and re.fullmatch(r"[1-9][0-9]*", number):
            sources[line_id] = {
                **reference, "line_number": int(number), "ledger_line_id": original.id,
                "deal_id": dimensions.get("deal_id"), "sales_document_id": dimensions.get("sales_document_id"),
            }
        elif original.entry_id in header_entries and "expense_source_line" not in dimensions:
            sources[line_id] = {
                **reference, "line_number": None, "ledger_line_id": original.id,
                "deal_id": None, "sales_document_id": None,
            }
    return sources


def _matched_actual_source(entry, line, match, amount, period_sources):
    article, attribution_id, attribution_digest = match
    period_source = period_sources.get(line.id)
    return {
        "entry_id": entry.id, "entry_digest": entry.digest, "line_id": line.id,
        "source": entry.source, "source_version": entry.source_version,
        "article_id": article["id"], "amount": _money(amount),
        "attribution_id": attribution_id, "attribution_digest": attribution_digest,
        **({"period_expense_source": period_source} if period_source else {}),
    }


def _unmatched_actual_source(entry, line, evidence):
    dimensions = line.dimensions if isinstance(line.dimensions, dict) else {}
    has_article = _expense_article_id(dimensions.get("expense_article_id")) is not None
    reason = "статья отсутствует в текущем справочнике" if has_article else "нет статьи"
    bank_source = {}
    if "statement_id" in evidence:
        bank_source = {key: evidence[key] for key in ("statement_id", "statement_date")}
        expense_entry_id = evidence["expense_entry_id"]
        verified_expense = expense_entry_id or evidence.get("supplier_claim_expense_entry_id")
        if verified_expense is not None:
            bank_source["expense_entry_id"] = verified_expense
        if "supplier_claim_reversal_entry_id" in evidence:
            bank_source["supplier_claim_reversal_entry_id"] = evidence["supplier_claim_reversal_entry_id"]
        if expense_entry_id is None:
            reason = "Выплата требует сверки с актом поставщика"
        else:
            if "original_payment_entry_id" in evidence:
                bank_source["original_payment_entry_id"] = evidence["original_payment_entry_id"]
            reason = "По акту не подтверждена единая статья выплаты"
    return {
        "entry_id": entry.id, "line_id": line.id, "posting_date": entry.posting_date.isoformat(),
        "source": entry.source, "operation": entry.operation, "account_code": line.account_code, "side": line.side,
        "amount": _money(line.amount), "dimensions": dimensions, "reason": reason,
        **({"bank_source": bank_source} if bank_source else {}),
    }


async def actuals(
    session, org_id, year, month, basis, *, include_sources=False, include_unmatched_sources=False,
    from_on=None, through=None,
):
    """Return only expense lines with direct or immutable receipt-bound articles.

    A missing ``expense_article_id`` is evidence of incomplete analytical
    coverage unless a reviewed attribution receipt exists; neither path infers
    an article from the account or counterparty.
    A verified expense reversal can use the article of its mirrored debit.
    Cash actuals additionally include verified supplier payments and returns
    when the entire original payable has one explicitly supported article.
    """
    current = await catalog(session, org_id)
    query, bank_sources, classified = await _actual_query(
        session, org_id, year, month, basis, current, from_on=from_on, through=through,
    )
    rows = (await session.execute(query.order_by(Entry.id, Line.id))).all()
    trace_period_sources = include_sources and basis == "accrual"
    resolved, origin_ids, reversal_origins = await _resolved_actual_articles(
        session, org_id, rows, current, trace_period_sources=trace_period_sources,
    )
    period_sources = (await _period_expense_sources(session, org_id, rows, reversal_origins)
                      if trace_period_sources else {})
    grouped = {}
    order_allocations = {}
    unmatched = 0
    matched = 0
    sources = []
    unmatched_sources = []
    for entry, line in rows:
        match, amount, evidence = _actual_row(entry, line, resolved, bank_sources, classified, origin_ids)
        if match is None:
            unmatched += 1
            if include_unmatched_sources:
                unmatched_sources.append(_unmatched_actual_source(entry, line, evidence))
            continue
        article = match[0]
        article_id = article["id"]
        item = grouped.setdefault(
            article_id, {"amount": Decimal("0"), "lines": 0, "article": article}
        )
        item["amount"] += amount
        item["lines"] += 1
        matched += 1
        if include_sources:
            sources.append({**_matched_actual_source(entry, line, match, amount, period_sources), **evidence})
        if (entry.operation in {"inventory_late_cost", service.PERIOD_EXPENSE_REVERSAL, service.POOL_EXPENSE_REVERSAL}
                and isinstance(line.dimensions, dict) and "expense_source_line" in line.dimensions):
            key = (line.dimensions.get("deal_id"), line.dimensions.get("sales_document_id"), article_id)
            assigned = order_allocations.setdefault(key, {"amount": Decimal("0"), "lines": 0})
            assigned["amount"] += amount
            assigned["lines"] += 1
    trace = {"sources": sources} if include_sources else {}
    if include_unmatched_sources:
        trace["unmatched_sources"] = unmatched_sources
    if not matched:
        reason = (
            "За месяц нет денежных расходов с явной аналитикой статьи или квитанцией атрибуции"
            if basis == "cash"
            else "За месяц нет начислений с явной аналитикой статьи или квитанцией атрибуции"
        )
        return {
            "year": year, "month": month, "currency": "BYN", "basis": basis,
            "amount": None, "coverage": "unknown", "matched_lines": 0,
            "unmatched_lines": unmatched, "rows": [], "reason": reason,
            **trace,
        }
    result_rows = []
    total = Decimal("0")
    for article_id, item in grouped.items():
        article = item["article"]
        amount = item["amount"]
        total += amount
        group = article.get("group") if isinstance(article, dict) else None
        result_rows.append({
            "article_id": article_id,
            "article_code": article["code"],
            "article_title": article["title"],
            "group_id": article["group_id"],
            "group_title": group.get("title") if isinstance(group, dict) else None,
            "amount": _money(amount),
            "lines": item["lines"],
        })
    return {
        "year": year, "month": month, "currency": "BYN", "basis": basis,
        "amount": _money(total),
        "coverage": "complete" if unmatched == 0 else "partial",
        "matched_lines": matched,
        "unmatched_lines": unmatched, "rows": result_rows,
        **trace,
        **({"order_allocations": [
            {"deal_id": deal, "sales_document_id": document, "article_id": article,
             "amount": _money(assignment["amount"]), "lines": assignment["lines"]}
            for (deal, document, article), assignment in order_allocations.items()
        ]} if order_allocations else {}),
        "reason": (
            (
                "Учтены денежные строки с явной статьёй и подтверждённые выплаты поставщикам с однозначным основанием; сверка с выпиской и первичными документами обязательна"
                if basis == "cash"
                else "Все строки начисленных расходов имеют явную аналитику статьи или квитанцию атрибуции; сверка с первичными документами всё равно обязательна"
            )
            if unmatched == 0
            else "Учтены только проводки с явной аналитикой статьи или квитанцией атрибуции; покрытие требует сверки с выпиской/первичными документами"
        ),
    }


async def unmatched_actuals(session, org_id, year, month, basis, after_line_id=None, limit=50, *, through=None):
    """Read-only keyset register of the exact lines excluded by ``actuals``."""
    return await _actual_lines_page(session, org_id, year, month, basis, None, after_line_id, limit, through=through)


async def actual_sources(
    session, org_id, year, month, basis, article_id, after_line_id=None, limit=50, *,
    through=None, include_ledger_movements=False,
):
    """Read-only keyset register of the exact lines included in one article."""
    page = await _actual_lines_page(
        session, org_id, year, month, basis, article_id, after_line_id, limit,
        through=through, include_ledger_movements=include_ledger_movements,
    )
    return {**page, "article_id": article_id}


def _ledger_movement(entry, line):
    return {
        "entry_id": entry.id, "line_id": line.id, "source": entry.source,
        "date": entry.posting_date.isoformat(), "account": line.account_code,
        "side": line.side, "amount": str(line.amount), "currency": line.currency,
    }


async def _attach_original_movements(session, org_id, items):
    origins = [
        (item, trace) for item in items
        if (trace := item.get("period_expense_source")) and trace["ledger_line_id"] != item["line_id"]
    ]
    if not origins:
        return
    rows = await session.execute(
        select(Entry, Line).join(Line, Line.entry_id == Entry.id).where(
            Entry.organization_id == org_id,
            Line.id.in_({trace["ledger_line_id"] for _, trace in origins}),
        )
    )
    movements = {line.id: (entry, line) for entry, line in rows}
    for item, trace in origins:
        original = movements.get(trace["ledger_line_id"])
        if original is None:
            continue
        entry, line = original
        if (entry.id, entry.source_version) == (trace["entry_id"], trace["source_version"]):
            item["original_movement"] = _ledger_movement(entry, line)


async def _actual_lines_page(
    session, org_id, year, month, basis, article_id, after_line_id, limit, *,
    through, include_ledger_movements=False,
):
    current = await catalog(session, org_id)
    items = []
    cursor = after_line_id
    batch_size = 100
    base_query, bank_sources, classified = await _actual_query(session, org_id, year, month, basis, current, through=through)
    base_query = base_query.order_by(Line.id)
    # Read one extra matching line to decide whether the caller needs another page.
    while len(items) <= limit:
        query = base_query
        if cursor is not None:
            query = query.where(Line.id > cursor)
        chunk = (await session.execute(query.limit(batch_size))).all()
        if not chunk:
            break
        trace_period_sources = article_id is not None and basis == "accrual"
        resolved, origin_ids, reversal_origins = await _resolved_actual_articles(
            session, org_id, chunk, current, trace_period_sources=trace_period_sources,
        )
        period_sources = (await _period_expense_sources(session, org_id, chunk, reversal_origins)
                          if trace_period_sources else {})
        for entry, line in chunk:
            cursor = line.id
            match, amount, evidence = _actual_row(entry, line, resolved, bank_sources, classified, origin_ids)
            if article_id is None and match is None:
                items.append(_unmatched_actual_source(entry, line, evidence))
            elif match is not None and match[0]["id"] == article_id:
                item = {
                    **_matched_actual_source(entry, line, match, amount, period_sources),
                    **evidence, "posting_date": entry.posting_date.isoformat(), "side": line.side,
                }
                if include_ledger_movements:
                    item["movement"] = _ledger_movement(entry, line)
                items.append(item)
            if len(items) > limit:
                break
        if len(chunk) < batch_size:
            break
    page = items[:limit]
    if include_ledger_movements:
        await _attach_original_movements(session, org_id, page)
    return {"year": year, "month": month, "currency": "BYN", "basis": basis, "items": page,
            "next_after_line_id": items[limit - 1]["line_id"] if len(items) > limit else None}


async def execute(session, org_id, actor, kind, data):
    # HTTP member has acquired this same organization lock and rechecked membership.
    await service.lock_organization(session, org_id)
    command = data.model_dump(mode="json")
    checksum = digest(command)
    prior = await session.scalar(
        select(ExpenseCommandReceipt).where(
            ExpenseCommandReceipt.organization_id == org_id,
            ExpenseCommandReceipt.request_key == str(data.request_key),
        )
    )
    if prior:
        if prior.actor != actor or prior.kind != kind or prior.command_hash != checksum:
            raise Conflict("UUID уже использован другой командой или пользователем")
        receipt = verified_receipt(prior)
        if receipt.get("command") != command:
            raise Conflict("Сохранённая квитанция не прошла проверку целостности")
        return receipt
    current = await catalog(
        session, org_id, include_income=kind == "catalog" or data.basis == "bdr",
        include_cashflow=kind == "catalog" or data.basis == "bdds",
    )
    if kind == "catalog":
        if current["revision"] != data.expected_revision:
            raise Conflict("Справочник изменился. Обновите сведения")
        await change_catalog(session, org_id, current, data)
        head = await session.get(ExpenseCatalog, org_id)
        if head is None:
            head = ExpenseCatalog(organization_id=org_id, revision=0)
            session.add(head)
        head.revision += 1
        await session.flush()
        result = await catalog(session, org_id, include_income=data.action == "income_template",
                               include_cashflow=data.action == "cashflow_template")
    else:
        if current["revision"] != data.expected_catalog_revision:
            raise Conflict("Справочник изменился. Обновите сведения")
        versions = await budgets(session, org_id, data.year, data.currency, data.basis)
        previous = versions[0] if versions else None
        if data.expected_revision != (previous["revision"] if previous else 0):
            raise Conflict("Появилась новая версия бюджета. Обновите сведения")
        articles = {row["id"]: row for row in current["articles"]}
        groups = {row["id"]: row for row in current["groups"]}
        old_lines = {row["article_id"]: row for row in previous["lines"]} if previous else {}
        incoming = {row.article_id: row for row in data.lines}
        # Archived lines remain intact in subsequent versions; history cannot disappear silently.
        for article_id, old in old_lines.items():
            if not articles[article_id]["active"] and (
                article_id not in incoming or incoming[article_id].months != old["months"]
            ):
                raise Conflict("Архивная статья должна сохранять прежние месячные значения")
        for row in data.lines:
            a = articles.get(row.article_id)
            if (
                a is None
                or (not a["active"] and row.article_id not in old_lines)
                or not groups[a["group_id"]]["active"]
                and a["active"]
            ):
                raise Conflict("Статья недоступна в выбранной организации")
            if data.basis == "bdds":
                if not groups[a["group_id"]].get(CASHFLOW_GROUP) or a["code"] not in CASHFLOW_ARTICLES:
                    raise Conflict("Выберите статью движения денег.")
                outflow = a["code"].endswith("_outflow")
                if any(amount not in (None, "0.00") and amount.startswith("-") != outflow for amount in row.months):
                    raise Conflict("В БДДС поступления вводятся со знаком плюс, выплаты со знаком минус.")
        budget = ExpenseBudget(
            organization_id=org_id,
            year=data.year,
            currency=data.currency,
            basis=data.basis,
            revision=data.expected_revision + 1,
            catalog_revision=current["revision"],
            actor=actor,
            evidence=data.evidence,
        )
        session.add(budget)
        await session.flush()
        for row in data.lines:
            a = articles[row.article_id]
            snap = (
                old_lines[row.article_id]["article_snapshot"]
                if not a["active"]
                else {**a, "group": groups[a["group_id"]]}
            )
            session.add(
                ExpenseBudgetLine(
                    organization_id=org_id,
                    budget_id=budget.id,
                    article_id=row.article_id,
                    months=row.months,
                    article_snapshot=snap,
                )
            )
        await session.flush()
        result = await budget_payload(session, budget)
    receipt = {
        "organization_id": org_id,
        "principal": actor,
        "kind": kind,
        "request_key": str(data.request_key),
        "command": command,
        "command_hash": checksum,
        "result": result,
        "result_digest": digest(result),
    }
    receipt["receipt_digest"] = digest(receipt)
    session.add(
        ExpenseCommandReceipt(
            organization_id=org_id,
            request_key=str(data.request_key),
            actor=actor,
            kind=kind,
            command_hash=checksum,
            receipt=receipt,
        )
    )
    service.audit(
        session,
        org_id,
        actor,
        "expense_" + kind,
        {"request_key": str(data.request_key), "receipt_digest": receipt["receipt_digest"]},
    )
    await session.flush()
    return receipt


async def approve(session, org_id, actor, data):
    """Create an immutable approval receipt for one exact latest draft.

    Approval is deliberately a separate append-only fact.  The budget row
    remains a draft so historical versions never change after approval.
    """
    await service.lock_organization(session, org_id)
    command = data.model_dump(mode="json")
    checksum = digest(command)
    prior = await session.scalar(
        select(ExpenseCommandReceipt).where(
            ExpenseCommandReceipt.organization_id == org_id,
            ExpenseCommandReceipt.request_key == str(data.request_key),
        )
    )
    if prior:
        if prior.actor != actor or prior.kind != "budget_approval" or prior.command_hash != checksum:
            raise Conflict("UUID уже использован другой командой или пользователем")
        receipt = verified_receipt(prior)
        if receipt.get("command") != command:
            raise Conflict("Сохранённая квитанция не прошла проверку целостности")
        return receipt

    budget = await session.scalar(
        select(ExpenseBudget).where(
            ExpenseBudget.organization_id == org_id,
            ExpenseBudget.id == data.budget_id,
            ExpenseBudget.revision == data.expected_revision,
            ExpenseBudget.state == "draft",
        )
    )
    if budget is None:
        raise Conflict("Версия бюджета не найдена или уже устарела")
    latest_id = await session.scalar(
        select(ExpenseBudget.id)
        .where(
            ExpenseBudget.organization_id == org_id,
            ExpenseBudget.year == budget.year,
            ExpenseBudget.currency == budget.currency,
            ExpenseBudget.basis == budget.basis,
        )
        .order_by(ExpenseBudget.revision.desc())
        .limit(1)
    )
    if latest_id != budget.id:
        raise Conflict("Утвердить можно только последнюю версию бюджета")
    if await session.scalar(
        select(ExpenseBudgetApproval.id).where(
            ExpenseBudgetApproval.organization_id == org_id,
            ExpenseBudgetApproval.budget_id == budget.id,
        )
    ):
        raise Conflict("Эта версия бюджета уже утверждена")

    snapshot = await budget_payload(session, budget)
    approved_at = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    approval_body = {
        "budget_id": budget.id,
        "budget_revision": budget.revision,
        "approved_by": actor,
        "approved_at": approved_at.isoformat(),
        "evidence": data.evidence,
        "budget": snapshot,
    }
    approval_digest = digest(approval_body)
    approval = ExpenseBudgetApproval(
        organization_id=org_id,
        budget_id=budget.id,
        budget_revision=budget.revision,
        actor=actor,
        evidence=data.evidence,
        request_key=str(data.request_key),
        budget_snapshot=snapshot,
        approval_digest=approval_digest,
        approved_at=approved_at,
    )
    session.add(approval)
    await session.flush()
    result = {**approval_body, "approval_digest": approval_digest}
    receipt = {
        "organization_id": org_id,
        "principal": actor,
        "kind": "budget_approval",
        "request_key": str(data.request_key),
        "command": command,
        "command_hash": checksum,
        "result": result,
        "result_digest": digest(result),
    }
    receipt["receipt_digest"] = digest(receipt)
    session.add(
        ExpenseCommandReceipt(
            organization_id=org_id,
            request_key=str(data.request_key),
            actor=actor,
            kind="budget_approval",
            command_hash=checksum,
            receipt=receipt,
        )
    )
    service.audit(
        session,
        org_id,
        actor,
        "expense_budget_approval",
        {"request_key": str(data.request_key), "receipt_digest": receipt["receipt_digest"]},
    )
    await session.flush()
    return receipt


async def change_catalog(session, org_id, current, data):
    async def add_group(code, title, **markers):
        row = ExpenseGroup(organization_id=org_id, code=code, title=title, **markers)
        session.add(row)
        await session.flush()
        return row

    if data.action == "template":
        if any(not any(group.get(marker) for marker in BUILTIN_GROUPS) for group in current["groups"]):
            raise Conflict("Шаблон доступен только для пустого справочника")
        for group in TEMPLATE:
            row = await add_group(group["code"], group["title"])
            session.add_all(
                [
                    ExpenseArticle(organization_id=org_id, group_id=row.id, **a)
                    for a in group["articles"]
                ]
            )
    elif data.action in BUDGET_TEMPLATES:
        key, title, articles = BUDGET_TEMPLATES[data.action]
        if any(g.get(key) for g in current["groups"]):
            raise Conflict("Статьи этого бюджета уже настроены")
        if any(g["code"] == key for g in current["groups"]) or any(
            a["code"] in articles for a in current["articles"]
        ):
            raise Conflict("Код статьи или группы уже занят в справочнике")
        group = await add_group(key, title, **{key: True})
        session.add_all(
            ExpenseArticle(organization_id=org_id, group_id=group.id, code=code, title=title)
            for code, title in articles.items()
        )
    elif data.action == "create_group":
        if data.code in BUILTIN_GROUPS or any(g["code"] == data.code for g in current["groups"]):
            raise Conflict("Код группы уже существует, включая архив")
        await add_group(data.code, data.title)
    elif data.action == "create_article":
        if not any(
            g["id"] == data.group_id and g["active"] and not any(g.get(key) for key in BUILTIN_GROUPS)
            for g in current["groups"]
        ):
            raise Conflict("Группа недоступна в выбранной организации")
        if data.code in BUILTIN_ARTICLES or any(a["code"] == data.code for a in current["articles"]):
            raise Conflict("Код статьи уже существует, включая архив")
        session.add(
            ExpenseArticle(
                organization_id=org_id, group_id=data.group_id, code=data.code, title=data.title
            )
        )
    else:
        model = ExpenseGroup if data.action == "archive_group" else ExpenseArticle
        row = await session.scalar(
            select(model).where(model.organization_id == org_id, model.id == data.target_id)
        )
        if row is None or not row.active:
            raise Conflict("Объект отсутствует или уже архивирован")
        group_id = row.id if model is ExpenseGroup else row.group_id
        if any(g["id"] == group_id and any(g.get(key) for key in BUILTIN_GROUPS) for g in current["groups"]):
            raise Conflict("Встроенные статьи используются для сверки бюджета с отчётами")
        if model is ExpenseGroup and any(
            a["group_id"] == row.id and a["active"] for a in current["articles"]
        ):
            raise Conflict("Сначала архивируйте активные статьи группы")
        row.active = False


def envelope(org_id, actor, payload):
    result = {"organization_id": org_id, "principal": actor, **payload}
    return {**result, "digest": digest(result)}


TEMPLATE = [
    {
        "code": "communications",
        "title": "Связь",
        "articles": [
            {"code": "mobile", "title": "Мобильная связь"},
            {"code": "fixed", "title": "Стационарная связь"},
            {"code": "internet", "title": "Интернет"},
        ],
    },
    {
        "code": "post",
        "title": "Почтовые услуги",
        "articles": [
            {"code": "mail", "title": "Отправка корреспонденции"},
            {"code": "mail_subscription", "title": "Абонемент и доставка почты"},
        ],
    },
    {
        "code": "premises",
        "title": "Помещения",
        "articles": [
            {"code": "office_rent", "title": "Аренда офиса"},
            {"code": "warehouse_rent", "title": "Аренда склада"},
            {"code": "utilities", "title": "Коммунальные услуги"},
        ],
    },
    {
        "code": "office",
        "title": "Обеспечение офиса",
        "articles": [
            {"code": "water", "title": "Питьевая вода"},
            {"code": "food", "title": "Кофе и продукты"},
            {"code": "forms", "title": "Бланки ТН/ТТН"},
            {"code": "stationery", "title": "Канцелярские товары"},
        ],
    },
    {
        "code": "it",
        "title": "ИТ и оргтехника",
        "articles": [
            {"code": "equipment_service", "title": "Обслуживание и расходные материалы оргтехники"},
            {"code": "backup", "title": "Резервное копирование и хранение данных"},
        ],
    },
    {
        "code": "delivery",
        "title": "Логистика продаж",
        "articles": [{"code": "customer_delivery", "title": "Доставка покупателям"}],
    },
]
