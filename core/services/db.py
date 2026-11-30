"""Доступ к БД: async SQLAlchemy 2 поверх psycopg3 (PostgreSQL 16 + pgvector).

Движок создаётся лениво (`init_engine`) и проверяется при старте приложения
(`connect`). Для удобства разработки без Docker поддержан SQLite-режим: схема
модулей (`sales`) отображается в основную через ``schema_translate_map``, а
таблицы создаются напрямую (минуя Alembic — в SQLite нет схем). Источник истины
для PostgreSQL — миграции Alembic.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import re
from contextvars import ContextVar
from weakref import WeakSet

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

logger = logging.getLogger("aios.db")


def _sqlite_recursive_triggers(dbapi_connection, _record=None) -> None:
    """Set the 0220 prerequisite on each physical SQLite connection."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA recursive_triggers=ON")
        cursor.execute("PRAGMA recursive_triggers")
        if cursor.fetchone()[0] != 1:
            raise RuntimeError("SQLite recursive_triggers must be ON")
    finally:
        cursor.close()


def _sqlite_checkout(dbapi_connection, _record, _proxy) -> None:
    # A returned connection with an open transaction cannot be safely reset.
    driver = dbapi_connection.driver_connection
    if driver.in_transaction:
        raise RuntimeError("SQLite connection checked out with an active transaction")
    _sqlite_recursive_triggers(dbapi_connection)


def _sqlite_trigger_sql(statement: str) -> str:
    return statement.replace("CREATE TRIGGER sales.", "CREATE TRIGGER ", 1).replace(
        "CREATE TRIGGER main.", "CREATE TRIGGER ", 1
    )


def _sqlite_sql_key(statement: str) -> str:
    """Ignore formatting and SQL keywords' case, but preserve quoted literal bytes."""
    result: list[str] = []
    quote: str | None = None
    index = 0
    while index < len(statement):
        char = statement[index]
        if quote is not None:
            result.append(char)
            if char == quote:
                if index + 1 < len(statement) and statement[index + 1] == quote:
                    result.append(quote)
                    index += 1
                else:
                    quote = None
        elif char in {"'", '"'}:
            quote = char
            result.append(char)
        elif not char.isspace():
            result.append(char.lower())
        index += 1
    return "".join(result)


