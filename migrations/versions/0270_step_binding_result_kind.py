"""Use the committed task kind, including results from the seller's queue."""

from alembic import op

revision = "0270"
down_revision = "0269"
branch_labels = None
depends_on = None


def _replace_binding_task_kind(expression: str) -> None:
    op.execute(f"""
        CREATE OR REPLACE FUNCTION sales.bind_committed_next_step_task() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO sales.deal_next_step_binding (deal_id, task_id)
            SELECT d.id, t.id
              FROM sales.deal AS d JOIN sales.deal_task AS t ON t.deal_id = d.id
             WHERE d.id = NEW.deal_id AND t.id = NEW.task_id AND t.source_ref IS NULL
               AND d.next_step = NEW.command->>'next_step'
               AND d.next_step_at = t.due_at AND t.kind = {expression}
               AND t.status = 'open' AND t.assignee_id = d.owner_id
            ON CONFLICT (deal_id) DO UPDATE SET task_id = EXCLUDED.task_id;
            IF FOUND THEN
                DELETE FROM sales.deal_meeting_step WHERE deal_id = NEW.deal_id;
            END IF;
            RETURN NEW;
        END;
        $$
    """)


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        _replace_binding_task_kind("NEW.original_result->'task'->>'kind'")


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        _replace_binding_task_kind("NEW.command->>'kind'")
