"""Consume an exact, server-validated expense from the durable internal outbox."""

from datetime import date
from decimal import Decimal
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from pydantic import Field, ValidationError
from sqlalchemy import String, and_, case, cast, false, func, literal, or_, select
from sqlalchemy.dialects.postgresql import JSONB

from core.domain.models import AuditLog, OutboxEvent
from core.domain.reference import Currency
from core.services import nbrb
from modules.accounting import late_cost_commands, late_material_cost, late_pool_cost, service
from modules.accounting.closing_commands import checksum
from modules.accounting.expense_models import ExpenseArticle
from modules.accounting.expenses import active_expense_articles
from modules.accounting.late_cost_posting import ExcludedCost, ExpenseAccounts
from modules.accounting.late_cost_preview import _converted, period_expense_rows_byn, preview
from modules.accounting.late_cost_receipts import (
    LateCostCommand,
    MaterialLateCostCommand,
    PoolLateCostCommand,
    verify_receipt,
)
from modules.accounting.models import (
    Account,
    Audit,
    Entry,
    LateCostReceipt,
    Period,
    Policy,
    SourceControl,
)
from modules.accounting.onec_ledger_replay import guard_native_expense
from modules.accounting.schemas import (
    DocumentPostingPolicyInput,
    Input,
    LateCostConversionInput,
    LateCostPreviewInput,
)

EVENT_TYPE = "procurement.additional_expense.ready"
REGISTRATION_EVENT = "procurement.additional_expense.registered"
POLICY_EVENT = "accounting.additional_expense.policy_changed"
ACCOUNT_EVENT = "accounting.additional_expense.account_changed"
CURRENCY_REFERENCE_EVENT = "reference.ref_currency.changed"
CURRENCY_REFERENCE_DEPENDENCY = "currency_reference"
POLICY_DEPENDENCY = "expense_posting_policy"
POLICY_HOLD_REASON = "Правила учёта изменились или ещё не подтверждены."
INPUT_VAT_ACCOUNT_DEPENDENCY = "expense_input_vat_account"
INPUT_VAT_ACCOUNT_HOLD_REASON = "В учётной политике не указан счёт входного НДС."
COST_ALLOCATION_DEPENDENCY = "expense_cost_allocation"
COST_ALLOCATION_HOLD_REASON = "В учётной политике не выбрана база распределения складских расходов."
ITEMIZED_COST_METHOD_HOLD_REASON = "Для построчных складских расходов выберите ФИФО или средневзвешенную себестоимость."
SUPPLIER_SETTLEMENT_HOLD_REASON = "В учётной политике не указан счёт расчётов с поставщиком."
ACTOR = "system:additional-expense-auto"
ACCOUNT_RECOVERY = "additional_expense_account_checked"
ARTICLE_POLICY_RECOVERY = "additional_expense_article_policy_checked"
LEGACY_ACCOUNT_RECOVERY = "additional_expense_legacy_account_checked"
REGISTRATION_RECOVERY = "additional_expense_registration_checked"
CURRENCY_RECOVERY = "additional_expense_currency_checked"
QUOTE_RECOVERY = "additional_expense_quote_checked"
LEGACY_ACCOUNT_BATCH = 25
REGISTRATION_RECOVERY_BATCH = 25
REGISTRATION_RECOVERY_INTERVAL_SECONDS = 300
QUEUE_UNCONFIRMED = "Для этой версии акта нет подтверждённого задания на проведение."


class ReadyExpense(Input):
    """This snapshot is produced by a trusted server adapter, outside the public API."""

    organization_id: int = Field(gt=0, le=2147483647, strict=True)
    expense_id: int = Field(gt=0, le=2147483647, strict=True)
    source_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    command: LateCostCommand


class RegisteredExpense(Input):
    organization_id: int = Field(gt=0, le=2147483647, strict=True)
    expense_id: int = Field(gt=0, le=2147483647, strict=True)
    version: int = Field(gt=0, strict=True)
    source_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    posting_date: date


class RatePending(service.AccountingError):
    def __init__(self, currency, rate_date):
        super().__init__(f"Ожидается курс НБРБ {currency} на {rate_date:%d.%m.%Y}.")
        self.currency = currency
        self.rate_date = rate_date


class MissingArticleAccounts(service.AccountingError):
    def __init__(self, missing_articles, required_articles):
        self.required_articles = sorted(required_articles)
        missing = sorted(missing_articles)
        if len(missing) == 1:
            message = f"Для статьи расходов №{missing[0]} не настроен счёт учёта."
        else:
            numbers = ", ".join(f"№{article_id}" for article_id in missing)
            message = f"Не настроены счета учёта для статей расходов {numbers}."
        super().__init__(message)


class MissingInputVatAccount(service.AccountingError):
    pass


async def _active_articles(session, org, articles):
    query = active_expense_articles(session, org).with_only_columns(ExpenseArticle.id)
    return set(await session.scalars(query.where(ExpenseArticle.id.in_(articles))))


async def validate_settings(session, org, on, rules):
    if not rules.additional_expense_accounts:
        return
    article_ids = {int(key) for key in rules.additional_expense_accounts}
    if await _active_articles(session, org, article_ids) != article_ids:
        raise service.AccountingError("Настройка дополнительных расходов содержит недоступную статью.")
    accounts = await service.accounts_on(session, org, on)
    for code in set(rules.additional_expense_accounts.values()):
        account = accounts.get(code)
        if (account is None or code.split(".")[0] not in {"44", "90", "91"} or account.cash
                or account.quantity_tracking or account.category != "expense"):
            raise service.AccountingError(f"Счёт {code} нельзя использовать для расходов периода.")


def _recognition_date(document):
    return date.fromisoformat((document.get("late_recognition") or {}).get("recognize_on", document["operation_date"]))


def _effective_posting_date(document):
    recognized = _recognition_date(document)
    if document.get("late_recognition"):
        return recognized
    dated = date.fromisoformat(document["document_date"])
    if dated.replace(day=1) == recognized.replace(day=1):
        return max(recognized, dated)
    return recognized


async def enqueue_registration(session, services, org, expense_id, version):
    if session.get_bind().dialect.name != "postgresql":
        return
    source = await services.procurement_source.additional_expense_source(session, org, expense_id, version)
    registration = _registration_from_source(source)
    services.event_bus.emit(session, REGISTRATION_EVENT, registration.model_dump(mode="json"))


def _registration_from_source(source):
    # Keep the v1 event stable for exact replay. Posting uses the authenticated primary dates.
    return RegisteredExpense(
        organization_id=source["organization_id"], expense_id=source["expense_id"], version=source["version"],
        source_digest=checksum(source), posting_date=_recognition_date(source["document"]),
    )


def _different_registration_origin(payload, event_id):
    origin = OutboxEvent.__table__.alias("held_registration_origin")
    return select(origin.c.id).where(
        cast(origin.c.id, String) == event_id,
        origin.c.event_type == REGISTRATION_EVENT, origin.c.version == 1,
        *(origin.c.payload[key].as_string() == payload[key].as_string()
          for key in ("organization_id", "expense_id", "version")),
        cast(origin.c.payload, JSONB).is_distinct_from(cast(payload, JSONB)),
    ).correlate_except(origin).exists()


