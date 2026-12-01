"""Retain one immutable reversal for each canceled Work contact."""

import sqlalchemy as sa
from alembic import op

revision = "0272"
down_revision = "0271"
branch_labels = None
depends_on = None
HISTORY_SOURCES = ("deal_stage_event", "crm_timeline_comment")


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "work_contact_reversal",
        sa.Column("request_key", sa.String(36), sa.ForeignKey("sales.deal_next_step_task_receipt.request_key"),
                  primary_key=True),
        sa.Column("undone_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("restored_draft_revision", sa.BigInteger, nullable=False),
        sa.CheckConstraint("restored_draft_revision >= 3", name="work_contact_reversal_revision"),
        schema="sales",
    )
    op.execute("""
        CREATE TRIGGER immutable_work_contact_reversal BEFORE UPDATE OR DELETE ON sales.work_contact_reversal
        FOR EACH ROW EXECUTE FUNCTION sales.reject_deal_next_step_task_receipt_mutation()
    """)
    for table in HISTORY_SOURCES:
        op.execute(f"""
            CREATE TRIGGER sales_work_contact_revision AFTER INSERT OR UPDATE OR DELETE ON sales.{table}
            FOR EACH ROW EXECUTE FUNCTION sales.advance_work_contact_revision('deal_id')
        """)
    op.execute("""
        CREATE TRIGGER sales_work_contact_revision
        AFTER INSERT OR DELETE OR UPDATE OF deal_id, channel, direction, author, text ON sales.message
        FOR EACH ROW EXECUTE FUNCTION sales.advance_work_contact_revision('deal_id')
    """)
    op.execute("""
        CREATE TRIGGER no_truncate_work_contact_reversal BEFORE TRUNCATE ON sales.work_contact_reversal
        FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_deal_next_step_task_receipt_mutation()
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    connection = op.get_bind()
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Work contact reversals require a READ COMMITTED downgrade guard")
    connection.exec_driver_sql("""
        LOCK TABLE sales.deal_next_step_task_receipt, sales.work_contact_reversal,
                   sales.message, sales.deal_stage_event, sales.crm_timeline_comment
        IN ACCESS EXCLUSIVE MODE NOWAIT
    """)
    if connection.exec_driver_sql("SELECT 1 FROM sales.work_contact_reversal LIMIT 1").first():
        raise RuntimeError("Work contact reversals must be preserved; refusing downgrade")
    if connection.exec_driver_sql("""
        SELECT 1 FROM sales.deal_next_step_task_receipt
        WHERE original_result -> 'undo_basis' ->> 'undo_version' = '1' LIMIT 1
    """).first():
        raise RuntimeError("Reversible Work contacts require continuous history capture; refusing downgrade")
    for table in ("message", *reversed(HISTORY_SOURCES)):
        op.execute(f"DROP TRIGGER sales_work_contact_revision ON sales.{table}")
    op.drop_table("work_contact_reversal", schema="sales")
