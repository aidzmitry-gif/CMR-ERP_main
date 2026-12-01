"""Keep the active atomic next-step task separate from its immutable receipt."""

import sqlalchemy as sa
from alembic import op

revision = "0269"
down_revision = "0268"
branch_labels = None
depends_on = None

ACTIVE_TASK = "('open', 'in_progress', 'awaiting_control', 'postponed')"


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return

    op.create_table(
        "deal_next_step_binding",
        sa.Column("deal_id", sa.Integer, sa.ForeignKey("sales.deal.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("task_id", sa.Integer, sa.ForeignKey("sales.deal_next_step_task_receipt.task_id"), nullable=False),
        sa.ForeignKeyConstraint(
            ("task_id", "deal_id"), ("sales.deal_task.id", "sales.deal_task.deal_id"),
            name="fk_deal_next_step_binding_task_deal", ondelete="CASCADE",
        ),
        schema="sales",
    )
    op.execute("""
        CREATE FUNCTION sales.bind_committed_next_step_task() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO sales.deal_next_step_binding (deal_id, task_id)
            SELECT d.id, t.id
              FROM sales.deal AS d JOIN sales.deal_task AS t ON t.deal_id = d.id
             WHERE d.id = NEW.deal_id AND t.id = NEW.task_id AND t.source_ref IS NULL
               AND d.next_step = NEW.command->>'next_step'
               AND d.next_step_at = t.due_at AND t.kind = NEW.command->>'kind'
               AND t.status = 'open' AND t.assignee_id = d.owner_id
            ON CONFLICT (deal_id) DO UPDATE SET task_id = EXCLUDED.task_id;
            IF FOUND THEN
                DELETE FROM sales.deal_meeting_step WHERE deal_id = NEW.deal_id;
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION sales.clear_deal_next_step_binding() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM sales.deal_next_step_binding WHERE deal_id = NEW.id;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION sales.clear_edited_next_step_task() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM sales.deal_next_step_binding WHERE task_id = NEW.id AND deal_id = NEW.deal_id;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION sales.clear_next_step_binding_for_meeting() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            DELETE FROM sales.deal_next_step_binding WHERE deal_id = NEW.deal_id;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER sales_bind_committed_next_step_task
        AFTER INSERT ON sales.deal_next_step_task_receipt
        FOR EACH ROW EXECUTE FUNCTION sales.bind_committed_next_step_task()
    """)
    op.execute("""
        CREATE TRIGGER sales_clear_deal_next_step_binding
        AFTER UPDATE OF next_step, next_step_at ON sales.deal
        FOR EACH ROW
        WHEN (OLD.next_step IS DISTINCT FROM NEW.next_step OR OLD.next_step_at IS DISTINCT FROM NEW.next_step_at)
        EXECUTE FUNCTION sales.clear_deal_next_step_binding()
    """)
    op.execute(f"""
        CREATE TRIGGER sales_clear_edited_next_step_task
        AFTER UPDATE OF title, due_at, kind, source_ref, status ON sales.deal_task
        FOR EACH ROW
        WHEN (OLD.title IS DISTINCT FROM NEW.title OR OLD.due_at IS DISTINCT FROM NEW.due_at
              OR OLD.kind IS DISTINCT FROM NEW.kind OR OLD.source_ref IS DISTINCT FROM NEW.source_ref
              OR NEW.status NOT IN {ACTIVE_TASK})
        EXECUTE FUNCTION sales.clear_edited_next_step_task()
    """)
    op.execute("""
        CREATE TRIGGER sales_clear_next_step_binding_for_meeting
        AFTER INSERT OR UPDATE ON sales.deal_meeting_step
        FOR EACH ROW EXECUTE FUNCTION sales.clear_next_step_binding_for_meeting()
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE sales.deal, sales.deal_task, sales.deal_next_step_task_receipt,
                   sales.deal_meeting_step, sales.deal_next_step_binding IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM sales.deal_next_step_binding) THEN
                RAISE EXCEPTION 'Current next-step task bindings must be preserved before downgrading';
            END IF;
        END;
        $$
    """)
    op.execute("DROP TRIGGER sales_bind_committed_next_step_task ON sales.deal_next_step_task_receipt")
    op.execute("DROP TRIGGER sales_clear_deal_next_step_binding ON sales.deal")
    op.execute("DROP TRIGGER sales_clear_edited_next_step_task ON sales.deal_task")
    op.execute("DROP TRIGGER sales_clear_next_step_binding_for_meeting ON sales.deal_meeting_step")
    op.execute("DROP FUNCTION sales.bind_committed_next_step_task()")
    op.execute("DROP FUNCTION sales.clear_deal_next_step_binding()")
    op.execute("DROP FUNCTION sales.clear_edited_next_step_task()")
    op.execute("DROP FUNCTION sales.clear_next_step_binding_for_meeting()")
    op.drop_table("deal_next_step_binding", schema="sales")