async def registration_status(session, org, expense_id, version, *, require_evidence=False, procurement=None, source=None):
    if session.get_bind().dialect.name != "postgresql":
        return None if require_evidence else {"state": "queued", "reason": None}
    if source is None and procurement is not None:
        try:
            source = await procurement.additional_expense_source(session, org, expense_id, version)
        except (ValueError, HTTPException):
            pass
    registered = bool(source and source["document"].get("registration"))
    registration = _registration_from_source(source) if registered else None
    expected_payload = literal(registration.model_dump(mode="json"), type_=JSONB) if registered else None
    exact = cast(OutboxEvent.payload, JSONB) == expected_payload if registered else false()
    # Only a verified newer registration can supersede the same revision's hold.
    registrations = select(OutboxEvent).where(
        OutboxEvent.event_type == REGISTRATION_EVENT, OutboxEvent.version == 1,
        # JSONB also considers numeric 1.0 equal to integer 1.
        OutboxEvent.payload["organization_id"].as_string() == str(org),
        OutboxEvent.payload["expense_id"].as_string() == str(expense_id),
        OutboxEvent.payload["version"].as_string() == str(version),
        exact,
    )
    pending = registrations.with_only_columns(OutboxEvent.id).where(OutboxEvent.processed_at.is_(None))
    event_id = Audit.detail["event_id"]
    different = (_different_registration_origin(expected_payload, event_id.as_string()) if registered else false())
    retry_pending = pending.where(or_(OutboxEvent.id > event_id.as_integer(), different)).correlate(Audit).exists()
    holds = select(Audit.detail).where(
        Audit.organization_id == org, Audit.action == "additional_expense_auto_held",
        Audit.actor == ACTOR, Audit.detail["expense_id"].as_integer() == expense_id,
        Audit.detail["version"].as_integer() == version, ~retry_pending,
    )
    if registered:
        holds = holds.order_by(different)
    hold = await session.scalar(holds.order_by(Audit.id.desc()).limit(1))
    if hold is not None:
        dependency = hold.get("dependency")
        quote_pending = isinstance(dependency, dict) and dependency.get("kind") == "nbrb_quote"
        result = {"state": "waiting" if quote_pending else "held", "reason": hold["reason"]}
        if require_evidence and quote_pending:
            origin = await session.scalar(registrations.where(
                OutboxEvent.id == hold.get("event_id"), OutboxEvent.processed_at.is_not(None),
            ))
            if origin is not None:
                retry = pending.where(OutboxEvent.id > origin.id)
                if await _rate_wait_active(session, origin, dependency, retry, _effective_posting_date(source["document"])):
                    result["rate_pending"] = True
        return result
    if await session.scalar(select(pending.exists())):
        return {"state": "queued", "reason": None}
    if registered or not require_evidence:
        return {"state": "held", "reason": QUEUE_UNCONFIRMED}
    return None


async def _rate_wait_active(session, origin, dependency, retry, posting_on):
    # The worker records this dependency after verifying the immutable source
    # by digest and saving the quote request alongside the hold.
    currency = dependency.get("currency")
    if not isinstance(currency, str) or currency == "BYN":
        return False
    try:
        registration = RegisteredExpense.model_validate(origin.payload)
        raw_date = dependency.get("rate_date")
        rate_date = date.fromisoformat(raw_date)
        if raw_date != rate_date.isoformat() or currency != nbrb.validate(currency, rate_date):
            return False
        quote = await nbrb.cached_quote(session, currency, rate_date)
    except (ValueError, TypeError, nbrb.RateUnavailable):
        return False
    policy = await session.scalar(select(Policy).where(
        Policy.organization_id == registration.organization_id, Policy.effective_from <= posting_on,
    ).order_by(Policy.effective_from.desc(), Policy.id.desc()).limit(1))
    if (policy is None or not policy.normative_verified
            or (policy.document_posting or {}).get("auto_post_additional_expenses") is not True):
        return False
    if quote is None:
        return True
    notification = _pending_quote_notification(currency, raw_date, quote["audit_id"], origin.id)
    retry = retry.where(
        OutboxEvent.payload["source_digest"].as_string() == registration.source_digest,
        OutboxEvent.payload["posting_date"].as_string() == registration.posting_date.isoformat(),
    )
    # The relay replaces the notification with a registration retry in one transaction.
    return bool(await session.scalar(select(notification.exists() | retry.exists())))


def _pending_quote_notification(currency, rate_date, quote_id, origin_id):
    notification = OutboxEvent.__table__.alias("pending_quote_notification")
    return select(notification.c.id).where(
        notification.c.event_type == nbrb.QUOTE_AVAILABLE, notification.c.version == 1,
        notification.c.id > origin_id,
        notification.c.processed_at.is_(None), notification.c.payload["currency"].as_string() == currency,
        notification.c.payload["rate_date"].as_string() == rate_date,
        func.jsonb_typeof(cast(notification.c.payload["audit_id"], JSONB)) == "number",
        notification.c.payload["audit_id"].as_string() == cast(quote_id, String),
    )


async def _queued_event(payload, ctx, types):
    if ctx is None or type(ctx.event_id) is not int or ctx.session.get_bind().dialect.name != "postgresql":
        return None
    event = await ctx.session.get(OutboxEvent, ctx.event_id)
    if (event is not None and event.event_type in types and event.version == 1
            and event.processed_at is None and event.payload == payload):
        return event


async def on_policy_changed(payload, ctx):
    event = await _queued_event(payload, ctx, {POLICY_EVENT})
    if event is None:
        return
    session = ctx.session
    org, policy_id = payload.get("organization_id"), payload.get("policy_id")
    if any(type(value) is not int or value <= 0 for value in (org, policy_id)):
        return
    policy = await session.get(Policy, policy_id)
    if (policy is None or policy.organization_id != org or not policy.normative_verified
            or (policy.document_posting or {}).get("auto_post_additional_expenses") is not True):
        return
    await service.lock_organization(session, org)
    # Only a quote for the saved currency and date can resolve this wait.
    dependency = Audit.detail["dependency"]
    dependency_kind = dependency["kind"].as_string()
    article_accounts = policy.document_posting.get("additional_expense_accounts", {})
    purchase = policy.document_posting.get("purchase")
    has_input_vat_account = isinstance(purchase, dict) and isinstance(purchase.get("vat_account"), str)
    purchase_settings = literal(purchase, type_=JSONB)
    currency_settings = literal(policy.currency_revaluation, type_=JSONB)
    allocation_settings = literal(policy.late_cost_allocation, type_=JSONB)
    legacy_article = func.substring(
        Audit.detail["reason"].as_string(), r"^Для статьи расходов №([0-9]+) не настроен счёт учёта\.$",
    )
    matching_article_accounts = or_(
        and_(dependency_kind == "expense_article_accounts",
             _article_accounts_cover_hold(literal(article_accounts, type_=JSONB))),
        and_(dependency_kind.is_distinct_from("expense_article_accounts"),
             or_(legacy_article.is_(None), legacy_article.in_(list(article_accounts)))),
    )
    posting_on = _held_posting_on()
    superseded = select(Policy.id).where(
        Policy.organization_id == org, Policy.effective_from > policy.effective_from,
        func.to_char(Policy.effective_from, "YYYY-MM-DD") <= posting_on,
    ).correlate(OutboxEvent).exists()
    await _resume_held(ctx, event, SourceControl.organization_id == org,
                       dependency_kind.is_distinct_from("nbrb_quote"),
                       dependency_kind.is_distinct_from(CURRENCY_REFERENCE_DEPENDENCY),
                       or_(has_input_vat_account, ~_waiting_for_input_vat_account()),
                       or_(~_waiting_for_supplier_settlement(),
                           _supplier_settlement(purchase_settings).is_not(None)),
                       or_(~_waiting_for_foreign_supplier_account(),
                           _foreign_supplier_account_available(purchase_settings, currency_settings)),
                       or_(~_waiting_for_cost_allocation(),
                           and_(_cost_allocation_configured(allocation_settings, literal(policy.inventory_method)),
                                ~_held_period_closed())),
                       matching_article_accounts, posting_on >= policy.effective_from.isoformat(), ~superseded)


