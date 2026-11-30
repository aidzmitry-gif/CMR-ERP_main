"""Backend-ограничение доступа к модулям по матрице ролей (``config/access.py``).

ASGI-middleware: сопоставляет путь запроса с префиксом модуля и, если роль текущего
пользователя (заголовок ``X-User-Roles``) не имеет доступа к этому модулю — отдаёт 403.
Системные роуты (health/system/approvals/telegram/docs) и суперроли — всегда открыты.

Это «тонкий» слой поверх роутов: он не знает о внутренностях модулей, только про
их префиксы (из реестра ``core.routers``) и UI-слаги (``config.access``). Реальная
авторизация (Keycloak OIDC) появится в части 5 — заголовок сменится на проверенный токен.
"""
from __future__ import annotations

import re

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from config.access import (
    CRM_INVITATION_OPERATOR_ROLE,
    IDENTITY_PROVISIONER_ROLE,
    ONBOARDING_ROLE,
    PACKAGE_TO_SLUG,
    is_package_allowed,
)
from config.settings import get_settings

# Префиксы, открытые всегда (системные/инфраструктурные роуты и dev-доки).
OPEN_PREFIXES: tuple[str, ...] = (
    "/health", "/system", "/approvals", "/telegram", "/docs", "/redoc", "/openapi.json",
    "/marketing/seo/webhook",
)

# Сотрудник до подтверждения руководителя может открыть только сведения о
# собственном onboarding-доступе. Даже если ошибочно к токену будет добавлена
# ещё какая-то роль, presence onboarding остаётся fail-closed до явной смены
# набора ролей при подтверждении.
SELF_PROFILE_PATH = "/hr/me/profile"
# Exact self-service worktime paths authorize the bound employee in the route.
# Onboarding and technical principals are still denied by the earlier guards.
SELF_WORKTIME_PATHS = frozenset({"/hr/me/worktime", "/hr/me/worktime/start", "/hr/me/worktime/end", "/hr/me/worktime/presence", "/hr/me/worktime/notices"})
WORKTIME_READ_PATHS = frozenset({"/hr/worktime/board", "/hr/worktime/timesheet", "/hr/worktime/settings"})
ONBOARDING_OPEN_PATHS: frozenset[str] = frozenset({"/health", "/system/access", SELF_PROFILE_PATH})

# Технический service-account приглашений не получает общего системного доступа:
# ``/system`` содержит и маршруты без собственной permission dependency. Presence
# этой роли намеренно ограничивает смешанный токен тем же набором, чтобы ошибочная
# выдача дополнительной application-role не открыла CRM/HR или owner-insight.
IDENTITY_PROVISIONER_OPEN_PATHS: frozenset[str] = frozenset(
    {
        "/health",
        "/system/users/departments",
        "/system/users/preflight",
        "/system/users/invite",
    }
)

CRM_INVITATION_OPERATOR_PATHS: frozenset[str] = frozenset({
    "/health", "/system/access", "/system/users/departments",
    "/system/users/crm-staff", "/system/users/preflight", "/system/users/invite",
    "/system/users/invitations", "/system/users/invitation-operations",
})
CRM_CONFIGURATION_PREFIXES = (
    "/sales/stages", "/sales/branding", "/sales/contract-templates", "/sales/prices",
    "/sales/plan-items", "/sales/plans", "/sales/telephony",
)

# These neighboring APIs can return/modify foreign deal data but do not yet
# implement numeric-owner scoping. Block them before the open system-prefix
# bypass. Shared SKU/reference endpoints remain available for normal deal work.
OWN_DEAL_UNSCOPED_PREFIXES: tuple[str, ...] = (
    "/service", "/system/mdm/counterparty",
)
CRM_ROLES: frozenset[str] = frozenset({"sales_head", "sales", "sales_manager", "sales_cli"})

# These endpoints have their own machine-to-machine authentication. This is
# separate from OPEN_PREFIXES, which bypass module RBAC, not authentication.
OIDC_PUBLIC_PATHS = frozenset({
    "/system/access", "/telegram/webhook", "/marketing/seo/webhook",
})


def _is_deal_demand_request(path: str, method: str) -> bool:
    """Only these two handlers authorize Sales access to a scoped demand."""
    return method in {"GET", "POST"} and re.fullmatch(
        r"/procurement/organizations/[1-9][0-9]*/deals/[1-9][0-9]*/demands", path,
    ) is not None


def _is_crm_template_request(path: str, method: str) -> bool:
    config = r"/sales/organizations/[1-9][0-9]*/crm-config"
    columns = config + r"/board-columns/[^/]{1,32}"
    if method in {"GET", "PUT"} and re.fullmatch(
        config + r"/(?:board-columns|stage-observation-rules)/[^/]{1,32}", path,
    ) is not None:
        return True
    if method == "POST" and re.fullmatch(columns + r"/stages(?:/[1-9][0-9]*/retire)?", path) is not None:
        return True
    template = r"/sales/organizations/[1-9][0-9]*/crm-config/templates/(?:deal|lead|company|contact)"
    if method == "GET":
        return re.fullmatch(template + r"(?:/versions(?:/[1-9][0-9]*)?)?", path) is not None
    if method == "PUT":
        return (
            re.fullmatch(template, path) is not None
            or re.fullmatch(r"/sales/organizations/[1-9][0-9]*/crm-config/templates/deal/reviewed", path) is not None
        )
    return method == "POST" and (
        re.fullmatch(template + r"/restore", path) is not None
        or re.fullmatch(r"/sales/organizations/[1-9][0-9]*/crm-config/templates/deal/preview", path) is not None
    )


