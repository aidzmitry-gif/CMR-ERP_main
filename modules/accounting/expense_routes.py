"""Scoped expense catalog, budget draft and approval endpoints."""

from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy import select, text

from core.services.auth import (
    EffectiveIdentityLookupError,
    get_current_user,
    resolve_effective_oidc_user,
)
from modules.accounting import expense_budget_analysis, expenses, service, supplier_expense_calendar
from modules.accounting.expense_models import ExpenseCommandReceipt
from modules.accounting.expense_schemas import (
    AccrualScenario,
    Amount,
    AnalysisBasis,
    BudgetApprovalCommand,
    BudgetBasis,
    BudgetCommand,
    CatalogCommand,
    ExpenseAttributionCommand,
    ExpenseAttributionPreview,
    ProcurementReservationCommand,
    ProcurementReserve,
)
from modules.accounting.routes import chief, organization_role, subject, transaction

router = APIRouter(prefix="/organizations/{org_id}", tags=["expense-control"])


async def expense_member(request: Request, session=Depends(transaction, scope="function"), user=Depends(get_current_user)):
    try:
        current = await resolve_effective_oidc_user(user, session)
        if current.local_status not in (None, "active"):
            raise HTTPException(403, "An active user is required")
        actor = subject(current)
        org_id = int(request.path_params["org_id"])
        await organization_role(session, org_id, actor)
        current = await resolve_effective_oidc_user(user, session)
        if current.local_status not in (None, "active"):
            raise HTTPException(403, "An active user is required")
        if subject(current) != actor:
            raise HTTPException(403, "Accounting identity changed while waiting")
        role = await organization_role(session, org_id, actor)
    except EffectiveIdentityLookupError as exc:
        raise HTTPException(503, "Current identity cannot be verified") from exc
    if request.method != "GET" and role == "reader":
        raise HTTPException(403, "Read-only accounting access")
    return session, actor, role


@router.get("/expense-catalog")
async def get_catalog(org_id: int, include_income: bool = False, include_cashflow: bool = False, ctx=Depends(expense_member)):
    return expenses.envelope(
        org_id,
        ctx[1],
        {
            "catalog": await expenses.catalog(ctx[0], org_id, include_income=include_income, include_cashflow=include_cashflow),
            "role": ctx[2],
            "approval_enabled": True,
            "approval_blocker": None,
            "template": expenses.TEMPLATE,
        },
    )


@router.get("/expense-budgets")
async def get_budgets(
    org_id: int,
    year: int = Query(ge=2000, le=2100),
    currency: Literal["BYN"] = Query(),
    basis: BudgetBasis = Query(),
    month: int | None = Query(default=None, ge=1, le=12),
    ctx=Depends(expense_member),
):
    unknown = {"amount": None, "coverage": "unknown", "reason": "Выберите месяц факта."}
    commitments = await expenses.budget_commitments(ctx[0], org_id, year, month) if month is not None else unknown
    return expenses.envelope(
        org_id,
        ctx[1],
        {
            "year": year,
            "currency": currency,
            "basis": basis,
            "versions": await expenses.budgets(ctx[0], org_id, year, currency, basis),
            "approved_plan": await expenses.approved_budget(ctx[0], org_id, year, currency, basis),
            "actuals": {"accrued": unknown, "paid": unknown, "commitments": commitments},
            "approval_enabled": True,
            "approval_blocker": None,
        },
    )


@router.get("/expense-actuals")
async def get_actuals(
    org_id: int,
    year: int = Query(ge=2000, le=2100),
    month: int = Query(ge=1, le=12),
    currency: Literal["BYN"] = Query(),
    basis: Literal["cash", "accrual"] = Query(),
    ctx=Depends(expense_member),
):
    session, actor, _ = ctx
    today = supplier_expense_calendar.today()
    actuals = await expenses.actuals(session, org_id, year, month, basis, through=today)
    if actuals["coverage"] == "unknown" and not actuals["unmatched_lines"]:
        _, month_end = expenses._month_bounds(year, month)
        if await expense_budget_analysis.month_closed_as_of(session, org_id, month_end, today):
            actuals.update(
                amount="0.00", coverage="complete",
                reason="Месяц закрыт. Расходов по выбранной основе нет.",
            )
    return expenses.envelope(
        org_id,
        actor,
        {
            "year": year,
            "month": month,
            "currency": currency,
            "basis": basis,
            "actuals": actuals,
        },
    )