def _waiting_for_input_vat_account():
    kind = Audit.detail["dependency"]["kind"].as_string()
    reason = Audit.detail["reason"].as_string()
    return or_(
        kind.is_not_distinct_from(INPUT_VAT_ACCOUNT_DEPENDENCY),
        and_(kind.is_(None), reason.is_not_distinct_from(INPUT_VAT_ACCOUNT_HOLD_REASON)),
    )


def _waiting_for_cost_allocation():
    kind = Audit.detail["dependency"]["kind"].as_string()
    reason = Audit.detail["reason"].as_string()
    return or_(
        kind.is_not_distinct_from(COST_ALLOCATION_DEPENDENCY),
        and_(kind.is_(None), func.coalesce(reason.in_((
            "Expense pool needs an explicit supported valuation and allocation policy",
            "Late-cost allocation method is not configured in this policy",
            "Itemized inventory expenses require their reviewed pool posting",
        )), false())),
    )


def _cost_allocation_configured(rule, method):
    return and_(
        rule["basis"].as_string().in_(("quantity", "received_value")),
        rule["rounding"].as_string() == "largest_remainder_cent",
        or_(method != "specific", _saved_expense_value("expense_scope").is_distinct_from("itemized_inventory")),
    )


def _waiting_for_supplier_settlement():
    return Audit.detail["reason"].as_string().is_not_distinct_from(SUPPLIER_SETTLEMENT_HOLD_REASON)


def _waiting_for_foreign_supplier_account():
    return Audit.detail["reason"].as_string().is_not_distinct_from(late_cost_commands.FOREIGN_SUPPLIER_ACCOUNT_REQUIRED)


def _saved_expense_value(path):
    from modules.procurement.additional_expenses import (
        AdditionalExpenseDocument,
        AdditionalExpenseRevision,
    )

    return select(AdditionalExpenseRevision.document[path].as_string()).join(
        AdditionalExpenseDocument, AdditionalExpenseDocument.id == AdditionalExpenseRevision.expense_id,
    ).where(
        AdditionalExpenseDocument.organization_id == SourceControl.organization_id,
        AdditionalExpenseRevision.expense_id == Audit.detail["expense_id"].as_integer(),
        AdditionalExpenseRevision.version == SourceControl.version,
    ).correlate(Audit, SourceControl).scalar_subquery()


def _later_document_in_registration_month():
    queued_date = OutboxEvent.payload["posting_date"].as_string()
    document_date = _saved_expense_value("document_date")
    return and_(
        queued_date == _saved_expense_value("operation_date"),
        document_date > queued_date,
        func.substr(document_date, 1, 7) == func.substr(queued_date, 1, 7),
    )


def _held_posting_on():
    # Old holds preceded recording the effective date. Read the same saved revision as the posting worker.
    verified_date = Audit.detail["effective_posting_date"].as_string()
    queued_date = OutboxEvent.payload["posting_date"].as_string()
    return func.coalesce(verified_date, case(
        (_later_document_in_registration_month(), _saved_expense_value("document_date")),
        else_=queued_date,
    ))


def _supplier_settlement(purchase):
    # Older holds saved the reason but not the supplier. Select it from the immutable revision being retried.
    supplier = _saved_expense_value(("registration", "supplier_id"))
    default = func.jsonb_extract_path(purchase, "default_settlement_account")
    override = func.jsonb_extract_path(purchase, "settlement_by_supplier", supplier)
    return case((func.jsonb_typeof(override) == "string", override),
                (func.jsonb_typeof(default) == "string", default))


def _foreign_supplier_account_available(purchase, currency_settings):
    account = _supplier_settlement(purchase)
    monetary = func.jsonb_extract_path(currency_settings, "monetary_accounts")
    return monetary.bool_op("@>")(func.jsonb_build_array(account))


def _article_accounts_cover_hold(accounts):
    configured = cast(accounts, JSONB)
    required = cast(Audit.detail["dependency"]["required_article_ids"], JSONB)
    ids = case((func.jsonb_typeof(required) == "array", required), else_=literal([], type_=JSONB))
    articles = func.jsonb_array_elements(ids).table_valued("value")
    article = cast(articles.c.value, JSONB)
    missing = select(articles.c.value).where(
        or_(func.jsonb_typeof(article) != "number",
            ~func.coalesce(configured.has_key(cast(article, String)), false())),
    ).correlate(Audit, Policy).exists()
    return and_(func.jsonb_typeof(configured) == "object", func.jsonb_array_length(ids) > 0, ~missing)


def _matches_policy_hold():
    posting_on = _held_posting_on()
    newer = Policy.__table__.alias("newer_policy")
    superseded = select(newer.c.id).where(
        newer.c.organization_id == Policy.organization_id, newer.c.effective_from > Policy.effective_from,
        func.to_char(newer.c.effective_from, "YYYY-MM-DD") <= posting_on,
    ).correlate(Policy, OutboxEvent).exists()
    policy = cast(Policy.document_posting, JSONB)
    kind = Audit.detail["dependency"]["kind"].as_string()
    return and_(
        Policy.organization_id == SourceControl.organization_id, Policy.normative_verified.is_(True),
        policy["auto_post_additional_expenses"] == literal(True, type_=JSONB),
        func.to_char(Policy.effective_from, "YYYY-MM-DD") <= posting_on, ~superseded,
        or_(
            kind == POLICY_DEPENDENCY,
            # Older holds on the same registration recorded only the reason.
            and_(kind.is_(None), Audit.detail["reason"].as_string() == POLICY_HOLD_REASON),
            and_(
                _waiting_for_input_vat_account(),
                func.jsonb_typeof(policy["purchase"]["vat_account"]) == "string",
            ),
            and_(_waiting_for_supplier_settlement(), _supplier_settlement(policy["purchase"]).is_not(None)),
            and_(_waiting_for_foreign_supplier_account(),
                 _foreign_supplier_account_available(policy["purchase"], cast(Policy.currency_revaluation, JSONB))),
            and_(_waiting_for_cost_allocation(),
                 _cost_allocation_configured(cast(Policy.late_cost_allocation, JSONB), Policy.inventory_method)),
            and_(kind == "expense_article_accounts",
                 _article_accounts_cover_hold(policy["additional_expense_accounts"])),
        ),
    )


async def on_account_changed(payload, ctx):
    event = await _queued_event(payload, ctx, {ACCOUNT_EVENT})
    if event is None:
        return
    org, account_id = payload.get("organization_id"), payload.get("account_id")
    if any(type(value) is not int or value <= 0 for value in (org, account_id)):
        return
    await service.lock_organization(ctx.session, org)
    matching_account = select(Account.id).where(
        Account.id == account_id, Account.organization_id == org, _matches_account_hold(),
    ).correlate(Audit, OutboxEvent, SourceControl).exists()
    await _resume_held(ctx, event, matching_account)


def _matches_account_hold():
    required = Audit.detail["required_account"]
    available_dimensions = cast(required["available_dimensions"], JSONB)
    dimensions_match = or_(available_dimensions.is_(None),
                           cast(Account.required_dimensions, JSONB).contained_by(available_dimensions))
    posting_on = _held_posting_on()
    newer = Account.__table__.alias("newer_account")
    superseded = select(newer.c.id).where(
        newer.c.organization_id == Account.organization_id, newer.c.code == Account.code,
        newer.c.valid_from > Account.valid_from,
        func.to_char(newer.c.valid_from, "YYYY-MM-DD") <= posting_on,
    ).correlate(Account, OutboxEvent).exists()
    return and_(
        Account.organization_id == SourceControl.organization_id, Account.cash.is_(False),
        required["code"].as_string() == Account.code,
        required["category"].as_string() == Account.category,
        required["quantity_tracking"].as_boolean() == Account.quantity_tracking,
        or_(required["currency_tracking"].as_boolean().is_distinct_from(True), Account.currency_tracking),
        dimensions_match, func.to_char(Account.valid_from, "YYYY-MM-DD") <= posting_on, ~superseded,
    )


