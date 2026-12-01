"""Фабрика приложения: собирает сервисы, загружает модули, монтирует роуты.

Порядок: построить общие сервисы → создать ядро → загрузить включённые модули
(они регистрируют свои возможности) → собрать FastAPI и подключить роуты.
При старте проверяется соединение с БД.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.orm.exc import StaleDataError

from config.modules import ENABLED_MODULES
from core.domain.models import CounterpartyUnpConflict
from core.runtime import approval_routes, identity_routes, system_routes, telegram_routes
from core.runtime.access import AccessControlMiddleware, build_prefix_map, is_invoice_review_request
from core.runtime.core import TICK_COMMIT_FAILURE, Core
from core.runtime.currency_routes import router as currency_router
from core.runtime.loader import load_modules
from core.runtime.reference_registry import register_system_references
from core.runtime.reference_routes import build_reference_router
from core.services import build_services
from core.services.nbrb import RateUnavailable
from core.services.nbrb_sync import run as sync_nbrb

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("aios.app")
_CALL_CREATION_PRIVATE_PATH = re.compile(
    r"/sales/calls/[0-9]+/(?:link-deal|deal-creation-context)/?", re.ASCII
)
_CALL_COMMENT_PRIVATE_PATH = re.compile(r"/sales/calls/[0-9]+/comment/?", re.ASCII)
_CALL_PRIVATE_CONTEXT_PATH = re.compile(r"/sales/calls/[0-9]+/?", re.ASCII)
_SAVED_CALL_ITEM_PRIVATE_PATH = re.compile(
    r"/sales/deals/[0-9]+/items/from-saved-call(?:/requests/[^/]+)?/?", re.ASCII
)
_DEAL_PRICE_CONTEXT_PRIVATE_PATH = re.compile(
    r"/sales/deals/[0-9]+/catalog-price-context/?", re.ASCII
)
_DEAL_WIN_CONTEXT_PRIVATE_PATH = re.compile(
    r"/sales/deals/[^/]+/win-context/?", re.ASCII
)
_DEAL_WIN_INTENT_READ_PRIVATE_PATH = re.compile(
    r"/sales/deals/[^/]+/win-intents/(?:context|discover)/?", re.ASCII
)
_NEXT_STEP_TASK_POST_PRIVATE_PATH = re.compile(
    r"/sales/deals/[0-9]+/next-step-task-commands/?", re.ASCII
)
_NEXT_STEP_TASK_GET_PRIVATE_PATH = re.compile(
    r"/sales/deals/[0-9]+/next-step-task-commands/[^/]+/?", re.ASCII
)
_DEAL_TASK_CREATE_POST_PRIVATE_PATH = re.compile(
    r"/sales/deals/[^/]+/task-commands/?", re.ASCII
)
_DEAL_TASK_CREATE_GET_PRIVATE_PATH = re.compile(
    r"/sales/deals/[^/]+/task-commands/[^/]+/?", re.ASCII
)
_DEAL_TASK_CREATE_CONTEXT_GET_PRIVATE_PATH = re.compile(
    r"/sales/deals/[^/]+/task-command-context/?", re.ASCII
)
_NEXT_STEP_WALL_TIME_PRIVATE_PATH = re.compile(
    r"/sales/next-step-wall-time/resolve/?", re.ASCII
)
_CATALOG_ITEM_V2_PRIVATE_PATH = re.compile(
    r"/sales/deals/[0-9]+/items/catalog-v2/?", re.ASCII
)
_INVOICE_ISSUANCE_RECONCILE_PRIVATE_PATH = re.compile(
    r"/sales/deals/[0-9]+/invoice-issuance/reconcile/?", re.ASCII
)
_LATE_RESERVATION_RECONCILE_PRIVATE_PATH = re.compile(
    r"/sales/deals/[^/]+/documents/[^/]+/reservation/reconcile/?", re.ASCII
)
_LATE_RESERVATION_CREATE_PRIVATE_PATH = re.compile(
    r"/sales/deals/[^/]+/documents/[^/]+/reservation/?", re.ASCII
)
_INVOICE_POST_PRIVATE_PATH = re.compile(
    r"/sales/(?:deals/[0-9]+/(?:invoice-preview|documents)"
    r"|documents/[0-9]+/(?:issue|revision))/?",
    re.ASCII,
)
_INVOICE_OWNER_V2_PRIVATE_PATH = re.compile(
    r"/sales/(?:deals/[0-9]+/(?:invoice-preview-v2|invoice-issuance-v2(?:/reconcile)?"
    r"|invoice-issuance-v3(?:/reconcile)?)"
    r"|organizations/[0-9]+/deals/[0-9]+/(?:ownership-preview-v2|ownership-v2"
    r"|client-binding-preview-v2|client-binding-v2))/?", re.ASCII,
)
_INVOICE_DRAFT_PATCH_PRIVATE_PATH = re.compile(
    r"/sales/documents/[0-9]+/draft/?", re.ASCII
)
_INVOICE_GET_PRIVATE_PATH = re.compile(
    r"/sales/(?:documents/[0-9]+/snapshot|organizations/[0-9]+/invoices/[0-9]+/payment-summary)/?",
    re.ASCII,
)
_WMS_SHIPMENT_PRIVATE_PATH = re.compile(
    r"/wms/organizations/[0-9]+/(?:"
    r"invoices/[0-9]+/(?:"
    r"physical-shipments(?:/(?:preview|history|reconcile|by-key/[^/]+))?"
    r"|document-shipments(?:/(?:preview|history|reconcile|by-key/[^/]+))?"
    r")"
    r"|physical-shipments/by-key/[^/]+"
    r"(?:/(?:accounting-preview|document))?"
    r"|warehouses/[0-9]+/employees/[0-9]+/ship-access"
    r"|warehouse-access-specialists/[0-9]+)/?",
    re.ASCII,
)
_ACCOUNTING_SHIPMENT_PRIVATE_PATH = re.compile(
    r"/accounting/organizations/[0-9]+/"
    r"(?:shipments(?:/[^/]+(?:/(?:source|document|tn-ttn-draft|preview|auto-preview|auto-confirm|confirm|draft))?)?"
    r"|shipment-tn-ttn-drafts"
    r"|reports/shipment-profit"
    r"|invoices/[0-9]+/document-shipments(?:/(?:preview|history|reconcile|by-key/[^/]+))?)/?",
    re.ASCII,
)


async def _run_hooks(hooks) -> None:
    for hook in hooks:
        result = hook()
        if inspect.isawaitable(result):
            await result


def _register_dev_fixtures(services) -> None:
    """Dev-фикстуры за флагами — ТОЛЬКО для локальной разработки/демо, НИКОГДА не в проде.

    ``AIOS_DEMO_PRICE_COST=1`` в dev-окружении включает демо-источник цены/себестоимости
    (пока живая 1С не подключена, см. ``cost-price-from-1c-decision``): продавец видит связную
    цену/маржу с честной пометкой ``source='demo'``. Двойной гейт — окружение dev И флаг: прод
    не активирует даже с флагом. Флаг читается из окружения напрямую (config/settings.py не
    расширяем ради dev-удобства). Реальный источник (напр. из ``integrations``) не затираем.
    """
    if not services.config.environment.lower().startswith("dev"):
        return
    if os.getenv("AIOS_DEMO_PRICE_COST") == "1" and services.price_cost is None:
        from core.services.price_cost_demo import DemoPriceCostSource

        services.price_cost = DemoPriceCostSource()
        logger.info("dev-фикстура: демо-источник цены/себестоимости включён (source='demo')")


async def _background_loop(services, tick_hooks=(), *, recovery_event_types: tuple[str, ...] = (),
                           recovery_organization_event_types: tuple[str, ...] = ()) -> None:
    """Фоновый цикл: доставка событий из outbox + эскалация согласований + tick-хуки.

    В проде доставка — консьюмер Redis Streams, эскалация — таймеры Temporal.
    ``tick_hooks`` — периодические шаги модулей (``core.on_tick``), напр. жизненный
    цикл резерва под счёт (SALES-51). У каждого шага своя сессия. Ошибка
    одного шага не пропускает оставшиеся шаги, отмена останавливает цикл.
    """
    while True:
        await asyncio.sleep(2)
        try:
            assert services.db.session_factory is not None
            await services.event_bus.relay_pending(
                services.db.session_factory, services, event_types=("intake.lead.received",),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("priority intake relay error")
        try:
            assert services.db.session_factory is not None
            await services.event_bus.relay_pending(services.db.session_factory, services)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("general outbox relay error")
            if recovery_event_types:
                try:
                    await services.event_bus.relay_pending(
                        services.db.session_factory, services, event_types=recovery_event_types,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("outbox recovery relay error")
                    if recovery_organization_event_types:
                        try:
                            await services.event_bus.relay_pending(
                                services.db.session_factory, services, event_types=recovery_event_types,
                                organization_event_types=recovery_organization_event_types,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.exception("organization recovery pass error")
        try:
            assert services.db.session_factory is not None
            async with services.db.session_factory() as session:
                await services.approvals.escalate_once(session)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("approval escalation error")
        for hook in tick_hooks:
            try:
                assert services.db.session_factory is not None
                async with services.db.session_factory() as session:
                    await hook(session, services)
                    try:
                        await session.commit()
                    except Exception:
                        recover = session.info.pop(TICK_COMMIT_FAILURE, None)
                        if recover is not None:
                            try:
                                await recover(session)
                            except Exception:
                                logger.exception("periodic hook commit recovery error")
                        raise
            except asyncio.CancelledError:
                raise
            except Exception:
                function = getattr(hook, "func", hook)
                logger.exception("periodic hook error: %s", getattr(function, "__qualname__", type(hook).__qualname__))


def create_app() -> FastAPI:
    """Собрать и вернуть приложение FastAPI."""
    services = build_services()
    core = Core(services)
    load_modules(core, ENABLED_MODULES)
    # системные справочники ядра (public): единицы, валюты+курсы, страны, банки, НДС,
    # контрагенты, контакты, номенклатура, сотрудники — в реестр-витрину «Справочники».
    register_system_references(core)
    # dev-фикстуры за флагами (демо-источник цены/себес и т.п.) — no-op в проде
    _register_dev_fixtures(services)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await services.db.connect()
        async_writers_disabled = os.getenv("AIOS_DISABLE_ASYNC_WRITERS") == "1"
        app.state.async_writers_disabled = async_writers_disabled
        background_task = None
        currency_task = None
        if async_writers_disabled:
            logger.warning("Фоновые процессы и startup-хуки отключены для контролируемого запуска")
        else:
            await _run_hooks(core.startup_hooks)
            background_task = asyncio.create_task(_background_loop(
                services, core.tick_hooks, recovery_event_types=tuple(sorted(core.outbox_recovery_event_types)),
                recovery_organization_event_types=tuple(sorted(core.outbox_recovery_organization_event_types)),
            ))
            currency_task = asyncio.create_task(sync_nbrb(services))
        logger.info("Приложение запущено")
        try:
            yield
        finally:
            if background_task is not None and currency_task is not None:
                background_task.cancel()
                currency_task.cancel()
                with suppress(asyncio.CancelledError):
                    await background_task
                with suppress(asyncio.CancelledError):
                    await currency_task
                await _run_hooks(core.shutdown_hooks)
            await services.db.disconnect()
            logger.info("Приложение остановлено")

    app = FastAPI(title=services.config.app_name, version="0.1.0", lifespan=lifespan)
    app.state.core = core

    @app.exception_handler(RateUnavailable)
    async def rate_unavailable(request: Request, exc: RateUnavailable):
        return JSONResponse(status_code=503, content={"detail": str(exc)})

    @app.exception_handler(CounterpartyUnpConflict)
    async def counterparty_conflict(_request: Request, _exc: CounterpartyUnpConflict):
        # Общие sales-пути не должны раскрывать ID чужих мастер-записей.
        return JSONResponse(status_code=409, content={"detail": {
            "code": "duplicate_unp", "message": "УНП уже принадлежит активному контрагенту",
        }})

    @app.exception_handler(StaleDataError)
    async def stale_write(_request: Request, _exc: StaleDataError):
        return JSONResponse(status_code=409, content={"detail": {
            "code": "stale_revision", "message": "Запись изменена другим пользователем. Обновите данные",
        }})

    # системные роуты ядра (/health, /system/modules, /system/events, /system/owner)
    app.include_router(system_routes.router)
    # Управляемые identity-операции (приглашение сотрудника через Keycloak Admin API).
    app.include_router(identity_routes.router)
    # CRUD системных справочников ядра под /system/refs/* (см. каталог /system/references)
    app.include_router(build_reference_router())
    app.include_router(currency_router)
    # согласования (human-in-the-loop)
    app.include_router(approval_routes.router)
    # Telegram-интерфейс (часть 11): команды и согласования в боте
    app.include_router(telegram_routes.router)

    # роуты модулей под их префиксами
    for reg in core.routers:
        app.include_router(reg.router, prefix=reg.prefix)

    # ограничение доступа к модулям по матрице ролей (config/access.py)
    app.add_middleware(AccessControlMiddleware, prefixes=build_prefix_map(core))

    block_http_writes = os.getenv("AIOS_BLOCK_HTTP_WRITES") == "1"
    app.state.http_writes_blocked = block_http_writes

    @app.middleware("http")
    async def pilot_http_write_gate(request: Request, call_next):
        catalog_item_v2_private_path = (
            request.method == "POST" and _CATALOG_ITEM_V2_PRIVATE_PATH.fullmatch(request.url.path)
        )
        catalog_context_private_path = (
            (request.method == "PATCH"
             or (request.method == "GET" and "context_version" in request.query_params))
            and _DEAL_PRICE_CONTEXT_PRIVATE_PATH.fullmatch(request.url.path)
        )
        win_context_private_path = (
            request.method == "GET"
            and _DEAL_WIN_CONTEXT_PRIVATE_PATH.fullmatch(request.url.path)
        )
        win_intent_read_private_path = (
            request.method == "GET"
            and _DEAL_WIN_INTENT_READ_PRIVATE_PATH.fullmatch(request.url.path)
        )
        next_step_task_private_path = (
            (request.method == "POST" and _NEXT_STEP_TASK_POST_PRIVATE_PATH.fullmatch(request.url.path))
            or (request.method == "GET" and _NEXT_STEP_TASK_GET_PRIVATE_PATH.fullmatch(request.url.path))
        )
        deal_task_create_private_path = (
            (request.method == "POST" and _DEAL_TASK_CREATE_POST_PRIVATE_PATH.fullmatch(request.url.path))
            or (request.method == "GET" and _DEAL_TASK_CREATE_GET_PRIVATE_PATH.fullmatch(request.url.path))
            or (request.method == "GET" and _DEAL_TASK_CREATE_CONTEXT_GET_PRIVATE_PATH.fullmatch(request.url.path))
        )
        next_step_wall_time_private_path = _NEXT_STEP_WALL_TIME_PRIVATE_PATH.fullmatch(
            request.url.path
        )
        shipment_private_path = (
            _WMS_SHIPMENT_PRIVATE_PATH.fullmatch(request.url.path)
            or _ACCOUNTING_SHIPMENT_PRIVATE_PATH.fullmatch(request.url.path)
        )
        invoice_private_path = (
            _LATE_RESERVATION_RECONCILE_PRIVATE_PATH.fullmatch(request.url.path)
            or is_invoice_review_request(request.url.path, request.method)
            or (request.method == "POST" and _LATE_RESERVATION_CREATE_PRIVATE_PATH.fullmatch(request.url.path))
            or
            (request.method == "POST" and _INVOICE_OWNER_V2_PRIVATE_PATH.fullmatch(request.url.path))
            or (request.method == "POST" and _INVOICE_POST_PRIVATE_PATH.fullmatch(request.url.path))
            or (request.method == "POST" and _INVOICE_ISSUANCE_RECONCILE_PRIVATE_PATH.fullmatch(request.url.path))
            or (request.method == "PATCH" and _INVOICE_DRAFT_PATCH_PRIVATE_PATH.fullmatch(request.url.path))
            or (request.method == "GET" and _INVOICE_GET_PRIVATE_PATH.fullmatch(request.scope["path"]))
        )
        if block_http_writes and request.method not in {"GET", "HEAD", "OPTIONS"}:
            response = JSONResponse(status_code=503, content={
                "detail": {"code": "pilot_http_writes_disabled",
                           "message": "Изменение данных временно недоступно"},
            })
        else:
            try:
                response = await call_next(request)
            except Exception:
                if shipment_private_path:
                    logger.exception("Unhandled failure while serving a private shipment route")
                    response = JSONResponse(status_code=500, content={"detail": "Internal Server Error"})
                elif invoice_private_path:
                    logger.exception("Unhandled failure while serving a private invoice route")
                    response = PlainTextResponse("Internal Server Error", status_code=500)
                elif next_step_task_private_path:
                    logger.exception("Unhandled failure while serving a private next-step task route")
                    response = JSONResponse(status_code=500, content={"detail": "Internal Server Error"})
                elif deal_task_create_private_path:
                    logger.exception("Unhandled failure while serving a private task-create route")
                    response = JSONResponse(status_code=500, content={"detail": "Internal Server Error"})
                elif next_step_wall_time_private_path:
                    logger.exception("Unhandled failure while serving the private wall-time resolver")
                    response = JSONResponse(status_code=500, content={"detail": "Internal Server Error"})
                elif catalog_context_private_path:
                    logger.exception("Unhandled failure while serving a private catalog context route")
                    response = PlainTextResponse("Internal Server Error", status_code=500)
                elif catalog_item_v2_private_path:
                    logger.exception("Unhandled failure while serving the private catalog ADD v2 route")
                    response = PlainTextResponse("Internal Server Error", status_code=500)
                else:
                    raise
        # This outer layer also covers ACL denials before a private route runs.
        # The marker's presence is sufficient: malformed strict requests are private too.
        if (_CALL_CREATION_PRIVATE_PATH.fullmatch(request.url.path)
                or _SAVED_CALL_ITEM_PRIVATE_PATH.fullmatch(request.url.path)
                or (request.method == "POST" and _INVOICE_ISSUANCE_RECONCILE_PRIVATE_PATH.fullmatch(request.url.path))
                or (request.method == "POST" and _CALL_COMMENT_PRIVATE_PATH.fullmatch(request.url.path))
                or (request.method == "GET" and "comment_context_version" in request.query_params
                    and _CALL_PRIVATE_CONTEXT_PATH.fullmatch(request.url.path))
                or catalog_context_private_path
                or win_context_private_path
                or win_intent_read_private_path
                or next_step_task_private_path
                or deal_task_create_private_path
                or next_step_wall_time_private_path
                or catalog_item_v2_private_path
                or shipment_private_path
                or invoice_private_path):
            response.headers["Cache-Control"] = "private, no-store"
        return response

    return app