def require_customer_forecast_access(basis, include_customer_expectations, role):
    if not include_customer_expectations:
        return
    if basis not in {"cash", "bdds"}:
        raise HTTPException(422, "Ожидаемые оплаты доступны в денежном прогнозе.")
    if role not in {"accountant", "chief"}:
        raise HTTPException(403, "Ожидаемые оплаты доступны бухгалтеру и главному бухгалтеру книги.")


@router.get("/expense-budgets/analysis")
async def get_budget_analysis(
    org_id: int, response: Response, year: int = Query(ge=2000, le=2100), month: int = Query(ge=1, le=12),
    currency: Literal["BYN"] = Query(), basis: AnalysisBasis = Query(),
    revision: int | None = Query(default=None, ge=1), include_income: bool = False,
    include_customer_expectations: bool = False, ctx=Depends(expense_member),
):
    if include_income and basis in {"cash", "bdds"}:
        raise HTTPException(422, "Доходы и выручка сравниваются по начислению.")
    require_customer_forecast_access(basis, include_customer_expectations, ctx[2])
    try:
        data = await expense_budget_analysis.month_analysis(
            ctx[0], org_id, year, month, basis, revision, include_income=include_income,
            include_customer_expectations=include_customer_expectations,
        )
    except (service.AccountingError, expenses.Conflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    if data is None:
        raise HTTPException(404, "Утверждённая версия бюджета не найдена.")
    response.headers["Cache-Control"] = "private, no-store"
    return expenses.envelope(org_id, ctx[1], data)


@router.get("/expense-budgets/quarter-analysis")
async def get_quarter_budget_analysis(
    org_id: int, response: Response, quarter: str = Query(pattern=r"^(20[0-9]{2}|2100)-Q[1-4]$"),
    currency: Literal["BYN"] = Query(), basis: AnalysisBasis = Query(),
    revision: int | None = Query(default=None, ge=1), include_customer_expectations: bool = False,
    ctx=Depends(expense_member),
):
    from modules.accounting.quarter_closing import quarter_months

    require_customer_forecast_access(basis, include_customer_expectations, ctx[2])
    try:
        data = await expense_budget_analysis.quarter_analysis(
            ctx[0], org_id, quarter, quarter_months(quarter), basis, revision,
            include_customer_expectations=include_customer_expectations,
        )
    except (service.AccountingError, expenses.Conflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    if data is None:
        raise HTTPException(404, "Утверждённая версия бюджета не найдена.")
    response.headers["Cache-Control"] = "private, no-store"
    return expenses.envelope(org_id, ctx[1], data)


@router.post("/expense-budgets/accrual-scenario/preview")
async def preview_accrual_scenario(org_id: int, command: AccrualScenario, response: Response, ctx=Depends(expense_member)):
    from modules.accounting import budget_scenarios

    try:
        data = await budget_scenarios.preview(ctx[0], org_id, command)
    except budget_scenarios.ScenarioOutOfPeriod as exc:
        raise HTTPException(422, str(exc)) from exc
    except (service.AccountingError, expenses.Conflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    if data is None:
        raise HTTPException(404, "Утверждённая версия бюджета не найдена.")
    response.headers["Cache-Control"] = "private, no-store"
    return expenses.envelope(org_id, ctx[1], data)


@router.get("/procurement-limits")
async def get_procurement_limit(
    org_id: int, response: Response, year: int = Query(ge=2000, le=2100), month: int = Query(ge=1, le=12),
    article_id: int = Query(gt=0), revision: int | None = Query(default=None, ge=1),
    requested: Amount | None = Query(default=None), ctx=Depends(expense_member),
):
    from modules.accounting import procurement_limits

    try:
        data = await procurement_limits.snapshot(ctx[0], org_id, year, month, article_id, revision=revision, requested=requested)
    except (service.AccountingError, expenses.Conflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    if data is None:
        raise HTTPException(404, "Статья или утверждённая версия лимита не найдена.")
    response.headers["Cache-Control"] = "private, no-store"
    return expenses.envelope(org_id, ctx[1], data)


@router.get("/procurement-limits/requests")
async def list_procurement_reservation_requests(
    org_id: int, response: Response, search: str = Query(default="", max_length=120), ctx=Depends(expense_member),
):
    from modules.accounting import procurement_limits

    response.headers["Cache-Control"] = "private, no-store"
    return expenses.envelope(org_id, ctx[1], await procurement_limits.request_options(ctx[0], org_id, search.strip()))


@router.get("/procurement-limits/requests/{request_id}")
async def get_procurement_reservation(
    org_id: int, request_id: int, response: Response, workspace: bool = False,
    article_id: int | None = Query(default=None, gt=0), cash_on: date | None = None,
    ctx=Depends(expense_member), user=Depends(get_current_user),
):
    from modules.accounting import procurement_limits
    from modules.accounting.return_payout_approval import _is_scoped_director

    try:
        data = await procurement_limits.read_request(ctx[0], org_id, request_id)
        if workspace and data is not None:
            if cash_on is not None and not 2000 <= cash_on.year <= 2100:
                raise HTTPException(422, "Укажите дату платежа с 2000 по 2100 год.")
            detail = await procurement_limits.request_workspace(ctx[0], org_id, request_id, data, article_id, cash_on, ctx[1])
            if detail is None:
                raise HTTPException(404, "Заявка закупки не найдена.")
            director = await _is_scoped_director(ctx[0], user, ctx[2])
            can_approve = director and await procurement_limits.procurement_limit_handoffs.ready(ctx[0]) and bool(
                await ctx[0].scalar(text("SELECT accounting.is_supplier_payment_plan_director(:actor)"), {"actor": ctx[1]})
            )
            data.update(detail, access={"write": ctx[2] != "reader", "exception": director, "approve": can_approve})
    except expenses.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if data is None:
        raise HTTPException(404, "Заявка закупки не найдена.")
    response.headers["Cache-Control"] = "private, no-store"
    return expenses.envelope(org_id, ctx[1], data)


@router.post("/procurement-limits/requests/{request_id}")
async def record_procurement_reservation(
    org_id: int, request_id: int, data: ProcurementReservationCommand, response: Response,
    expected: str = Header(alias="X-Expected-Principal"), ctx=Depends(expense_member), user=Depends(get_current_user),
):
    from modules.accounting import procurement_limits
    from modules.accounting.return_payout_approval import _is_scoped_director

    if expected != ctx[1]:
        raise HTTPException(409, "Пользователь изменился. Обновите сведения.")
    can_make_exception = False
    if isinstance(data, ProcurementReserve) and data.exception_reason is not None:
        can_make_exception = await _is_scoped_director(ctx[0], user, ctx[2])
        if not can_make_exception:
            raise HTTPException(403, "Превышение вправе согласовать директор.")
    try:
        receipt = await procurement_limits.record_request(ctx[0], org_id, request_id, ctx[1], data,
                                                          can_make_exception=can_make_exception)
    except (procurement_limits.ExceptionApprovalRequired, service.AccountingError, expenses.Conflict) as exc:
        raise HTTPException(409, str(exc)) from exc
    if receipt is None:
        raise HTTPException(404, "Заявка закупки не найдена.")
    response.headers["Cache-Control"] = "private, no-store"
    return receipt


@router.get("/expense-actuals/unmatched")
async def get_unmatched_actuals(
    org_id: int, year: int = Query(ge=2000, le=2100), month: int = Query(ge=1, le=12),
    currency: Literal["BYN"] = Query(), basis: Literal["cash", "accrual"] = Query(),
    after_line_id: int | None = Query(default=None, ge=1), limit: int = Query(default=50, ge=1, le=100),
    ctx=Depends(expense_member),
):
    page = await expenses.unmatched_actuals(
        ctx[0], org_id, year, month, basis, after_line_id, limit, through=supplier_expense_calendar.today(),
    )
    return expenses.envelope(org_id, ctx[1], page)


@router.get("/expense-actuals/sources")
async def get_actual_sources(
    org_id: int, year: int = Query(ge=2000, le=2100), month: int = Query(ge=1, le=12),
    currency: Literal["BYN"] = Query(), basis: Literal["cash", "accrual"] = Query(),
    article_id: int = Query(ge=1), after_line_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1, le=100), include_ledger_movements: bool = False,
    ctx=Depends(expense_member),
):
    try:
        page = await expenses.actual_sources(
            ctx[0], org_id, year, month, basis, article_id, after_line_id, limit,
            through=supplier_expense_calendar.today(), include_ledger_movements=include_ledger_movements,
        )
    except expenses.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return expenses.envelope(org_id, ctx[1], page)


@router.get("/expense-commands/{request_key}")
async def get_receipt(org_id: int, request_key: UUID, ctx=Depends(expense_member)):
    row = await ctx[0].scalar(
        select(ExpenseCommandReceipt).where(
            ExpenseCommandReceipt.organization_id == org_id,
            ExpenseCommandReceipt.request_key == str(request_key),
        )
    )
    if row is None or row.actor != ctx[1]:
        raise HTTPException(404, "Квитанция исходной команды не найдена для текущего пользователя")
    try:
        return expenses.verified_receipt(row)
    except expenses.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/expense-attributions/preview")
async def preview_attribution(
    org_id: int,
    data: ExpenseAttributionPreview,
    expected: str = Header(alias="X-Expected-Principal"),
    ctx=Depends(expense_member),
):
    if expected != ctx[1]:
        raise HTTPException(409, "Пользователь изменился. Обновите сведения")
    try:
        return expenses.envelope(
            org_id, ctx[1], {"preview": await expenses.preview_attribution(ctx[0], org_id, data)}
        )
    except expenses.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/expense-attributions")
async def confirm_attribution(
    org_id: int,
    data: ExpenseAttributionCommand,
    expected: str = Header(alias="X-Expected-Principal"),
    ctx=Depends(expense_member),
):
    if expected != ctx[1]:
        raise HTTPException(409, "Пользователь изменился. Обновите сведения")
    try:
        return await expenses.confirm_attribution(ctx[0], org_id, ctx[1], data)
    except expenses.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/expense-attributions/{request_key}")
async def get_attribution_receipt(org_id: int, request_key: UUID, ctx=Depends(expense_member)):
    try:
        receipt = await expenses.attribution_receipt(ctx[0], org_id, ctx[1], request_key)
    except expenses.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if receipt is None:
        raise HTTPException(404, "Квитанция атрибуции не найдена для текущего пользователя")
    return receipt


async def command(org_id, data, kind, expected, ctx):
    if expected != ctx[1]:
        raise HTTPException(409, "Пользователь изменился. Обновите сведения")
    if kind == "catalog":
        chief(ctx)
    try:
        return await expenses.execute(ctx[0], org_id, ctx[1], kind, data)
    except expenses.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/expense-catalog/commands")
async def catalog_command(
    org_id: int,
    data: CatalogCommand,
    expected: str = Header(alias="X-Expected-Principal"),
    ctx=Depends(expense_member),
):
    return await command(org_id, data, "catalog", expected, ctx)


@router.post("/expense-budgets/drafts")
async def budget_command(
    org_id: int,
    data: BudgetCommand,
    expected: str = Header(alias="X-Expected-Principal"),
    ctx=Depends(expense_member),
):
    return await command(org_id, data, "budget", expected, ctx)


@router.post("/expense-budgets/approve")
async def approve_budget(
    org_id: int,
    data: BudgetApprovalCommand,
    expected: str = Header(alias="X-Expected-Principal"),
    ctx=Depends(expense_member),
):
    if expected != ctx[1]:
        raise HTTPException(409, "Пользователь изменился. Обновите сведения")
    chief(ctx)
    try:
        return await expenses.approve(ctx[0], org_id, ctx[1], data)
    except expenses.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