def _sqlite_bootstrap_0220(conn: Connection, metadata) -> None:
    """Create a complete dev schema and frozen 0220 guards in one real transaction."""
    migration = importlib.import_module("migrations.versions.0220_deal_win_intents")
    stage_statements = migration.SQLITE_TRIGGERS
    statements = (*stage_statements, *migration.SQLITE_OUTBOX_TRIGGERS)
    outbox_index_sql = migration.SQLITE_OUTBOX_INDEX.replace(
        "CREATE UNIQUE INDEX main.", "CREATE UNIQUE INDEX ", 1
    )
    expected_triggers = {}
    for statement in statements:
        sql = _sqlite_trigger_sql(statement)
        name = re.match(r"CREATE TRIGGER ([a-z_]+)", sql)
        if name is None or name.group(1) in expected_triggers:
            raise RuntimeError("Invalid frozen SQLite 0220 trigger inventory")
        expected_triggers[name.group(1)] = sql
    stage_names = {statement.split()[2].removeprefix("sales.") for statement in stage_statements}
    stage_triggers = {name: sql for name, sql in expected_triggers.items() if name in stage_names}
    model_triggers = {}
    if "sales.deal_meeting_step" in metadata.tables:
        from modules.sales.models import SQLITE_CLEAR_MEETING_STEP

        model_triggers["sales_clear_deal_meeting_step"] = SQLITE_CLEAR_MEETING_STEP
    if "sales.deal_next_step_binding" in metadata.tables:
        from modules.sales.models import _SQLITE_NEXT_STEP_TRIGGERS

        model_triggers.update({
            name: f"CREATE TRIGGER {name} {body}".rstrip()
            for name, body in _SQLITE_NEXT_STEP_TRIGGERS.items()
        })

    if conn.exec_driver_sql("PRAGMA recursive_triggers").scalar_one() != 1:
        raise RuntimeError("SQLite recursive_triggers must be ON")
    raw = conn.connection.driver_connection
    if raw.in_transaction:
        raise RuntimeError("SQLite bootstrap requires a fresh physical transaction")
    conn.exec_driver_sql("BEGIN IMMEDIATE")

    def objects(kind: str) -> dict[str, str]:
        rows = conn.exec_driver_sql(
            "SELECT name, sql FROM sqlite_master WHERE type = ? AND name NOT LIKE 'sqlite_%'",
            (kind,),
        ).all()
        return {name: sql for name, sql in rows}

    def trigger_inventory() -> dict[str, str]:
        return objects("trigger")

    sqlite_tables = [table for table in metadata.tables.values() if not table.info.get("postgresql_only")]

    def assert_schema() -> None:
        tables = objects("table")
        expected_tables = {table.name: table for table in sqlite_tables}
        if not expected_tables.keys() <= tables.keys():
            raise RuntimeError("SQLite dev schema is old or partial; use a controlled migration")
        for name, table in expected_tables.items():
            actual = {row[1] for row in conn.exec_driver_sql(f'PRAGMA table_info("{name}")')}
            if not set(table.columns.keys()) <= actual:
                raise RuntimeError(f"SQLite dev table {name} has missing columns")
        protected = (
            "deal", "deal_stage_event", "deal_win_receipt",
            "deal_win_intent", "deal_win_intent_resolution", "outbox_event",
        )
        for name in protected:
            columns = {row[1]: row for row in conn.exec_driver_sql(f'PRAGMA table_info("{name}")')}
            model = expected_tables[name]
            if set(columns) != set(model.columns.keys()):
                raise RuntimeError(f"SQLite protected table {name} has drifted columns")
            for column in model.columns:
                actual = columns[column.name]
                if (actual[3], actual[5]) != (int(not column.nullable), int(column.primary_key)):
                    raise RuntimeError(f"SQLite protected table {name} has drifted PK/NOT NULL")
                if actual[2].upper() != column.type.compile(dialect=conn.dialect).upper():
                    raise RuntimeError(f"SQLite protected table {name} has drifted column type")
        for table in ("deal", "deal_stage_event", "outbox_event"):
            identity_type = next(row[2] for row in conn.exec_driver_sql(
                f'PRAGMA table_info("{table}")'
            ) if row[1] == "id")
            separate_pk = any(row[3] == "pk" for row in conn.exec_driver_sql(
                f'PRAGMA index_list("{table}")'
            ))
            if ("WITHOUT ROWID" in tables[table].upper() or identity_type.upper() != "INTEGER"
                    or separate_pk):
                raise RuntimeError(f"SQLite {table}.id must be an INTEGER rowid alias")

        unique_columns = {
            "deal": {("number",)},
            "deal_stage_event": {("source_ref",), ("win_intent_key",)},
            "deal_win_receipt": {("stage_event_id",)},
            "deal_win_intent_resolution": {("win_receipt_key",)},
        }
        for table, required in unique_columns.items():
            actual = set()
            for index in conn.exec_driver_sql(f'PRAGMA index_list("{table}")'):
                if index[2] != 1 or index[4] != 0 or index[3] == "pk":
                    continue
                actual.add(tuple(row[2] for row in conn.exec_driver_sql(
                    f'PRAGMA index_info("{index[1]}")'
                )))
            if not required <= actual:
                raise RuntimeError(f"SQLite protected table {table} has missing UNIQUE")
        outbox_unique = {row[1] for row in conn.exec_driver_sql(
            'PRAGMA index_list("outbox_event")'
        ) if row[2]}
        if outbox_unique - {"uq_deal_win_outbox_intent_key"}:
            raise RuntimeError("SQLite outbox has an unknown UNIQUE conflict path")

        required_checks = {
            "deal": (
                ("ck_deal_catalog_price_currency_ascii",
                 "catalog_price_currency IS NULL OR catalog_price_currency "
                 "GLOB '[A-Z][A-Z][A-Z]'"),
                ("ck_deal_deal_win_generation_nonnegative",
                 "win_generation IS NULL OR win_generation >= 0"),
            ),
            "deal_win_intent": (
                ("ck_deal_win_intent_deal_win_intent_epoch",
                 "expected_generation BETWEEN 0 AND 9223372036854775805 "
                 "AND reserved_generation = expected_generation + 1"),
                ("ck_deal_win_intent_deal_win_intent_state",
                 "state IN ('pending', 'committed', 'cancelled')"),
                ("ck_deal_win_intent_deal_win_intent_ack",
                 "NOT acknowledged OR state <> 'pending'"),
            ),
            "deal_win_intent_resolution": (
                ("ck_deal_win_intent_resolution_deal_win_resolution_action",
                 "action IN ('committed', 'cancelled')"),
                ("ck_deal_win_intent_resolution_deal_win_resolution_receipt",
                 "(action = 'committed' AND win_receipt_key IS NOT NULL "
                 "AND win_receipt_key = intent_key) OR "
                 "(action = 'cancelled' AND win_receipt_key IS NULL)"),
            ),
        }
        for table, checks in required_checks.items():
            if "--" in tables[table] or "/*" in tables[table]:
                raise RuntimeError(f"SQLite protected table {table} has drifted CHECK")
            definition = _sqlite_sql_key(tables[table])
            if any(_sqlite_sql_key(f"CONSTRAINT {name} CHECK ({expr})")
                   not in definition for name, expr in checks):
                raise RuntimeError(f"SQLite protected table {table} has drifted CHECK")
        required_indexes = {
            "uq_deal_stage_event_win_intent_key":
                "CREATE UNIQUE INDEX uq_deal_stage_event_win_intent_key "
                "ON deal_stage_event (win_intent_key)",
            "uq_deal_win_intent_pending":
                "CREATE UNIQUE INDEX uq_deal_win_intent_pending "
                "ON deal_win_intent (deal_id) WHERE state = 'pending'",
            "uq_deal_win_intent_unacknowledged":
                "CREATE UNIQUE INDEX uq_deal_win_intent_unacknowledged "
                "ON deal_win_intent (deal_id, actor_subject) WHERE NOT acknowledged",
        }
        indexes = objects("index")
        for name, sql in required_indexes.items():
            if indexes.get(name) != sql:
                raise RuntimeError(f"SQLite 0220 index {name} is missing or drifted")
        required_fks = {
            "deal": {("crm_client", "crm_client_id", "id", "NO ACTION", "NO ACTION")},
            "deal_stage_event": {
                ("deal", "deal_id", "id", "NO ACTION", "NO ACTION"),
                ("deal_win_intent", "win_intent_key", "request_key", "NO ACTION", "NO ACTION"),
            },
            "deal_win_receipt": {
                ("deal", "deal_id", "id", "NO ACTION", "NO ACTION"),
                ("deal_stage_event", "stage_event_id", "id", "NO ACTION", "NO ACTION"),
            },
            "deal_win_intent": {("deal", "deal_id", "id", "NO ACTION", "NO ACTION")},
            "deal_win_intent_resolution": {
                ("deal_win_intent", "intent_key", "request_key", "NO ACTION", "NO ACTION"),
                ("deal_win_receipt", "win_receipt_key", "request_key", "NO ACTION", "NO ACTION"),
            },
        }
        for table, required in required_fks.items():
            actual = {(row[2], row[3], row[4], row[5], row[6]) for row in conn.exec_driver_sql(
                f'PRAGMA foreign_key_list("{table}")'
            )}
            if actual != required:
                raise RuntimeError(f"SQLite 0220 foreign keys on {table} are missing or drifted")

    existing_tables = objects("table")
    existing_triggers = trigger_inventory()
    fresh = not existing_tables and not objects("index") and not existing_triggers
    if not fresh:
        assert_schema()
        for name, sql in model_triggers.items():
            if existing_triggers.pop(name, None) != sql:
                raise RuntimeError(f"SQLite model trigger {name} is missing or drifted")
        if any(expected_triggers.get(name) != sql for name, sql in existing_triggers.items()):
            raise RuntimeError("SQLite trigger chain contains unknown or drifted triggers")
        for table in ("deal_stage_event", "deal_win_receipt",
                      "deal_win_intent_resolution", "outbox_event"):
            if conn.exec_driver_sql(
                f'SELECT 1 FROM "{table}" WHERE born_root_xid IS NOT NULL LIMIT 1'
            ).first() is not None:
                raise RuntimeError("SQLite stamped win history is unsupported")
        outbox_index = objects("index").get("uq_deal_win_outbox_intent_key")
        if outbox_index is not None and _sqlite_sql_key(outbox_index) != _sqlite_sql_key(outbox_index_sql):
            raise RuntimeError("SQLite win outbox index has drifted")
        if existing_triggers == expected_triggers and outbox_index is not None:
            return
        if existing_triggers not in ({}, stage_triggers) or outbox_index is not None:
            raise RuntimeError("SQLite trigger chain or outbox index is partial or drifted")
        # An unguarded but already used 0220 schema must never be retrofitted.
        for statement in (
            "SELECT 1 FROM deal_win_intent LIMIT 1",
            "SELECT 1 FROM deal_win_intent_resolution LIMIT 1",
            "SELECT 1 FROM deal WHERE win_generation IS NOT NULL LIMIT 1",
            "SELECT 1 FROM deal_stage_event WHERE win_intent_key IS NOT NULL LIMIT 1",
        ):
            if conn.exec_driver_sql(statement).first() is not None:
                raise RuntimeError("Used SQLite 0220 schema lacks its guards")
        if conn.exec_driver_sql(
            "SELECT 1 FROM outbox_event WHERE NOT json_valid(payload) OR "
            "json_type(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, "
            "'$.win_intent_key') IS NOT NULL LIMIT 1"
        ).first() is not None:
            raise RuntimeError("SQLite outbox JSON cannot be classified as legacy untagged")

    metadata.create_all(conn, tables=sqlite_tables)
    assert_schema()
    if objects("index").get("uq_deal_win_outbox_intent_key") is None:
        conn.exec_driver_sql(migration.SQLITE_OUTBOX_INDEX)
    for name, statement in expected_triggers.items():
        if name not in existing_triggers:
            conn.exec_driver_sql(statement)
    if _sqlite_sql_key(objects("index").get("uq_deal_win_outbox_intent_key") or "") != _sqlite_sql_key(outbox_index_sql):
        raise RuntimeError("SQLite win outbox index installation did not verify exactly")
    if trigger_inventory() != {**expected_triggers, **model_triggers}:
        raise RuntimeError("SQLite 0220 trigger installation did not verify exactly")



