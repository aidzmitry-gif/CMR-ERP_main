"""Фикстуры тестов.

БД-зависимые тесты гоняем на SQLite в памяти (без Postgres): схемы модулей
(`sales`) маппим в схему по умолчанию через ``schema_translate_map``. Запросы
делаем через httpx ASGITransport в том же event loop, что и сессия, — чтобы
async-драйвер sqlite не ругался на «другой loop».
"""
from __future__ import annotations

import asyncio
import importlib
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

# psycopg async cannot run on Windows' default ProactorEventLoop.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# Тесты — не прод: dev-режим, чтобы прод-guard (SECURITY.md P0-5) не падал на
# dev-кредах БД из .env. Выставить ДО импорта core.runtime.app (тянет настройки).
os.environ.setdefault("AIOS_ENVIRONMENT", "dev")

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import core.domain.bitrix_card_contact  # noqa: F401
import core.domain.models  # noqa: F401  — регистрация таблиц на Base.metadata
from config.modules import ENABLED_MODULES
from core.db.base import Base
from core.runtime.app import create_app
from core.runtime.deps import get_session
from modules.procurement import (  # noqa: F401 — tables declared outside models.py
    ownership,
    receipt_documents,
)
from modules.sales import (  # noqa: F401 — immutable allocations/receipts
    deal_loss,
    invoice_cancellation,
    invoice_issuance,
    invoice_reconciliation,
    invoice_settlements,
)
from modules.wms import (  # noqa: F401 — durable event tables
    invoice_reservations,
    primary_receipts,
    reservation_events,
)

for _module in ENABLED_MODULES:
    try:
        importlib.import_module(f"modules.{_module}.models")
    except ModuleNotFoundError:
        pass

SCHEMA_TRANSLATE = {module: None for module in ENABLED_MODULES}


@pytest.fixture
def tmp_path() -> Path:
    """Sandbox-friendly tmp path: create unique dirs without teardown cleanup."""
    root = Path(".tmp_pytest/manual")
    root.mkdir(parents=True, exist_ok=True)
    path = root / uuid4().hex
    path.mkdir()
    return path


def make_private_test_dir(path: Path) -> None:
    """Use private POSIX modes and inherited Windows ACLs for synthetic file roots."""
    path.mkdir(mode=0o700 if os.name != "nt" else 0o777)


@pytest.fixture
def accounting_pg_revision(request):
    """Use current head unless a migration roundtrip explicitly requests history."""
    return getattr(request, "param", "head")


@asynccontextmanager
async def accounting_pg_database(revision, *, template=None, create_template=False):
    """Own one disposable database on the explicit local accounting test server."""
    url = os.getenv("ACCOUNTING_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set ACCOUNTING_TEST_POSTGRES_URL for isolated PostgreSQL acceptance")
    parsed = make_url(url)
    if parsed.host not in {"127.0.0.1", "localhost"} or parsed.database != "accounting_test":
        pytest.fail("Refusing a non-local/non-test PostgreSQL target")
    if template is not None and template.set(database=parsed.database) != parsed:
        pytest.fail("Accounting PostgreSQL template belongs to a different test server")

    prefix = "acc_template_" if create_template else "acc_test_"
    database = prefix + uuid4().hex
    target = parsed.set(database=database)
    admin = create_async_engine(parsed, isolation_level="AUTOCOMMIT")
    marker_sql = text("SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname=:name")
    marker = f"crm-acc-fixture:{database}"
    created = False
    try:
        async with admin.connect() as conn:
            clause = ""
            if template is not None:
                template_name = template.database
                saved = await conn.scalar(marker_sql, {"name": template_name})
                read_only = await conn.scalar(text("SELECT NOT datallowconn FROM pg_database WHERE datname=:name"),
                                              {"name": template_name})
                if saved != f"crm-acc-fixture:{template_name}" or read_only is not True:
                    raise RuntimeError("Accounting PostgreSQL template was changed")
                clause = f' TEMPLATE "{template_name}"'
            await conn.execute(text(f'CREATE DATABASE "{database}"{clause}'))
            created = True
            await conn.execute(text(f'COMMENT ON DATABASE "{database}" IS \'{marker}\''))
        if template is None:
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-m", "alembic", "upgrade", revision],
                env={**os.environ, "AIOS_DATABASE_URL": target.render_as_string(hide_password=False),
                     "AIOS_ENVIRONMENT": "dev"},
                cwd=Path(__file__).resolve().parents[1],
                capture_output=True,
                text=True,
            )
            if result.returncode:
                raise RuntimeError("Isolated test migration failed:\n" + result.stderr[-3000:])
        if create_template:
            async with admin.connect() as conn:
                await conn.execute(text(f'ALTER DATABASE "{database}" WITH ALLOW_CONNECTIONS false'))
        yield target
    finally:
        try:
            if created:
                async with admin.connect() as conn:
                    if await conn.scalar(marker_sql, {"name": database}) != marker:
                        raise RuntimeError(f"Fixture database marker changed: {database}")
                    # Disconnect may become visible after the test pool has been disposed.
                    for _ in range(20):
                        active = await conn.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE datname=:name"),
                                                   {"name": database})
                        if not active:
                            break
                        await asyncio.sleep(0.1)
                    if active:
                        raise RuntimeError(f"Fixture database still has connections: {database}")
                    await conn.execute(text(f'DROP DATABASE "{database}"'))
        finally:
            await admin.dispose()