async def on_quote_available(payload, ctx):
    event = await _queued_event(payload, ctx, {nbrb.QUOTE_AVAILABLE})
    if event is None:
        return
    try:
        currency, raw_date, audit_id = (payload.get(name) for name in ("currency", "rate_date", "audit_id"))
        if type(audit_id) is not int or audit_id <= 0:
            return
        rate_date = date.fromisoformat(raw_date)
        if raw_date != rate_date.isoformat():
            return
        quote = await nbrb.cached_quote(ctx.session, currency, rate_date)
    except (ValueError, TypeError):
        return
    if quote is None or quote["audit_id"] != audit_id:
        return
    # Reissued notifications share this evidence. Check pending retries after the preceding delivery commits.
    evidence = await ctx.session.scalar(select(AuditLog.id).where(AuditLog.id == audit_id).with_for_update())
    if evidence is None:
        return
    dependency = Audit.detail["dependency"]
    await _resume_held(ctx, event, dependency["kind"].as_string() == "nbrb_quote",
                       dependency["currency"].as_string() == quote["currency"],
                       dependency["rate_date"].as_string() == quote["date"])


async def _currency_state_with_lock(session, code, *, shared):
    return await session.scalar(select(Currency.is_active).where(Currency.code == code)
                                .with_for_update(read=shared))


async def on_currency_reference_changed(payload, ctx):
    event = await _queued_event(payload, ctx, {CURRENCY_REFERENCE_EVENT})
    if event is None or payload.get("ref_key") != "core.currencies":
        return
    hint, entity = payload.get("value_hint"), payload.get("entity_ref")
    if (payload.get("action") not in {"update", "bulk_upsert"}
            or not isinstance(hint, str) or "is_active" not in hint.split(",")):
        return
    if not isinstance(entity, str) or not entity.startswith("ref_currency:"):
        return
    code = entity.removeprefix("ref_currency:")
    session = ctx.session
    if not code or code == "BYN" or await _currency_state_with_lock(session, code, shared=False) is not True:
        return
    await _resume_held(ctx, event, ~_held_period_closed(), _held_currency_code() == code)


def _held_currency_code():
    dependency = Audit.detail["dependency"]
    kind = dependency["kind"].as_string()
    return case(
        (kind == CURRENCY_REFERENCE_DEPENDENCY, dependency["currency"].as_string()),
        (kind.is_(None), func.substring(Audit.detail["reason"].as_string(),
                                        r"^Unknown or inactive FX currency: ([A-Z]{3})$")),
    )


def _held_period_closed():
    return select(Period.id).where(
        Period.organization_id == Audit.organization_id, Period.closed.is_(True),
        Period.month >= func.substr(OutboxEvent.payload["posting_date"].as_string(), 1, 7),
    ).correlate(Audit, OutboxEvent).exists()


def _held_registrations(*filters):
    """Select the latest hold for an exact, still unposted registration."""
    payload_org = OutboxEvent.payload["organization_id"].as_string()
    expense_id = OutboxEvent.payload["expense_id"].as_string()
    version = OutboxEvent.payload["version"].as_string()
    source_id = literal("procurement:additional-expense:") + expense_id
    newer = Audit.__table__.alias("newer_hold")
    latest = ~select(newer.c.id).where(
        newer.c.organization_id == Audit.organization_id, newer.c.action == "additional_expense_auto_held",
        newer.c.actor == ACTOR, newer.c.detail["expense_id"].as_string() == expense_id,
        newer.c.detail["version"].as_string() == version, newer.c.id > Audit.id,
        ~_different_registration_origin(OutboxEvent.payload, newer.c.detail["event_id"].as_string()),
    ).correlate(OutboxEvent, Audit).exists()
    pending = OutboxEvent.__table__.alias("pending_registration")
    # A damaged copy can share the three identifiers without representing this posting.
    already_queued = select(pending.c.id).where(
        pending.c.event_type == REGISTRATION_EVENT, pending.c.version == 1,
        pending.c.processed_at.is_(None),
        pending.c.payload["organization_id"].as_string() == payload_org,
        pending.c.payload["expense_id"].as_string() == expense_id,
        pending.c.payload["version"].as_string() == version,
        cast(pending.c.payload, JSONB) == cast(OutboxEvent.payload, JSONB),
    ).correlate(OutboxEvent).exists()
    return (select(OutboxEvent.payload, OutboxEvent.id).select_from(OutboxEvent)
        .join(Audit, (cast(Audit.organization_id, String) == payload_org)
              & (Audit.detail["event_id"].as_string() == cast(OutboxEvent.id, String)))
        .join(SourceControl, (SourceControl.organization_id == Audit.organization_id) & (SourceControl.source == source_id))
        .where(OutboxEvent.event_type == REGISTRATION_EVENT, OutboxEvent.version == 1,
               OutboxEvent.processed_at.is_not(None), cast(SourceControl.version, String) == version,
               SourceControl.entry_id.is_(None), Audit.detail["expense_id"].as_string() == expense_id,
               Audit.detail["version"].as_string() == version, Audit.action == "additional_expense_auto_held",
               Audit.actor == ACTOR, latest, ~already_queued, *filters))


async def _resume_held(ctx, event, *filters):
    procurement = getattr(ctx.services, "procurement_source", None)
    if procurement is None:
        return
    candidates = _held_registrations(OutboxEvent.id < event.id, *filters).with_only_columns(OutboxEvent.payload)
    for raw in await ctx.session.scalars(candidates):
        registration = await _verified_registration(ctx.session, procurement, raw)
        if registration is not None:
            ctx.services.event_bus.emit(ctx.session, REGISTRATION_EVENT, registration.model_dump(mode="json"))


def legacy_account_recovery_tick():
    """Drain one organization and a bounded batch per tick on application startup."""
    finished = False

    async def tick(session, services):
        nonlocal finished
        if not finished and session.get_bind().dialect.name == "postgresql":
            finished = not await _recover_legacy_account_holds(session, services)

    return tick


async def _recover_legacy_account_holds(session, services):
    reason = Audit.detail["reason"].as_string()
    analytics_failure = reason.regexp_match(r"^Account [0-9]+(\.[0-9]+)*: missing analytics \[")
    currency_failure = reason.regexp_match(r"^Account 60(\.[0-9]+)* does not support foreign currency$")
    prior = Audit.__table__.alias("legacy_account_checked")
    checked = select(prior.c.id).where(
        prior.c.organization_id == Audit.organization_id, prior.c.actor == ACTOR,
        prior.c.action == LEGACY_ACCOUNT_RECOVERY,
        prior.c.detail["expense_id"].as_string() == Audit.detail["expense_id"].as_string(),
        prior.c.detail["version"].as_string() == Audit.detail["version"].as_string(),
        prior.c.detail["source_digest"].as_string().is_not_distinct_from(OutboxEvent.payload["source_digest"].as_string()),
        prior.c.detail["missing_analytics"].as_boolean().is_(True) == analytics_failure,
        prior.c.detail["missing_currency_tracking"].as_boolean().is_(True) == currency_failure,
    ).correlate(Audit, OutboxEvent).exists()
    candidates = _held_registrations(
        Audit.detail["required_account"].as_string().is_(None),
        or_(reason == "Cash movement needs a cash-flow activity",
            reason.regexp_match(r"^Account [0-9]+(\.[0-9]+)*: quantity tracking mismatch$"),
            analytics_failure, currency_failure),
        ~checked, ~_held_period_closed(),
    ).order_by(Audit.id)
    org = await session.scalar(candidates.with_only_columns(Audit.organization_id).limit(1))
    if org is None:
        return False
    # Re-read after acquiring the same lock as posting and account changes.
    await service.lock_organization(session, org)
    batch = (await session.execute(candidates.add_columns(analytics_failure, currency_failure).where(
        Audit.organization_id == org,
    ).limit(LEGACY_ACCOUNT_BATCH))).all()
    for raw, event_id, missing_analytics, missing_currency_tracking in batch:
        verified = await _verified_registration(session, services.procurement_source, raw)
        if verified is not None:
            services.event_bus.emit(session, REGISTRATION_EVENT, verified.model_dump(mode="json"))
        service.audit(session, org, ACTOR, LEGACY_ACCOUNT_RECOVERY, {
            "expense_id": raw["expense_id"], "version": raw["version"], "source_digest": raw.get("source_digest"),
            "origin_event_id": event_id, "queued": verified is not None,
            **({"missing_analytics": True} if missing_analytics else {}),
            **({"missing_currency_tracking": True} if missing_currency_tracking else {}),
        })
    # Even an empty locked batch can mean another worker just made progress.
    return True


