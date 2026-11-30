"""Preserve versioned tender deadlines and submission facts."""

import sqlalchemy as sa
from alembic import op

revision = "0229"
down_revision = "0228"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "deal_tender_entry",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("deal_id", sa.Integer, sa.ForeignKey("sales.deal.id"), nullable=False),
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("accounting.organization.id")),
        sa.Column("action", sa.String(12), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("actor", sa.String(200), nullable=False),
        sa.Column("actor_subject", sa.String(256), nullable=False),
        sa.Column("recorded_at", sa.DateTime, nullable=False),
        sa.Column("deadline_at", sa.DateTime, nullable=False),
        sa.Column("deadline_version", sa.Integer),
        sa.Column("submitted_at", sa.DateTime),
        sa.Column("late_reason", sa.String(240)),
        sa.Column("correction_reason", sa.String(240)),
        sa.Column("stage_event_id", sa.Integer, sa.ForeignKey("sales.deal_stage_event.id")),
        sa.UniqueConstraint("deal_id", "request_key", name="uq_deal_tender_entry_request"),
        sa.CheckConstraint("""
            (action = 'deadline' AND deadline_version IS NULL AND submitted_at IS NULL
              AND stage_event_id IS NULL AND late_reason IS NULL AND correction_reason IS NULL)
            OR (action IN ('submit', 'correct') AND deadline_version IS NOT NULL AND submitted_at IS NOT NULL
              AND ((action = 'submit' AND stage_event_id IS NOT NULL AND correction_reason IS NULL)
                OR (action = 'correct' AND stage_event_id IS NULL AND correction_reason IS NOT NULL))
              AND ((submitted_at > deadline_at AND late_reason IS NOT NULL)
                OR (submitted_at <= deadline_at AND late_reason IS NULL)))
        """, name=op.f("ck_deal_tender_entry_tender_entry_shape")),
        schema="sales",
    )
    op.create_index("ix_deal_tender_entry_deal_version", "deal_tender_entry", ["deal_id", "id"], schema="sales")
    op.create_index("uq_deal_tender_entry_first_submission", "deal_tender_entry", ["deal_id"],
                    schema="sales", unique=True, postgresql_where=sa.text("action = 'submit'"))
    op.execute("""
        CREATE FUNCTION sales.guard_tender_entry_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Tender entries may only be appended';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_tender_entry_mutation BEFORE UPDATE OR DELETE OR TRUNCATE ON sales.deal_tender_entry
        FOR EACH STATEMENT EXECUTE FUNCTION sales.guard_tender_entry_mutation()
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("LOCK TABLE sales.deal, sales.deal_stage_event, sales.deal_tender_entry IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM sales.deal_tender_entry) THEN
                RAISE EXCEPTION 'Tender history must be preserved before removing its schema';
            END IF;
        END;
        $$
    """)
    op.drop_table("deal_tender_entry", schema="sales")
    op.execute("DROP FUNCTION sales.guard_tender_entry_mutation()")