@pytest_asyncio.fixture(scope="session")
async def _accounting_pg_head_template():
    async with accounting_pg_database("head", create_template=True) as target:
        yield target


@pytest.fixture
def accounting_pg_template(accounting_pg_revision, request):
    # Migration roundtrip tests still start with an independent, real upgrade.
    if accounting_pg_revision == "head":
        return request.getfixturevalue("_accounting_pg_head_template")
    return None


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    engine = engine.execution_options(schema_translate_map=SCHEMA_TRANSLATE)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


# Дефолт-роль функциональных API-фикстур. После fail-closed (SECURITY.md P0-1) запрос без
# роли — бесправный «Гость» (403). Исторически фикстура `api` означала «авторизованный
# клиент» (неявный дефолт-Админ), поэтому ставим супер-роль явно. Тесты доступа, шлющие свой
# `X-User-Roles`, переопределяют этот дефолт на уровне запроса (per-request > client default).
AUTHED_HEADERS = {"X-User-Roles": "director"}


@pytest_asyncio.fixture
async def api(session):
    app = create_app()
    app.state.core.services.db.session_factory = async_sessionmaker(session.bind, expire_on_commit=False)

    async def _override():
        yield session

    app.dependency_overrides[get_session] = _override
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url="http://test", headers=AUTHED_HEADERS
    ) as client:
        yield client


@pytest_asyncio.fixture
async def ai_api(session):
    """API-клиент с включённым AI-слоем (mock-режим шлюза) — для AI-эндпоинтов."""
    app = create_app()
    app.state.core.services.db.session_factory = async_sessionmaker(session.bind, expire_on_commit=False)

    async def _override():
        yield session

    app.dependency_overrides[get_session] = _override
    app.state.core.services.llm.enabled = True  # включить feature-flag AI для теста
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url="http://test", headers=AUTHED_HEADERS
    ) as client:
        yield client


@pytest_asyncio.fixture
async def api_no_gateways(session):
    """API-клиент с отключёнными шлюзами 1С/склад/ЕГР — для защитных 503-веток."""
    app = create_app()
    app.state.core.services.db.session_factory = async_sessionmaker(session.bind, expire_on_commit=False)

    async def _override():
        yield session

    app.dependency_overrides[get_session] = _override
    core = app.state.core
    core.services.onec = None
    core.services.stock = None
    core.services.registry = None
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url="http://test", headers=AUTHED_HEADERS
    ) as client:
        yield client


@pytest_asyncio.fixture
async def services(session):
    """Сервисы загруженного приложения (event_bus, stock, …) — для прямого вызова
    фоновых шагов (``core.on_tick``) в тестах. Операции идут над тест-сессией ``session``."""
    app = create_app()
    app.state.core.services.db.session_factory = async_sessionmaker(session.bind, expire_on_commit=False)
    return app.state.core.services


def pytest_collection_modifyitems(items) -> None:
    """Авто-маркировка по слою пирамиды: tests/unit → unit, integration → integration, прочее → api."""
    for item in items:
        path = str(item.fspath).replace("\\", "/")
        if "/tests/unit/" in path:
            item.add_marker("unit")
        elif "/tests/integration/" in path:
            item.add_marker("integration")
        else:
            item.add_marker("api")


@pytest_asyncio.fixture
async def synthetic_sales_party(session):
    """A complete local MDM buyer for API tests unrelated to party selection."""
    from core.domain.models import Counterparty

    party = Counterparty(name="c", legal_name="Synthetic buyer", unp="100000001",
                         requisites={"legal_address": "Synthetic test address"})
    session.add(party)
    await session.commit()
    return party
