"""Persist immutable idempotency receipts for ordinary CRM task creation."""

import sqlalchemy as sa
from alembic import op

revision = "0223"
down_revision = "0222"
branch_labels = None
depends_on = None


def _require_postgresql(connection) -> None:
    if getattr(getattr(connection, "dialect", None), "name", None) != "postgresql":
        raise RuntimeError("Deal task create receipts require PostgreSQL")


def upgrade() -> None:
    connection = op.get_bind()
    _require_postgresql(connection)
    op.create_table(
        "deal_task_create_receipt",
        sa.Column("request_key", sa.String(36), primary_key=True),
        sa.Column("deal_id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("installation_revision", sa.Integer(), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), nullable=False),
        sa.Column("expected_principal", sa.String(64), nullable=False),
        sa.Column("command_hash", sa.String(64), nullable=False),
        sa.Column("command", sa.JSON(), nullable=False),
        sa.Column("original_result", sa.JSON(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("link_id", sa.Integer(), nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["deal_id"], ["sales.deal.id"], name="fk_deal_task_create_deal"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["accounting.organization.id"],
            name="fk_deal_task_create_organization",
        ),
        sa.ForeignKeyConstraint(["actor_user_id"], ["app_user.id"], name="fk_deal_task_create_actor"),
        sa.ForeignKeyConstraint(["task_id"], ["sales.deal_task.id"], name="fk_deal_task_create_task"),
        sa.ForeignKeyConstraint(
            ["link_id"], ["sales.deal_task_crm_link.id"], name="fk_deal_task_create_link",
        ),
        sa.ForeignKeyConstraint(["event_id"], ["outbox_event.id"], name="fk_deal_task_create_event"),
        sa.UniqueConstraint("task_id", name="uq_deal_task_create_receipt_task"),
        sa.UniqueConstraint("link_id", name="uq_deal_task_create_receipt_link"),
        sa.UniqueConstraint("event_id", name="uq_deal_task_create_receipt_event"),
        sa.CheckConstraint(
            "length(request_key) = 36",
            name=op.f("ck_deal_task_create_receipt_deal_task_create_key_length"),
        ),
        sa.CheckConstraint(
            "deal_id > 0 AND organization_id > 0 AND actor_user_id > 0",
            name=op.f("ck_deal_task_create_receipt_deal_task_create_ids_positive"),
        ),
        sa.CheckConstraint(
            "installation_revision > 0",
            name=op.f("ck_deal_task_create_receipt_deal_task_create_revision_positive"),
        ),
        sa.CheckConstraint(
            "length(command_hash) = 64",
            name=op.f("ck_deal_task_create_receipt_deal_task_create_hash_length"),
        ),
        sa.CheckConstraint(
            "expected_principal = 'app_user:' || CAST(actor_user_id AS VARCHAR)",
            name=op.f("ck_deal_task_create_receipt_deal_task_create_principal_actor"),
        ),
        schema="sales",
    )
    op.execute("""
        CREATE FUNCTION sales.reject_deal_task_create_receipt_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            RAISE EXCEPTION 'Deal task create receipts are immutable' USING ERRCODE = '23514';
        END $$
    """)
    op.execute("""
        CREATE TRIGGER immutable_deal_task_create_receipt
        BEFORE UPDATE OR DELETE ON sales.deal_task_create_receipt
        FOR EACH ROW EXECUTE FUNCTION sales.reject_deal_task_create_receipt_mutation()
    """)
    op.execute("""
        CREATE TRIGGER no_truncate_deal_task_create_receipt
        BEFORE TRUNCATE ON sales.deal_task_create_receipt
        FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_deal_task_create_receipt_mutation()
    """)


def downgrade() -> None:
    connection = op.get_bind()
    _require_postgresql(connection)
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if not isinstance(isolation, str) or isolation.lower() != "read committed":
        raise RuntimeError("Deal task create receipt downgrade requires READ COMMITTED")
    connection.exec_driver_sql(
        "LOCK TABLE sales.deal_task_create_receipt IN ACCESS EXCLUSIVE MODE"
    )
    existing = connection.exec_driver_sql(
        "SELECT 1 FROM sales.deal_task_create_receipt LIMIT 1"
    ).first()
    if existing is not None:
        raise RuntimeError("Deal task create receipt history must be preserved; refusing downgrade")
    op.drop_table("deal_task_create_receipt", schema="sales")
    op.execute("DROP FUNCTION sales.reject_deal_task_create_receipt_mutation()")