async def _verified_registration(session, procurement, raw, *, currency=None, rate_date=None):
    try:
        registration = RegisteredExpense.model_validate(raw)
        source = await procurement.additional_expense_source(
            session, registration.organization_id, registration.expense_id, registration.version,
        )
        document = source["document"]
        if (document.get("registration") and (currency is None or document.get("currency") == currency)
                and (rate_date is None or document.get("operation_date") == rate_date)
                and raw == _registration_from_source(source).model_dump(mode="json")):
            return registration
    except HTTPException as exc:
        if exc.status_code >= 500:
            raise
    except (ValueError, KeyError, TypeError):
        pass
    return None


def registration_recovery_tick():
    """Check interrupted registrations on startup and periodically while running."""
    scan_through = None
    next_scan_at = None

    async def tick(session, services):
        nonlocal next_scan_at, scan_through
        if session.get_bind().dialect.name != "postgresql":
            return
        if next_scan_at is not None and monotonic() < next_scan_at:
            return
        # Each pass excludes registration copies created during that same pass.
        if scan_through is None:
            scan_through = await session.scalar(select(func.max(OutboxEvent.id))) or 0
        progressed = await _recover_restored_currency_holds(session, services)
        if not progressed:
            progressed = await _recover_available_quote_holds(session, services)
        if not progressed:
            progressed = await _recover_configuration_holds(
                session, services, Account, "account_id", ACCOUNT_EVENT, ACCOUNT_RECOVERY, _matches_account_hold(),
            )
        if not progressed:
            progressed = await _recover_configuration_holds(
                session, services, Policy, "policy_id", POLICY_EVENT, ARTICLE_POLICY_RECOVERY,
                _matches_policy_hold(),
            )
        if not progressed and not await _recover_acknowledged_registrations(session, services, scan_through):
            scan_through = None
            next_scan_at = monotonic() + REGISTRATION_RECOVERY_INTERVAL_SECONDS

    return tick


async def _recover_configuration_holds(session, services, model, id_field, event_type, action, matches):
    procurement = getattr(services, "procurement_source", None)
    if procurement is None:
        return False
    change = OutboxEvent.__table__.alias("processed_configuration_change")
    delivered = select(change.c.id).where(
        change.c.event_type == event_type, change.c.version == 1, change.c.processed_at.is_not(None),
        change.c.id > OutboxEvent.id,
        func.json_typeof(change.c.payload["organization_id"]) == "number",
        func.json_typeof(change.c.payload[id_field]) == "number",
        change.c.payload["organization_id"].as_string() == cast(model.organization_id, String),
        change.c.payload[id_field].as_string() == cast(model.id, String),
    ).correlate(model, OutboxEvent).exists()
    prior = Audit.__table__.alias("configuration_recovery")
    checked = select(prior.c.id).where(
        prior.c.organization_id == Audit.organization_id, prior.c.actor == ACTOR,
        prior.c.action == action,
        prior.c.detail["origin_event_id"].as_string() == cast(OutboxEvent.id, String),
        prior.c.detail[id_field].as_string() == cast(model.id, String),
    ).correlate(Audit, model, OutboxEvent).exists()
    configuration_id = select(model.id).where(
        matches, delivered, ~checked,
    ).correlate(Audit, OutboxEvent, SourceControl).scalar_subquery()
    posted = select(Entry.id).where(
        Entry.organization_id == SourceControl.organization_id, Entry.source == SourceControl.source,
    ).correlate(SourceControl).exists()
    candidates = _held_registrations(
        configuration_id.is_not(None), ~_held_period_closed(), ~posted,
        SourceControl.month == func.substr(OutboxEvent.payload["posting_date"].as_string(), 1, 7),
    ).order_by(Audit.id)
    org = await session.scalar(candidates.with_only_columns(Audit.organization_id).limit(1))
    if org is None:
        return False
    await service.lock_organization(session, org)
    batch = (await session.execute(candidates.add_columns(configuration_id).where(
        Audit.organization_id == org,
    ).limit(REGISTRATION_RECOVERY_BATCH))).all()
    for raw, event_id, matched_configuration_id in batch:
        verified = await _verified_registration(session, procurement, raw)
        if verified is not None:
            services.event_bus.emit(session, REGISTRATION_EVENT, verified.model_dump(mode="json"))
        service.audit(session, org, ACTOR, action, {
            "expense_id": raw["expense_id"], "version": raw["version"], "origin_event_id": event_id,
            id_field: matched_configuration_id, "queued": verified is not None,
        })
    return True


async def _recover_available_quote_holds(session, services):
    procurement = getattr(services, "procurement_source", None)
    if procurement is None:
        return False
    dependency = Audit.detail["dependency"]
    currency = dependency["currency"].as_string()
    rate_date = dependency["rate_date"].as_string()
    quote_id = select(AuditLog.id).where(
        AuditLog.action == nbrb.ACTION, AuditLog.entity_ref == literal("nbrb:") + currency + ":" + rate_date,
    ).order_by(AuditLog.id).limit(1).correlate(Audit).scalar_subquery()
    checked = Audit.__table__.alias("quote_recovery")
    already_checked = select(checked.c.id).where(
        checked.c.organization_id == Audit.organization_id, checked.c.actor == ACTOR,
        checked.c.action == QUOTE_RECOVERY,
        checked.c.detail["origin_event_id"].as_string() == cast(OutboxEvent.id, String),
    ).correlate(Audit, OutboxEvent).exists()
    posted = select(Entry.id).where(Entry.organization_id == SourceControl.organization_id,
                                    Entry.source == SourceControl.source).correlate(SourceControl).exists()
    waiting_notification = _pending_quote_notification(
        currency, rate_date, quote_id, OutboxEvent.id,
    ).correlate(Audit, OutboxEvent).exists()
    candidates = _held_registrations(
        dependency["kind"].as_string() == "nbrb_quote", currency != "BYN",
        quote_id.is_not(None), ~waiting_notification, ~already_checked, ~posted, ~_held_period_closed(),
        SourceControl.month == func.substr(OutboxEvent.payload["posting_date"].as_string(), 1, 7),
    ).order_by(Audit.id)
    first = (await session.execute(candidates.with_only_columns(
        Audit.organization_id, currency, rate_date, quote_id,
    ).limit(1))).first()
    if first is None:
        return False
    org, code, on, evidence_id = first
    # A live quote delivery locks its evidence before any shipment organization.
    if await session.scalar(select(AuditLog.id).where(AuditLog.id == evidence_id).with_for_update()) is None:
        return True
    await service.lock_organization(session, org)
    batch = (await session.execute(candidates.where(
        Audit.organization_id == org, currency == code, rate_date == on, quote_id == evidence_id,
    ).limit(REGISTRATION_RECOVERY_BATCH))).all()
    try:
        day = date.fromisoformat(on)
        quote = await nbrb.cached_quote(session, code, day) if on == day.isoformat() else None
    except ValueError:
        quote = None
    for raw, event_id in batch:
        verified = None
        if quote is not None and quote["audit_id"] == evidence_id:
            verified = await _verified_registration(session, procurement, raw, currency=code, rate_date=on)
        if verified is not None:
            services.event_bus.emit(session, REGISTRATION_EVENT, verified.model_dump(mode="json"))
        service.audit(session, org, ACTOR, QUOTE_RECOVERY, {
            "expense_id": raw["expense_id"], "version": raw["version"], "origin_event_id": event_id,
            "quote_audit_id": evidence_id, "queued": verified is not None,
        })
    return True


