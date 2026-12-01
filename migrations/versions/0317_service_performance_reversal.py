"""Verify append-only service act reversals and reopen exact invoice balances."""
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0317"
down_revision = "0316"
branch_labels = None
depends_on = None

FUNCTION_PATCHES = {
    "check_service_performance": (
        ("    already numeric;", """    already numeric;
    recognized_net numeric;
    recognized_gross numeric;
    has_reversal boolean;"""),
        ("""SELECT coalesce(sum((l->>'quantity')::numeric * 100),0), max((a.snapshot->'result'->>'performed_on')::date)
            INTO already, last_performed
            FROM sales.service_performance a CROSS JOIN LATERAL jsonb_array_elements(a.snapshot::jsonb->'result'->'lines') l""",
         """SELECT coalesce(sum((l->>'quantity')::numeric * 100) FILTER (WHERE r.performance_id IS NULL),0),
            greatest(max((a.snapshot->'result'->>'performed_on')::date), max(r.reversed_on)),
            coalesce(sum((l->>'net')::numeric * 100) FILTER (WHERE r.performance_id IS NULL),0),
            coalesce(sum((l->>'gross')::numeric * 100) FILTER (WHERE r.performance_id IS NULL),0),
            coalesce(bool_or(r.performance_id IS NOT NULL),false)
            INTO already, last_performed, recognized_net, recognized_gross, has_reversal
            FROM sales.service_performance a
            LEFT JOIN sales.service_performance_reversal r ON r.performance_id=a.id
            CROSS JOIN LATERAL jsonb_array_elements(a.snapshot::jsonb->'result'->'lines') l"""),
        ("        old_gross := div", """        IF has_reversal THEN
            ordered := ordered-already;
            already := 0;
            line_net := line_net-recognized_net;
            line_gross := line_gross-recognized_gross;
        END IF;
        old_gross := div"""),
    ),
    "require_service_performance": (
        ("""SELECT 1 FROM sales.service_performance WHERE entry_id=NEW.correction_of
    ) THEN""", """SELECT 1 FROM sales.service_performance WHERE entry_id=NEW.correction_of
    ) AND NOT EXISTS (
        SELECT 1 FROM sales.service_performance_reversal WHERE entry_id=NEW.id
    ) THEN"""),
    ),
    "prevent_service_entry_line_addition": (
        ("AND operation='customer_service_sale' FOR UPDATE;",
         "AND operation IN ('customer_service_sale','customer_service_reversal') FOR UPDATE;"),
        ("IF FOUND AND EXISTS (SELECT 1 FROM sales.service_performance WHERE entry_id=NEW.entry_id) THEN",
         """IF FOUND AND (EXISTS (SELECT 1 FROM sales.service_performance WHERE entry_id=NEW.entry_id)
        OR EXISTS (SELECT 1 FROM sales.service_performance_reversal WHERE entry_id=NEW.entry_id)) THEN"""),
    ),
    "prevent_service_invoice_cancellation": (
        ("SELECT 1 FROM sales.service_performance WHERE document_id=OLD.id",
         """SELECT 1 FROM sales.service_performance a WHERE a.document_id=OLD.id AND NOT EXISTS
            (SELECT 1 FROM sales.service_performance_reversal r WHERE r.performance_id=a.id)"""),
    ),
}


def execute_sql(connection, definition):
    connection.execute(sa.text(definition.replace(":", r"\:")))


def rewrite_functions(connection, *, restore=False):
    for name, replacements in FUNCTION_PATCHES.items():
        definition = connection.exec_driver_sql(
            f"SELECT pg_get_functiondef('sales.{name}()'::regprocedure)"
        ).scalar_one()
        for before, after in replacements:
            old, new = (after, before) if restore else (before, after)
            if definition.count(old) != 1:
                raise RuntimeError(f"Unexpected definition of sales.{name}")
            definition = definition.replace(old, new)
        execute_sql(connection, definition)


def upgrade():
    op.create_table(
        "service_performance_reversal",
        sa.Column("performance_id", sa.String(36), sa.ForeignKey("sales.service_performance.id"), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False),
        sa.Column("entry_id", sa.Integer(), sa.ForeignKey("accounting.entry.id"), nullable=False, unique=True),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("reversed_on", sa.Date(), nullable=False),
        sa.Column("command", sa.JSON(), nullable=False),
        sa.UniqueConstraint("organization_id", "request_key", name="uq_service_reversal_request"),
        schema="sales",
    )
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        execute_sql(connection, Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        rewrite_functions(connection)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
            raise RuntimeError("Service act reversal downgrade requires READ COMMITTED")
        op.execute("LOCK TABLE sales.deal_document, accounting.entry, accounting.line, sales.service_performance, "
                   "sales.service_performance_reversal IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT 1 FROM sales.service_performance_reversal LIMIT 1").first():
        raise RuntimeError("Cannot downgrade with reversed service acts")
    if connection.dialect.name == "postgresql":
        rewrite_functions(connection, restore=True)
        op.execute("""
            DROP TRIGGER require_service_performance_reversal ON accounting.entry;
            DROP FUNCTION sales.require_service_performance_reversal();
            DROP TRIGGER check_service_performance_reversal ON sales.service_performance_reversal;
            DROP FUNCTION sales.check_service_performance_reversal();
        """)
    op.drop_table("service_performance_reversal", schema="sales")