def is_invoice_review_request(path: str, method: str) -> bool:
    book = r"/sales/organizations/[1-9][0-9]*"
    if method == "GET":
        return re.fullmatch(
            book + r"(?:/invoices/[1-9][0-9]*/(?:money-reconciliation|money-basis|settlements)"
            r"|/invoices/foreign-receipt-options"
            r"|/deals/[1-9][0-9]*/invoices/[1-9][0-9]*/cancellation-context)", path,
        ) is not None
    return method == "POST" and re.fullmatch(
        book + r"/invoices/[1-9][0-9]*/(?:money-reconciliation|settlements|cancellation/preview|fulfillment-review|cancel"
        r"|foreign-receipt/(?:preview|confirm))", path,
    ) is not None


def _office_paper_waybill_request(path: str, method: str) -> bool:
    book = r"/accounting/organizations/[1-9][0-9]*"
    exact_document = book + r"/invoices/[1-9][0-9]*/document-shipments"
    if method not in {"GET", "POST"}:
        return False
    if method == "GET" and re.fullmatch(book + r"/deals/[1-9][0-9]*/stock-issue-invoices/[1-9][0-9]*", path):
        return True
    cargo = exact_document + r"/cargo/[0-9a-fA-F-]{36}/"
    if method == "GET" and re.fullmatch(cargo + r"paper-blank-options", path):
        return True
    return any(re.fullmatch(pattern, path) for pattern in (
        book + r"/paper-waybill-blank-checks",
        cargo + r"(?:paper-preview|paper-print-handoff)",
        exact_document + (r"/cargo" if method == "GET" else r"/paper-waybill"),
    ))


def roles_from_request(request: Request) -> list[str]:
    """Роли текущего пользователя — единый источник identity (``core.services.auth``).

    Делегирует в ``get_current_user`` (dev=заголовок ``X-User-Roles``, oidc=проверенный
    Keycloak-JWT), чтобы middleware и route-зависимости видели ОДНУ identity, а не две
    копии разбора. Fail-closed (SECURITY.md P0-1/P1): без заголовка/токена — «Гость».
    """
    from core.services.auth import get_current_user

    return get_current_user(request).roles


def build_prefix_map(core) -> list[tuple[str, str]]:
    """Собрать [(префикс, пакет-модуль)], отсортировано по длине префикса (длинные первыми).

    Берём только роутеры с непустым префиксом и только тех модулей, что реально
    ограничиваются (есть UI-слаг). Остальные (инфраструктура) — не попадают, т.е. открыты.
    """
    pairs = {
        reg.prefix: reg.module
        for reg in core.routers
        if reg.prefix and reg.module in PACKAGE_TO_SLUG
    }
    return sorted(pairs.items(), key=lambda kv: len(kv[0]), reverse=True)