async def _recover_restored_currency_holds(session, services):
    procurement = getattr(services, "procurement_source", None)
    if procurement is None:
        return False
    currency = _held_currency_code()
    active = select(Currency.id).where(Currency.code == currency, Currency.is_active.is_(True),
                                       Currency.code != "BYN").correlate(Audit).exists()
    prior = Audit.__table__.alias("currency_recovery")
    checked = select(prior.c.id).where(
        prior.c.organization_id == Audit.organization_id, prior.c.actor == ACTOR, prior.c.action == CURRENCY_RECOVERY,
        prior.c.detail["origin_event_id"].as_string() == cast(OutboxEvent.id, String),
    ).correlate(Audit, OutboxEvent).exists()
    posted = select(Entry.id).where(Entry.organization_id == SourceControl.organization_id,
                                    Entry.source == SourceControl.source).correlate(SourceControl).exists()
    candidates = _held_registrations(
        active, ~checked, ~posted, ~_held_period_closed(),
        SourceControl.month == func.substr(OutboxEvent.payload["posting_date"].as_string(), 1, 7),
    ).order_by(Audit.id)
    first = (await session.execute(candidates.with_only_columns(Audit.organization_id, currency).limit(1))).first()
    if first is None:
        return False
    org, code = first
    # Match posting's lock order and serialize with recovery on currency events.
    await service.lock_organization(session, org)
    if await _currency_state_with_lock(session, code, shared=False) is not True:
        return True
    batch = (await session.execute(candidates.where(Audit.organization_id == org, currency == code)
                                  .limit(REGISTRATION_RECOVERY_BATCH))).all()
    for raw, event_id in batch:
        verified = await _verified_registration(session, procurement, raw, currency=code)
        if verified is not None:
            services.event_bus.emit(session, REGISTRATION_EVENT, verified.model_dump(mode="json"))
        service.audit(session, org, ACTOR, CURRENCY_RECOVERY, {
            "expense_id": raw["expense_id"], "version": raw["version"], "currency": code,
            "origin_event_id": event_id, "queued": verified is not None,
        })
    return True


async def _recover_acknowledged_registrations(session, services, scan_through):
    procurement = getattr(services, "procurement_source", None)
    if procurement is None:
        return False
    payload = OutboxEvent.payload
    org = payload["organization_id"].as_string()
    expense = payload["expense_id"].as_string()
    version = payload["version"].as_string()
    source_key = literal("procurement:additional-expense:") + expense
    other = OutboxEvent.__table__.alias("other_registration")
    pending_or_later = select(other.c.id).where(
        other.c.event_type == REGISTRATION_EVENT, other.c.version == 1,
        other.c.payload["organization_id"].as_string() == org, other.c.payload["expense_id"].as_string() == expense,
        other.c.payload["version"].as_string() == version,
        cast(other.c.payload, JSONB) == cast(payload, JSONB),
        or_(other.c.processed_at.is_(None), other.c.id > OutboxEvent.id),
    ).correlate(OutboxEvent).exists()
    # Before the date rule was applied, the original attempt could stop on
    # policy, account configuration or the ledger date itself.
    old_date_hold = and_(
        Audit.detail["effective_posting_date"].as_string().is_(None),
        func.coalesce(_later_document_in_registration_month(), false()),
    )
    accounting_trace = select(Audit.id).where(
        Audit.organization_id == SourceControl.organization_id, Audit.actor == ACTOR,
        Audit.detail["expense_id"].as_string() == expense, Audit.detail["version"].as_string() == version,
        or_(
            Audit.action == "additional_expense_auto_posted",
            and_(Audit.action == "additional_expense_auto_held",
                 ~old_date_hold,
                 ~_different_registration_origin(payload, Audit.detail["event_id"].as_string())),
            and_(Audit.action == REGISTRATION_RECOVERY,
                Audit.detail["origin_event_id"].as_string() == cast(OutboxEvent.id, String),
            ),
        ),
    ).correlate(OutboxEvent, SourceControl).exists()
    posted = select(Entry.id).where(
        Entry.organization_id == SourceControl.organization_id, Entry.source == SourceControl.source,
    ).correlate(SourceControl).exists()
    closed = select(Period.id).where(
        Period.organization_id == SourceControl.organization_id, Period.closed.is_(True),
        Period.month >= SourceControl.month,
    ).correlate(SourceControl).exists()
    candidates = select(payload, OutboxEvent.id).select_from(OutboxEvent).join(SourceControl,
        (cast(SourceControl.organization_id, String) == org)
        & (SourceControl.source == source_key) & (cast(SourceControl.version, String) == version),
    ).where(
        OutboxEvent.event_type == REGISTRATION_EVENT, OutboxEvent.version == 1, OutboxEvent.processed_at.is_not(None),
        OutboxEvent.id <= scan_through,
        SourceControl.entry_id.is_(None), ~pending_or_later, ~accounting_trace, ~posted, ~closed,
    ).order_by(OutboxEvent.id)
    org_id = await session.scalar(candidates.with_only_columns(SourceControl.organization_id).limit(1))
    if org_id is None:
        return False
    await service.lock_organization(session, org_id)
    batch = (await session.execute(candidates.where(SourceControl.organization_id == org_id)
                                   .limit(REGISTRATION_RECOVERY_BATCH))).all()
    for raw, event_id in batch:
        verified = await _verified_registration(session, procurement, raw)
        if verified is not None:
            services.event_bus.emit(session, REGISTRATION_EVENT, verified.model_dump(mode="json"))
        service.audit(session, org_id, ACTOR, REGISTRATION_RECOVERY, {
            "expense_id": raw["expense_id"], "version": raw["version"], "origin_event_id": event_id,
            "queued": verified is not None,
        })
    return True


