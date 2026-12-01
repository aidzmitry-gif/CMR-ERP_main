"""Record and compensate reversible Work refusals."""

import sqlalchemy as sa
from alembic import op

revision = "0273"
down_revision = "0272"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.alter_column("deal", "lost_comment", type_=sa.String(2000), schema="sales")
    op.alter_column("deal", "lost_reason_code", type_=sa.String(128), schema="sales")
    op.create_table(
        "work_refusal_reversal",
        sa.Column("request_id", sa.String(36), sa.ForeignKey("sales.deal_loss_resolution.request_id"),
                  primary_key=True),
        sa.Column("source_event_id", sa.Integer, sa.ForeignKey("outbox_event.id"), nullable=False, unique=True),
        sa.Column("basis", sa.JSON, nullable=False),
        sa.Column("undone_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("restored_draft_revision", sa.BigInteger, nullable=True),
        sa.Column("restored_stage_event_id", sa.Integer, sa.ForeignKey("sales.deal_stage_event.id"), unique=True),
        sa.CheckConstraint(
            "(undone_at IS NULL AND restored_draft_revision IS NULL AND restored_stage_event_id IS NULL) OR "
            "(undone_at IS NOT NULL AND restored_draft_revision IS NOT NULL AND restored_draft_revision >= 3 "
            "AND restored_stage_event_id IS NOT NULL)",
            name="work_refusal_reversal_complete",
        ),
        schema="sales",
    )
    op.execute("""
        CREATE FUNCTION sales.guard_work_refusal_reversal() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND OLD.undone_at IS NULL AND NEW.undone_at IS NOT NULL
                AND (to_jsonb(OLD) - 'undone_at' - 'restored_draft_revision' - 'restored_stage_event_id')
                    = (to_jsonb(NEW) - 'undone_at' - 'restored_draft_revision' - 'restored_stage_event_id')
            THEN
                IF NOT EXISTS (
                    SELECT 1
                    FROM sales.deal_loss_request q
                    JOIN sales.deal d ON d.id = q.deal_id
                    JOIN sales.deal_stage_event e ON e.id = NEW.restored_stage_event_id AND e.deal_id = d.id
                    JOIN sales.sales_work_draft f ON f.deal_id = d.id AND f.organization_id = q.organization_id
                    WHERE q.id = OLD.request_id AND q.state = 'finalized'
                      AND e.id > (OLD.basis->>'loss_stage_event_id')::integer
                      AND e.from_stage = q.snapshot->>'lost_stage' AND e.to_stage = q.snapshot->>'stage'
                      AND e.changed_by = q.actor AND d.stage = e.to_stage AND d.funnel = q.snapshot->>'funnel'
                      AND d.closed_date IS NOT DISTINCT FROM OLD.basis->'before'->>'closed_date'
                      AND d.lost_comment IS NOT DISTINCT FROM OLD.basis->'before'->>'lost_comment'
                      AND d.lost_reason_code IS NOT DISTINCT FROM OLD.basis->'before'->>'lost_reason_code'
                      AND d.stage_changed_at = (OLD.basis->'before'->>'stage_changed_at')::timestamp
                      AND f.outcome = 'refusal'
                      AND f.installation_revision = (q.command->'work'->>'installation_revision')::integer
                      AND 'app_user:' || f.actor_user_id::text = q.command->'work'->>'principal'
                      AND f.work_day = (OLD.basis->'draft'->>'work_day')::date
                      AND f.revision = NEW.restored_draft_revision
                      AND f.revision = (OLD.basis->'draft'->>'revision')::bigint + 2
                      AND f.content::jsonb = (OLD.basis->'draft'->'content')::jsonb
                ) THEN RAISE EXCEPTION 'Work refusal compensation requires exact restored history and draft'; END IF;
                RETURN NEW;
            END IF;
            IF TG_OP = 'INSERT' AND NEW.undone_at IS NULL THEN RETURN NEW; END IF;
            RAISE EXCEPTION 'Work refusal evidence is immutable';
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_work_refusal_reversal
        BEFORE INSERT OR UPDATE OR DELETE ON sales.work_refusal_reversal
        FOR EACH ROW EXECUTE FUNCTION sales.guard_work_refusal_reversal()
    """)
    op.execute("""
        CREATE TRIGGER no_truncate_work_refusal_reversal BEFORE TRUNCATE ON sales.work_refusal_reversal
        FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_deal_next_step_task_receipt_mutation()
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    connection = op.get_bind()
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Work refusal reversals require a READ COMMITTED downgrade guard")
    connection.exec_driver_sql("LOCK TABLE sales.deal, sales.work_refusal_reversal IN ACCESS EXCLUSIVE MODE NOWAIT")
    if connection.exec_driver_sql("SELECT 1 FROM sales.work_refusal_reversal LIMIT 1").first():
        raise RuntimeError("Work refusal evidence must be preserved; refusing downgrade")
    if connection.exec_driver_sql("""
        SELECT 1 FROM sales.deal WHERE length(lost_comment) > 255 OR length(lost_reason_code) > 32 LIMIT 1
    """).first():
        raise RuntimeError("Loss reason and comment must be preserved; refusing downgrade")
    op.drop_table("work_refusal_reversal", schema="sales")
    op.execute("DROP FUNCTION sales.guard_work_refusal_reversal()")
    op.alter_column("deal", "lost_reason_code", type_=sa.String(32), schema="sales")
    op.alter_column("deal", "lost_comment", type_=sa.String(255), schema="sales")