class AccessControlMiddleware(BaseHTTPMiddleware):
    """Проверяет доступ к модулю по матрице ролей до выполнения роута."""

    def __init__(self, app, *, prefixes: list[tuple[str, str]]) -> None:
        super().__init__(app)
        self.prefixes = prefixes

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        # Health is intentionally dependency-free, including when the identity
        # database is degraded.  Every other route derives an effective user
        # before its first authorization decision.
        if path == "/health":
            return await call_next(request)

        from core.services.auth import (
            GUEST,
            EffectiveIdentityLookupError,
            get_current_user,
            resolve_effective_dev_user,
            resolve_effective_oidc_user,
        )

        claimed_user = get_current_user(request)
        from config.access import is_super
        if (get_settings().auth_mode == "dev" and claimed_user.username == "anonymous"
            and CRM_ROLES.intersection(claimed_user.roles) and not is_super(claimed_user.roles)
            and path not in {"/sales/ping", "/system/access"}):
            return JSONResponse({"detail": "Войдите заново: не определена учётная запись сотрудника"}, status_code=403)
        named_dev_user = get_settings().auth_mode == "dev" and claimed_user.username != "anonymous"
        if claimed_user.keycloak_user_id or named_dev_user:
            db = request.app.state.core.services.db
            try:
                if db.session_factory is None:
                    db.init_engine()
                assert db.session_factory is not None
                async with db.session_factory() as session:
                    resolver = resolve_effective_oidc_user if claimed_user.keycloak_user_id else resolve_effective_dev_user
                    request.state.effective_current_user = await resolver(
                        claimed_user, session
                    )
            except EffectiveIdentityLookupError:
                # Do not turn an unavailable local revocation/status store into
                # acceptance of an old JWT or disclose database details.
                return JSONResponse(
                    {"detail": "Проверка текущего доступа временно недоступна"},
                    status_code=403,
                )
            except Exception:
                return JSONResponse(
                    {"detail": "Проверка текущего доступа временно недоступна"},
                    status_code=403,
                )
        else:
            request.state.effective_current_user = claimed_user

        effective_user = request.state.effective_current_user
        if effective_user.local_status is not None and (
            effective_user.local_status not in {"active", "onboarding"}
            or GUEST in effective_user.roles
        ):
            if path != "/system/access":
                return JSONResponse(
                    {"detail": "Доступ сотрудника временно ограничен"}, status_code=403
                )

        roles = roles_from_request(request)
        if (
            get_settings().auth_mode == "oidc"
            and (not roles or GUEST in roles)
            and path not in OIDC_PUBLIC_PATHS
            and not path.startswith("/integrations/")
        ):
            return JSONResponse({"detail": "Требуется вход в ERP"}, status_code=403)
        if CRM_INVITATION_OPERATOR_ROLE in roles and path not in CRM_INVITATION_OPERATOR_PATHS:
            return JSONResponse({"detail": "Доступна только подготовка приглашений CRM"}, status_code=403)
        self_worktime = path in SELF_WORKTIME_PATHS or (
            path.startswith("/hr/me/worktime/") and path.endswith("/presence")
            and path[len("/hr/me/worktime/"):-len("/presence")].isdigit()
        )
        deal_demand_request = _is_deal_demand_request(path, request.method)
        if effective_user.crm_restricted and path not in {"/health", "/system/access", SELF_PROFILE_PATH} and not self_worktime:
            crm_path = deal_demand_request or any(path == prefix or path.startswith(prefix + "/") for prefix in ("/sales", "/leads"))
            configuration_write = request.method not in {"GET", "HEAD", "OPTIONS"} and any(
                path == prefix or path.startswith(prefix + "/") for prefix in CRM_CONFIGURATION_PREFIXES
            )
            if not crm_path or request.method == "DELETE" or configuration_write:
                return JSONResponse({"detail": "Действие вне разрешённого рабочего доступа CRM"}, status_code=403)
        if (
            effective_user.deal_visibility == "own"
            and CRM_ROLES.intersection(roles)
            and any(path == prefix or path.startswith(prefix + "/")
                    for prefix in OWN_DEAL_UNSCOPED_PREFIXES)
        ):
            return JSONResponse(
                {"detail": "Этот раздел недоступен при личной видимости сделок"},
                status_code=403,
            )
        if ONBOARDING_ROLE in roles and path not in ONBOARDING_OPEN_PATHS:
            return JSONResponse(
                {"detail": "Доступ ограничен режимом ознакомления с системой"},
                status_code=403,
            )
        if (
            IDENTITY_PROVISIONER_ROLE in roles
            and path not in IDENTITY_PROVISIONER_OPEN_PATHS
        ):
            return JSONResponse(
                {"detail": "Технической identity-роли доступен только workflow приглашений"},
                status_code=403,
            )
        if path.startswith(OPEN_PREFIXES):
            return await call_next(request)

        if path == SELF_PROFILE_PATH and request.method in {"GET", "PUT"}:
            # Only this route bypasses module access; its own dependency binds
            # the record to the verified identity. Other HR data stays closed.
            return await call_next(request)

        worktime_managed_write = path in {"/hr/worktime/policies", "/hr/worktime/absences"} or (
            path.startswith("/hr/worktime/days/") and path.endswith("/decision")
            and path[len("/hr/worktime/days/"):-len("/decision")].isdigit()
        )
        if (self_worktime and request.method in {"GET", "POST"}
                or path in WORKTIME_READ_PATHS and request.method == "GET"
                or worktime_managed_write and request.method == "POST"):
            # These handlers check current identity, explicit manager assignment
            # or HR/director capability. They do not open the rest of HR.
            return await call_next(request)

        if deal_demand_request:
            # The demand handler checks Sales capability, book membership and
            # current deal scope. Other Procurement routes keep their gate.
            return await call_next(request)

        if request.method == "GET" and (
            path == "/sales/crm-config/context"
            or re.fullmatch(r"/sales/organizations/[1-9][0-9]*/crm-config/authority", path)
        ):
            # Discovery rechecks the explicit local grant for the editor.
            return await call_next(request)

        if effective_user.local_status == "active" and _is_crm_template_request(path, request.method):
            # The route checks the editor's current appointment inside its transaction.
            return await call_next(request)

        if is_package_allowed("accounting", roles) and is_invoice_review_request(path, request.method):
            # Only these handlers accept a current book chief who works in Accounting.
            return await call_next(request)

        if "assistant" in roles and _office_paper_waybill_request(path, request.method):
            # Every exact route checks a current appointment for that organization.
            return await call_next(request)

        for prefix, package in self.prefixes:
            if path == prefix or path.startswith(prefix + "/"):
                if not is_package_allowed(package, roles):
                    slug = PACKAGE_TO_SLUG.get(package, package)
                    return JSONResponse(
                        {"detail": f"Нет доступа к модулю: {slug}"}, status_code=403
                    )
                break
        return await call_next(request)