async def on_ready(payload, ctx):
    event = await _queued_event(payload, ctx, {EVENT_TYPE, REGISTRATION_EVENT})
    if event is None:
        return
    session = ctx.session
    try:
        if event.event_type == REGISTRATION_EVENT:
            registration = RegisteredExpense.model_validate(payload)
            if payload != registration.model_dump(mode="json"):
                return
            ready = None
        else:
            ready = ReadyExpense.model_validate(payload)
            allocation = ready.command.allocation
            registration = RegisteredExpense(
                organization_id=ready.organization_id, expense_id=ready.expense_id, version=allocation.expected_version,
                source_digest=ready.source_digest, posting_date=allocation.posting_date,
            )
    except ValidationError:
        return
    org, expense_id = registration.organization_id, registration.expense_id
    if ready is not None:
        policy = await session.scalar(_posting_policy(org, registration.posting_date))
        if policy is None or (policy.document_posting or {}).get("auto_post_additional_expenses") is not True:
            return
    await service.lock_organization(session, org)
    details = {"expense_id": expense_id, "version": registration.version, "event_id": event.id}
    procurement = ctx.services.procurement_source
    try:
        async with session.begin_nested():
            source = await procurement.additional_expense_source(session, org, expense_id, registration.version)
            if (source["organization_id"], source["expense_id"], source["version"]) != (
                org, expense_id, registration.version,
            ) or checksum(source) != registration.source_digest:
                raise service.AccountingError("Реквизиты сохранённой первички изменились.")
            document = source["document"]
            if _recognition_date(document) != registration.posting_date:
                raise service.AccountingError("Дата проводки не совпадает с датой признания расхода.")
            control = await session.scalar(select(SourceControl).where(
                SourceControl.organization_id == org, SourceControl.source == source["source"],
            ))
            if control is not None and control.version == registration.version and control.entry_id is None:
                await guard_native_expense(session, org, source["source"])
            posting_on = _effective_posting_date(document) if ready is None else registration.posting_date
            if posting_on != registration.posting_date:
                details["effective_posting_date"] = posting_on.isoformat()
            policy = await session.scalar(_posting_policy(org, posting_on).execution_options(populate_existing=True))
            if (policy is None or not policy.normative_verified
                    or ready is not None and policy.id != ready.command.allocation.policy_id
                    or (policy.document_posting or {}).get("auto_post_additional_expenses") is not True):
                details["reason"] = POLICY_HOLD_REASON
                if ready is None:
                    details["dependency"] = {"kind": POLICY_DEPENDENCY}
                service.audit(session, org, ACTOR, "additional_expense_auto_held", details)
                return
            if control is None or control.version != registration.version:
                raise service.AccountingError("Версия в журнале готовности изменилась.")
            if control.entry_id is not None:
                await _verify_saved(session, org, expense_id, control, procurement)
                return
            currency = document["currency"]
            if currency != "BYN" and await _currency_state_with_lock(session, currency, shared=True) is False:
                # Keep the currency row locked until the hold is committed, so
                # reactivation cannot arrive between this check and the audit.
                service.audit(session, org, ACTOR, "additional_expense_auto_held", {
                    **details, "reason": f"Валюта {currency} архивирована в справочнике.",
                    "dependency": {"kind": CURRENCY_REFERENCE_DEPENDENCY, "currency": currency},
                })
                return
            if ready is None:
                command = await _registered_command(session, document, policy, registration, posting_on)
                ready = ReadyExpense(
                    organization_id=org, expense_id=expense_id, source_digest=registration.source_digest,
                    command=command,
                )
            if document["currency"] != "BYN":
                await _verify_rate(
                    session, document["currency"], date.fromisoformat(document["operation_date"]),
                    ready.command.allocation.conversion,
                )
            scope = document.get("expense_scope")
            allocation_issue = None
            if scope == "itemized_inventory" and policy.inventory_method == "specific":
                allocation_issue = ITEMIZED_COST_METHOD_HOLD_REASON
            elif scope != "period" and policy.late_cost_allocation is None:
                allocation_issue = COST_ALLOCATION_HOLD_REASON
            if allocation_issue is not None:
                service.audit(session, org, ACTOR, "additional_expense_auto_held", {
                    **details, "reason": allocation_issue,
                    "dependency": {"kind": COST_ALLOCATION_DEPENDENCY},
                })
                return
            entry_id = await _post(ctx, ready, procurement, policy, document)
    except RatePending as pending:
        # Take the same lock as the quote writer after rolling back the preview.
        # It stays held until this attempt commits, so the wait cannot miss a
        # concurrent quote even when the notification is delivered immediately.
        await nbrb.lock_quote(session, pending.currency, pending.rate_date)
        try:
            arrived = await nbrb.cached_quote(session, pending.currency, pending.rate_date)
        except nbrb.RateUnavailable:
            service.audit(session, org, ACTOR, "additional_expense_auto_held",
                          {**details, "reason": "Запись курса НБРБ не прошла проверку."})
            return
        if arrived is not None:
            ctx.services.event_bus.emit(session, REGISTRATION_EVENT, registration.model_dump(mode="json"))
            return
        await nbrb.request_missing_quote(session, pending.currency, pending.rate_date)
        dependency = {"kind": "nbrb_quote", "currency": pending.currency, "rate_date": pending.rate_date.isoformat()}
        service.audit(session, org, ACTOR, "additional_expense_auto_held",
                      {**details, "reason": str(pending), "dependency": dependency})
    except (late_cost_commands.InvalidLateCostAccountRole, service.UnsupportedPostingCurrency) as invalid:
        required = {"code": invalid.code, "category": invalid.category, "quantity_tracking": invalid.quantity_tracking}
        if isinstance(invalid, service.UnsupportedPostingCurrency):
            required["currency_tracking"] = True
            reason = f"Включите валютный учёт на счёте {invalid.code}. Акт проведётся автоматически."
        else:
            reason = f"Исправьте назначение счёта {invalid.code} в плане счетов. Акт проведётся автоматически."
        service.audit(session, org, ACTOR, "additional_expense_auto_held", {
            **details, "required_account": required, "reason": reason,
        })
    except service.MissingPostingAnalytics as invalid:
        required = {"code": invalid.code, "category": invalid.category, "quantity_tracking": invalid.quantity_tracking,
                    "available_dimensions": invalid.available_dimensions}
        service.audit(session, org, ACTOR, "additional_expense_auto_held", {
            **details, "required_account": required,
            "reason": (f"Для счёта {invalid.code} не хватает обязательной аналитики: {', '.join(invalid.missing)}. "
                       "Проверьте настройки счёта."),
        })
    except MissingArticleAccounts as missing:
        service.audit(session, org, ACTOR, "additional_expense_auto_held", {
            **details, "reason": str(missing),
            "dependency": {"kind": "expense_article_accounts", "required_article_ids": missing.required_articles},
        })
    except MissingInputVatAccount as missing:
        service.audit(session, org, ACTOR, "additional_expense_auto_held", {
            **details, "reason": str(missing), "dependency": {"kind": INPUT_VAT_ACCOUNT_DEPENDENCY},
        })
    except (ValueError, HTTPException) as exc:
        reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
        service.audit(session, org, ACTOR, "additional_expense_auto_held", {**details, "reason": reason})
    else:
        service.audit(session, org, ACTOR, "additional_expense_auto_posted",
                      {**details, "entry_id": entry_id, "source_digest": ready.source_digest,
                       "policy_id": policy.id, "source_actor": source["actor"]})


def _posting_policy(org_id, posting_on):
    return select(Policy).where(
        Policy.organization_id == org_id, Policy.effective_from <= posting_on,
    ).order_by(Policy.effective_from.desc(), Policy.id.desc()).limit(1)