class Database:
    """Обёртка над async-движком и фабрикой сессий."""

    def __init__(self, settings) -> None:
        self.url = settings.database_url
        self.is_sqlite = self.url.startswith("sqlite")
        self.engine: AsyncEngine | None = None
        self.session_factory: async_sessionmaker[AsyncSession] | None = None
        self._sqlite_bootstrapped = False
        self._sqlite_connections: WeakSet[Connection] = WeakSet()
        self._sqlite_lifecycle_lock = asyncio.Lock()
        self._sqlite_bootstrap_context: ContextVar[asyncio.Task | None] = ContextVar(
            "sqlite_0220_bootstrap_owner", default=None
        )

    def _owns_sqlite_bootstrap(self) -> bool:
        try:
            owner = self._sqlite_bootstrap_context.get()
            return owner is not None and owner is asyncio.current_task()
        except RuntimeError:
            return False

    def _sqlite_has_active_leases(self) -> bool:
        return any(not connection.closed for connection in self._sqlite_connections)

    def init_engine(self) -> None:
        """Создать движок и фабрику сессий, если ещё не созданы."""
        if self.engine is None:
            engine = create_async_engine(self.url, pool_pre_ping=True, future=True)
            if self.is_sqlite:
                # в SQLite нет схем — отображаем схемы модулей в основную БД
                from config.modules import ENABLED_MODULES

                event.listen(engine.sync_engine, "connect", _sqlite_recursive_triggers)
                def guarded_checkout(dbapi_connection, record, proxy) -> None:
                    if not (self._sqlite_bootstrapped or self._owns_sqlite_bootstrap()):
                        raise RuntimeError("SQLite dev schema has not passed 0220 bootstrap")
                    _sqlite_checkout(dbapi_connection, record, proxy)

                def track_connection(connection: Connection) -> None:
                    self._sqlite_connections.add(connection)

                def guarded_sql(_conn, _cursor, _statement, _parameters, _context, _many) -> None:
                    if not (self._sqlite_bootstrapped or self._owns_sqlite_bootstrap()):
                        raise RuntimeError("SQLite dev schema has not passed 0220 bootstrap")

                event.listen(engine.sync_engine, "checkout", guarded_checkout)
                event.listen(engine.sync_engine, "engine_connect", track_connection)
                event.listen(engine.sync_engine, "before_cursor_execute", guarded_sql)
                engine = engine.execution_options(
                    schema_translate_map={module: None for module in ENABLED_MODULES}
                )
            self.engine = engine
            self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)

    async def connect(self) -> None:
        """Проверить соединение (Postgres) или создать таблицы (SQLite dev)."""
        self.init_engine()
        assert self.engine is not None

        if self.is_sqlite:
            import core.domain.models  # noqa: F401  — регистрация таблиц ядра
            import modules.procurement.receipt_documents  # noqa: F401 — FK model registration
            from config.modules import ENABLED_MODULES
            from core.db.base import Base

            for module in ENABLED_MODULES:
                try:
                    importlib.import_module(f"modules.{module}.models")
                except ModuleNotFoundError:
                    pass

            async with self._sqlite_lifecycle_lock:
                self._sqlite_bootstrapped = False
                if self._sqlite_has_active_leases():
                    raise RuntimeError("SQLite bootstrap requires all connections checked in")
                token = self._sqlite_bootstrap_context.set(asyncio.current_task())
                try:
                    async with self.engine.begin() as conn:
                        await conn.run_sync(_sqlite_bootstrap_0220, Base.metadata)
                    self._sqlite_bootstrapped = True
                finally:
                    self._sqlite_bootstrap_context.reset(token)
            logger.info("DB (sqlite dev): таблицы готовы")
        else:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            logger.info("DB: подключение успешно")

    async def disconnect(self) -> None:
        """Закрыть пул соединений (вызывается при остановке)."""
        if self.engine is not None:
            if self.is_sqlite:
                async with self._sqlite_lifecycle_lock:
                    self._sqlite_bootstrapped = False
                    if self._sqlite_has_active_leases():
                        raise RuntimeError("SQLite disconnect requires all connections checked in")
                    await self.engine.dispose()
            else:
                await self.engine.dispose()
            logger.info("DB: соединения закрыты")
