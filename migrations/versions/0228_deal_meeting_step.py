"""Store the task supplying a deal's current next step."""

import sqlalchemy as sa
from alembic import op

revision = "0228"
down_revision = "0227"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_unique_constraint("uq_deal_task_id_deal_id", "deal_task", ["id", "deal_id"], schema="sales")
    op.create_table(
        "deal_meeting_step",
        sa.Column("deal_id", sa.Integer, sa.ForeignKey("sales.deal.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("task_id", sa.Integer, nullable=False),
        sa.ForeignKeyConstraint(
            ("task_id", "deal_id"), ("sales.deal_task.id", "sales.deal_task.deal_id"),
            name="fk_deal_meeting_step_task_deal", ondelete="CASCADE",
        ),
        schema="sales",
    )
    op.execute("""
        CREATE FUNCTION sales.clear_deal_meeting_step() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM sales.deal_meeting_step WHERE deal_id = NEW.id;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER sales_clear_deal_meeting_step
        AFTER UPDATE OF next_step, next_step_at ON sales.deal
        FOR EACH ROW
        WHEN (OLD.next_step IS DISTINCT FROM NEW.next_step OR OLD.next_step_at IS DISTINCT FROM NEW.next_step_at)
        EXECUTE FUNCTION sales.clear_deal_meeting_step()
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("LOCK TABLE sales.deal, sales.deal_task, sales.deal_meeting_step IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM sales.deal_meeting_step) THEN
                RAISE EXCEPTION 'Current meeting step bindings must be preserved before removing their schema';
            END IF;
        END;
        $$
    """)
    op.execute("DROP TRIGGER sales_clear_deal_meeting_step ON sales.deal")
    op.execute("DROP FUNCTION sales.clear_deal_meeting_step()")
    op.drop_table("deal_meeting_step", schema="sales")
    op.drop_constraint("uq_deal_task_id_deal_id", "deal_task", schema="sales", type_="unique")