async def _registered_command(session, document, policy, registration, posting_on):
    facts = document.get("registration")
    if facts is None:
        raise service.AccountingError("В первичном документе нет проверенных реквизитов поставщика и договора.")
    rules = DocumentPostingPolicyInput.model_validate(policy.document_posting)
    purchase = rules.purchase
    # Supplier rules use the procurement directory ID, as recorded in the source.
    settlement = purchase.settlement_by_supplier.get(str(facts["supplier_id"])) or purchase.default_settlement_account
    if settlement is None:
        raise service.AccountingError(SUPPLIER_SETTLEMENT_HOLD_REASON)
    period = document.get("expense_scope") == "period"
    rows = document.get("expense_lines")
    splits = facts.get("period_allocations_by_line", {})
    deal_ids = await _order_share_deals(session, registration.organization_id, splits,
                                       date.fromisoformat(document["operation_date"]))
    if rows is not None:
        mapping = facts.get("expense_articles_by_line", {})
        rows = [{**row, "expense_article_id": mapping.get(str(row["line_number"]))} for row in rows]
    total = Decimal(document["amount"])
    conversion = None
    if document["currency"] != "BYN":
        currency = document["currency"]
        rate_date = date.fromisoformat(document["operation_date"])
        quote = await _official_quote(session, currency, rate_date, wait=True)
        conversion = LateCostConversionInput(
            currency=currency, rate=quote["official_rate"], rate_scale=quote["scale"], rate_date=rate_date,
            rate_source=f"НБРБ (запись №{quote['audit_id']})",
        )
        total_byn = _converted(total, conversion.rate, conversion.rate_scale)
        if rows:
            rows = period_expense_rows_byn(rows, conversion, total_byn)
    if rows is None:
        vat = Decimal(facts["input_vat"])
        rows = [{"net_amount": total - vat, "input_vat": vat, "expense_article_id": facts.get("expense_article_id"),
                 "inventory_allocation": not period}]
        if conversion is not None:
            rows = period_expense_rows_byn(rows, conversion, total_byn)
    if conversion is not None:
        total = total_byn
    article_sources = [(row.get("line_number"), row["expense_article_id"])
                       for row in rows if row.get("expense_article_id") is not None]
    article_sources.extend((number, part["article_id"]) for number, parts in splits.items() for part in parts)
    article_ids = {article_id for _, article_id in article_sources}
    if article_ids:
        active = await _active_articles(session, registration.organization_id, article_ids)
        for number, article_id in article_sources:
            if article_id in active:
                continue
            if number is not None:
                raise service.AccountingError(f"Строка {number}: статья расходов №{article_id} недоступна.")
            raise service.AccountingError("В расходе указана недоступная статья учёта.")
    costs = _classified_costs(rows, rules, splits, deal_ids)
    excluded = sum((cost.amount_byn for cost in costs), Decimal(0))
    return LateCostCommand(
        allocation=LateCostPreviewInput(
            expected_version=registration.version, policy_id=policy.id, posting_date=posting_on,
            capitalizable_amount_byn=total - excluded, excluded_amount_byn=excluded,
            classification_evidence=f"Первичный документ и правила учёта №{policy.id}", conversion=conversion,
        ), accounts=ExpenseAccounts(settlement_account=settlement, excluded_costs=costs),
    )


async def _order_share_deals(session, org, splits, operation_date):
    from modules.procurement.additional_expenses import expense_customer_documents

    references = {part["sales_document_id"] for parts in splits.values() for part in parts
                  if "sales_document_id" in part}
    matches = await expense_customer_documents(session, org, references, operation_date)
    if matches.keys() != references:
        raise service.AccountingError("Выберите выпущенный заказ или счёт своего юрлица.")
    return matches


def _classified_costs(rows, rules, splits=None, deal_ids=None):
    costs = []
    required_articles = set()
    missing_articles = set()
    for row in rows:
        dimensions = {"expense_source_line": str(row["line_number"])} if "line_number" in row else {}
        net, vat = Decimal(row["net_amount"]), Decimal(row["input_vat"])
        pieces = (splits or {}).get(dimensions.get("expense_source_line"), ())
        if not pieces and net and not row.get("inventory_allocation"):
            pieces = ({"article_id": row["expense_article_id"], "amount": net},)
        for piece in pieces:
            article_id = piece["article_id"]
            required_articles.add(article_id)
            article = str(article_id)
            account = rules.additional_expense_accounts.get(article)
            if account is None:
                missing_articles.add(article_id)
                continue
            analytics = {**dimensions, "expense_article_id": article}
            if customer_document := piece.get("sales_document_id"):
                analytics.update(sales_document_id=str(customer_document), deal_id=str(deal_ids[customer_document]))
            costs.append(ExcludedCost(account=account, amount_byn=piece["amount"], dimensions=analytics))
        if vat:
            if rules.purchase.vat_account is None:
                raise MissingInputVatAccount(INPUT_VAT_ACCOUNT_HOLD_REASON)
            costs.append(ExcludedCost(account=rules.purchase.vat_account, amount_byn=vat, dimensions=dimensions))
    if missing_articles:
        raise MissingArticleAccounts(missing_articles, required_articles)
    return costs


async def _verify_saved(session, org, expense_id, control, procurement):
    receipt = await session.get(LateCostReceipt, control.entry_id)
    if receipt is not None:
        if (receipt.organization_id, receipt.expense_id, receipt.source_version) != (org, expense_id, control.version):
            raise service.AccountingError("Сохранённая проводка относится к другому расходу.")
        if receipt.command.get("command_version") == 2:
            await late_material_cost.load_package(session, org, control.entry_id, procurement)
        else:
            await verify_receipt(session, org, control.entry_id, procurement)
    else:
        saved = await late_pool_cost.load_package(session, org, control.entry_id)
        if (saved["expense_id"], saved["source_version"]) != (expense_id, control.version):
            raise service.AccountingError("Сохранённый пакет относится к другому расходу.")


async def _verify_rate(session, currency, operation_date, conversion):
    if conversion is None or conversion.currency != currency:
        raise service.AccountingError("Для расхода нет подтверждённого курса НБРБ.")
    if conversion.rate_date != operation_date:
        raise service.AccountingError(f"Для автопроведения нужен курс НБРБ на дату операции {operation_date:%d.%m.%Y}.")
    quote = await _official_quote(session, currency, operation_date)
    if (conversion.rate != Decimal(quote["official_rate"])
            or conversion.rate_scale != quote["scale"]
            or conversion.rate_source != f"НБРБ (запись №{quote['audit_id']})"):
        raise service.AccountingError("Расчёт расхода не совпадает с подтверждённым курсом НБРБ.")


async def _official_quote(session, currency, rate_date, *, wait=False):
    try:
        quote = await nbrb.cached_quote(session, currency, rate_date)
    except nbrb.RateUnavailable as exc:
        raise service.AccountingError("Запись курса НБРБ не прошла проверку.") from exc
    if quote is None:
        if wait:
            raise RatePending(currency, rate_date)
        raise service.AccountingError("На дату операции нет подтверждённого курса НБРБ.")
    return quote


async def _post(ctx, ready, procurement, policy, document):
    org, expense_id = ready.organization_id, ready.expense_id
    command = ready.command
    session = ctx.session
    bus = ctx.services.event_bus
    key = uuid5(NAMESPACE_URL, f"accounting:additional-expense:{org}:{expense_id}:{command.allocation.expected_version}")
    if document.get("expense_scope") != "period":
        if policy.inventory_method in {"fifo", "weighted_average"}:
            pool = PoolLateCostCommand(command_version=3, allocation=command.allocation, accounts=command.accounts)
            prepared = await late_pool_cost.prepare_preview(session, org, expense_id, pool, procurement)
            approved = PoolLateCostCommand.model_validate(prepared["command"])
            entry = await late_pool_cost.confirm(session, org, expense_id, approved, key,
                prepared["basis_digest"], ACTOR, procurement, bus, expected_digest=prepared["posting_digest"],
                for_automatic_posting=True)
            return entry.id
        calculated = await preview(session, org, expense_id, command.allocation, procurement)
        if Decimal(calculated["totals_byn"]["production"]) > 0:
            prepared = await late_material_cost.prepare(session, org, expense_id, command, procurement)
            approved = MaterialLateCostCommand.model_validate(prepared["command"])
            receipt = await late_material_cost.confirm(session, org, expense_id, approved, key,
                prepared["basis_digest"], ACTOR, procurement, bus, expected_digest=prepared["posting_digest"])
            return receipt.entry_id
    calculated, posting = await late_cost_commands.prepare(session, org, expense_id, command, procurement)
    receipt = await late_cost_commands.confirm(session, org, expense_id, command, key,
        calculated["basis_digest"], service.digest(posting), ACTOR, procurement, bus)
    return receipt.entry_id
