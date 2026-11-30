"""Persist atomic next-step/task command receipts.

The acknowledgement is append-only and is committed with the deal update,
task, CRM link, and transactional outbox event.
"""

import sqlalchemy as sa
from alembic import op

revision = "0222"
down_revision = "0221"
branch_labels = None
depends_on = None


def _require_postgresql(connection) -> None:
    if getattr(getattr(connection, "dialect", None), "name", None) != "postgresql":
        raise RuntimeError("Next-step task receipts require PostgreSQL")


def upgrade() -> None:
    connection = op.get_bind()
    _require_postgresql(connection)
    op.create_table(
        "deal_next_step_task_receipt",
        sa.Column("request_key", sa.String(36), primary_key=True),
        sa.Column("deal_id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("installation_revision", sa.Integer(), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), nullable=False),
        sa.Column("command_hash", sa.String(64), nullable=False),
        sa.Column("command", sa.JSON(), nullable=False),
        sa.Column("original_result", sa.JSON(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["deal_id"], ["sales.deal.id"], name="fk_next_step_receipt_deal"),
        sa.ForeignKeyConstraint(["organization_id"], ["accounting.organization.id"],
                                name="fk_next_step_receipt_organization"),
        sa.ForeignKeyConstraint(["actor_user_id"], ["app_user.id"], name="fk_next_step_receipt_actor"),
        sa.ForeignKeyConstraint(["task_id"], ["sales.deal_task.id"], name="fk_next_step_receipt_task"),
        sa.ForeignKeyConstraint(["event_id"], ["outbox_event.id"], name="fk_next_step_receipt_event"),
        sa.UniqueConstraint("task_id", name="uq_next_step_task_receipt_task"),
        sa.UniqueConstraint("event_id", name="uq_next_step_task_receipt_event"),
        sa.CheckConstraint("length(request_key) = 36", name="next_step_receipt_key_length"),
        sa.CheckConstraint("deal_id > 0 AND organization_id > 0 AND actor_user_id > 0",
                           name="next_step_receipt_ids_positive"),
        sa.CheckConstraint("installation_revision > 0", name="next_step_receipt_revision_positive"),
        sa.CheckConstraint("length(command_hash) = 64", name="next_step_receipt_hash_length"),
        schema="sales",
    )
    op.execute("""
        CREATE FUNCTION sales.reject_deal_next_step_task_receipt_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            RAISE EXCEPTION 'Next-step task receipts are immutable' USING ERRCODE = '23514';
        END $$
    """)
    op.execute("""
        CREATE TRIGGER immutable_deal_next_step_task_receipt
        BEFORE UPDATE OR DELETE ON sales.deal_next_step_task_receipt
        FOR EACH ROW EXECUTE FUNCTION sales.reject_deal_next_step_task_receipt_mutation()
    """)
    op.execute("""
        CREATE TRIGGER no_truncate_deal_next_step_task_receipt
        BEFORE TRUNCATE ON sales.deal_next_step_task_receipt
        FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_deal_next_step_task_receipt_mutation()
    """)


def downgrade() -> None:
    connection = op.get_bind()
    _require_postgresql(connection)
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if not isinstance(isolation, str) or isolation.lower() != "read committed":
        raise RuntimeError("Next-step task receipts require READ COMMITTED downgrade guard")
    connection.exec_driver_sql(
        "LOCK TABLE sales.deal_next_step_task_receipt IN ACCESS EXCLUSIVE MODE"
    )
    existing = connection.exec_driver_sql(
        "SELECT 1 FROM sales.deal_next_step_task_receipt LIMIT 1"
    ).first()
    if existing is not None:
        raise RuntimeError("Next-step task receipt history must be preserved; refusing downgrade")
    op.drop_table("deal_next_step_task_receipt", schema="sales")
    op.execute("DROP FUNCTION sales.reject_deal_next_step_task_receipt_mutation()")
