"""Materialize the default stage dictionary when no configuration has been saved."""

from __future__ import annotations

from hashlib import sha256

import sqlalchemy as sa
from alembic import op

revision = "0224"
down_revision = "0223"
branch_labels = None
depends_on = None

_COLUMNS = ("code", "title", "sort_order", "probability", "kind", "color", "funnel")
_CANON = (
    ("new", "Новая заявка", 0, 10, "normal", "#3B82F6", "new_clients"),
    ("qual", "Квалифицирован", 1, 25, "normal", "#8B5CF6", "new_clients"),
    ("price_req", "Цена запрошена", 2, 35, "normal", "#F59E0B", "new_clients"),
    ("has_price", "Есть цена", 3, 45, "normal", "#EAB308", "new_clients"),
    ("meeting", "Встреча назначена", 4, 55, "normal", "#14B8A6", "new_clients"),
    ("invoice", "Счёт отправлен", 5, 70, "normal", "#0EA5E9", "new_clients"),
    ("protected", "Счёт защищён", 6, 85, "normal", "#6366F1", "new_clients"),
    ("contract", "Договор/предоплата", 7, 95, "normal", "#10B981", "new_clients"),
    ("won", "Успех", 8, 100, "won", "#22C55E", "new_clients"),
    ("cond_lost", "Условный отказ", 9, 5, "cond_lost", "#F97316", "new_clients"),
    ("lost", "Отказ", 10, 0, "lost", "#EF4444", "new_clients"),
    ("rp_request", "Запрос повтор", 0, 30, "normal", "#3B82F6", "repeat_clients"),
    ("rp_invoice", "Счёт повтор", 1, 70, "normal", "#0EA5E9", "repeat_clients"),
    ("rp_contract", "Договор/предоплата", 2, 90, "normal", "#10B981", "repeat_clients"),
    ("rp_won", "Успех", 3, 100, "won", "#22C55E", "repeat_clients"),
    ("rp_lost", "Отказ", 4, 0, "lost", "#EF4444", "repeat_clients"),
    ("tn_announced", "Объявлен", 0, 15, "normal", "#3B82F6", "tenders"),
    ("tn_submitted", "Заявка подана", 1, 35, "normal", "#F59E0B", "tenders"),
    ("tn_bidding", "Торги", 2, 60, "normal", "#14B8A6", "tenders"),
    ("tn_won", "Выигран", 3, 100, "won", "#22C55E", "tenders"),
    ("tn_lost", "Проигран", 4, 0, "lost", "#EF4444", "tenders"),
)
_INSERT_GUARD = (
    " IF TG_OP='INSERT' AND NEW.is_active AND NEW.kind='lost'\n"
    "    AND EXISTS(SELECT 1 FROM sales.deal WHERE funnel=NEW.funnel AND stage=NEW.code)\n"
    " THEN RAISE EXCEPTION 'Cannot reclassify populated stage as lost'; END IF;\n"
)
_LOSS_STAGE_GUARD_SOURCE = "aa5450a73b468c9ad27011fea731f9becdfe0286f0ce78b43fc68e61f9a2ecaa"
_ACTIVE_GUARD = sa.text("""
    SELECT p.oid, p.prosrc, pg_get_functiondef(p.oid) AS definition, t.tgenabled::text AS tgenabled
    FROM pg_catalog.pg_proc AS p
    JOIN pg_catalog.pg_trigger AS t ON t.tgfoid = p.oid
    JOIN pg_catalog.pg_language AS l ON l.oid = p.prolang
    WHERE p.oid = 'sales.guard_loss_stage_definition()'::regprocedure
      AND t.tgrelid = 'sales.stage'::regclass
      AND t.tgname = 'deal_loss_stage_definition'
      AND t.tgtype = 31 AND NOT t.tgisinternal
      AND t.tgqual IS NULL AND t.tgnargs = 0 AND octet_length(t.tgargs) = 0
      AND t.tgattr::text = ''
      AND p.provolatile = 'v' AND NOT p.prosecdef AND p.proconfig IS NULL
      AND l.lanname = 'plpgsql' AND current_setting('session_replication_role') = 'origin'
""")


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.get_isolation_level() != "READ COMMITTED":
        raise RuntimeError("Stage dictionary restoration requires READ COMMITTED")

    with connection.begin_nested():
        # A Stage writer takes its table lock before its trigger takes the advisory lock.
        connection.exec_driver_sql("LOCK TABLE sales.stage IN SHARE ROW EXCLUSIVE MODE")
        connection.exec_driver_sql("SELECT pg_advisory_xact_lock(1935764588, 1)")
        if connection.exec_driver_sql("SELECT 1 FROM sales.stage LIMIT 1").scalar() is not None:
            return

        guard = connection.execute(_ACTIVE_GUARD).mappings().one()
        source = guard["prosrc"]
        definition = guard["definition"]
        if (guard["tgenabled"] != "O"
                or sha256(source.encode("utf-8")).hexdigest() != _LOSS_STAGE_GUARD_SOURCE
                or source.count(_INSERT_GUARD) != 1 or definition.count(source) != 1):
            raise RuntimeError("Unexpected existing stage definition trigger")

        # The table write lock lasts until commit. Restore the exact function before it is released.
        connection.exec_driver_sql(definition.replace(source, source.replace(_INSERT_GUARD, "")))
        rows = [dict(zip(_COLUMNS, row, strict=True), description="", is_active=True) for row in _CANON]
        target = sa.table(
            "stage", *(sa.column(key) for key in rows[0]), schema="sales",
        )
        connection.execute(sa.insert(target), rows)
        written = connection.execute(sa.select(
            *(target.c[key] for key in (*_COLUMNS, "description", "is_active")),
        )).tuples().all()
        if sorted(tuple(row) for row in written) != sorted((*row, "", True) for row in _CANON):
            raise RuntimeError("Restored stage dictionary differs from the reviewed defaults")
        connection.exec_driver_sql(definition)
        if connection.execute(_ACTIVE_GUARD).mappings().one() != guard:
            raise RuntimeError("Restored stage trigger differs from the original")


def downgrade() -> None:
    # Materialized stages become ordinary configuration. They remain valid on the older schema.
    pass
