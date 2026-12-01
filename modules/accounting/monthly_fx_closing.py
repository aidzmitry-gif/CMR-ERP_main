"""Use already saved provider quotes for FX revaluation in monthly closing."""

from calendar import monthrange
from datetime import date
from uuid import UUID, uuid5

from sqlalchemy import select, text

from core.services import nbrb
from modules.accounting import fx_bank_posting, fx_revaluation, service
from modules.accounting.closing_commands import checksum
from modules.accounting.models import Period
from modules.accounting.schemas import FxRevaluationConfirmInput, FxRevaluationInput

LATER_CASH_EVIDENCE = ("later_cash_inflows", "later_bank_movements")


class MissingQuotes(service.AccountingError):
    def __init__(self, currencies, on):
        self.currencies = currencies
        self.on = on
        super().__init__(f"В журнале нет курса НБРБ {', '.join(currencies)} на {on:%d.%m.%Y}.")


async def quote_issue(session, exc):
    issue = {"blocker": str(exc)}
    if session.get_bind().dialect.name == "postgresql":
        if await nbrb.quotes_requested(session, exc.currencies, exc.on):
            issue["automation_pending"] = True
        else:
            issue["fx_quote_request"] = {"currencies": exc.currencies, "date": exc.on.isoformat()}
    return issue


async def queue_missing_quotes(session, request):
    on = date.fromisoformat(request["date"])
    for code in request["currencies"]:
        await nbrb.lock_quote(session, code, on)
        if await nbrb.cached_quote(session, code, on) is None:
            await nbrb.request_missing_quote(session, code, on)


def _input(package, request_key, generation):
    return FxRevaluationInput(
        request_key=request_key,
        expected_generation=generation,
        **{key: package[key] for key in ("policy_id", "posting_date", "scope", "rates", "evidence")},
    )


def _adjustments(calculation, projected):
    # Earlier months' actual valuation line IDs do not exist during quarter review.
    return fx_revaluation.adjustment_effects(calculation) if projected else calculation["adjustments"]


async def prepare(session, org_id, closing_plan, *, projected=None):
    reviewed_fx = closing_plan.get("fx_valuation", {})
    await verify_recorded(session, org_id, closing_plan["month"])
    if not reviewed_fx.get("missing"):
        return []
    on = date.fromisoformat(reviewed_fx["as_of"])
    currencies = sorted({code for group in reviewed_fx["missing"] for code in group["currencies"]})
    quotes = {}
    for code in currencies:
        try:
            quotes[code] = await nbrb.cached_quote(session, code, on)
        except nbrb.RateUnavailable as exc:
            raise service.AccountingError(f"Нужен проверенный курс НБРБ {code} на {on:%d.%m.%Y}.") from exc
    missing = [code for code, quote in quotes.items() if quote is None]
    if missing:
        raise MissingQuotes(missing, on)

    plans = []
    for group in reviewed_fx["missing"]:
        group_quotes = [quotes[code] for code in group["currencies"]]
        package = {
            "policy_id": closing_plan["policy_id"], "scope": group["scope"], "posting_date": on.isoformat(),
            "evidence": f"Автоматическая переоценка по сохранённым курсам НБРБ за {on:%d.%m.%Y}.",
            "rates": [{
                "currency": quote["currency"], "rate": quote["official_rate"], "rate_scale": quote["scale"],
                "rate_date": on.isoformat(), "rate_source": f"НБРБ: запись журнала № {quote['audit_id']}",
            } for quote in group_quotes],
            "quote_audit_ids": [quote["audit_id"] for quote in group_quotes],
        }
        calculation = await fx_revaluation.preview(
            session, org_id, closing_plan["month"],
            _input(package, UUID(int=0), closing_plan["period_generation"]),
            projected=projected, verify_later_cash=True,
        )
        if not calculation["confirmation_available"]:
            raise service.AccountingError("Подтвердите учётную политику для валютной переоценки.")
        package["rates"] = calculation["basis"]["rates"]
        package["source_lines_digest"] = checksum(calculation["basis"]["source_lines"])
        package["adjustments"] = _adjustments(calculation, projected is not None)
        package.update({key: calculation["basis"][key] for key in LATER_CASH_EVIDENCE if key in calculation["basis"]})
        plans.append(package)
    await fx_bank_posting.require_unaffected_later_settlements(session, org_id, on, [
        row for package in plans if package["scope"] == "noncash" for row in package["adjustments"]
    ])
    return plans


async def verify_recorded(session, org_id, month):
    first = date.fromisoformat(month + "-01")
    last = first.replace(day=monthrange(first.year, first.month)[1])
    await fx_bank_posting.require_consistent_recorded_valuations(session, org_id, first, last)


async def post(session, org_id, month, packages, close_key, actor, event_bus, *, projected=False):
    posted = []
    for package in packages:
        generation = await session.scalar(select(Period.generation).where(
            Period.organization_id == org_id, Period.month == month,
        ))
        command = _input(package, uuid5(close_key, f"month-end-fx:{month}:{package['scope']}"), generation or 0)
        plan = await fx_revaluation.preview(session, org_id, month, command, verify_later_cash=True)
        if (checksum(plan["basis"]["source_lines"]) != package["source_lines_digest"]
                or _adjustments(plan, projected) != package["adjustments"] or plan["basis"]["rates"] != package["rates"]
                or any(plan["basis"].get(key) != package.get(key) for key in LATER_CASH_EVIDENCE)):
            raise service.AccountingError("Валютные данные изменились. Повторите сверку месяца.")
        if package["scope"] == "noncash":
            await fx_bank_posting.require_unaffected_later_settlements(
                session, org_id, command.posting_date, plan["adjustments"],
            )
        receipt = await fx_revaluation.confirm(session, org_id, month, FxRevaluationConfirmInput(
            **command.model_dump(), digest=plan["digest"], basis_digest=plan["basis_digest"],
        ), actor, event_bus, verify_later_cash=True)
        posted.append({"scope": package["scope"], "receipt_id": receipt.id, "digest": receipt.digest,
                       "entry_id": receipt.entry_id})
    if posted and session.get_bind().dialect.name == "postgresql":
        # The existing FX receipt guard checks that the period is still open.
        await session.execute(text("SET CONSTRAINTS accounting.guard_fx_revaluation_receipt IMMEDIATE"))
        await session.execute(text("SET CONSTRAINTS accounting.guard_fx_revaluation_receipt DEFERRED"))
    return posted
