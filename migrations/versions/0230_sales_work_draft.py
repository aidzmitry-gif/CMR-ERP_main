"""Keep personal sales drafts and their revision fences."""

import sqlalchemy as sa
from alembic import op

revision = "0230"
down_revision = "0229"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "sales_work_draft",
        sa.Column("organization_id", sa.Integer, sa.ForeignKey("accounting.organization.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("installation_revision", sa.Integer, primary_key=True),
        sa.Column("actor_user_id", sa.Integer, sa.ForeignKey("app_user.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("deal_id", sa.Integer, sa.ForeignKey("sales.deal.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("work_day", sa.Date, primary_key=True),
        sa.Column("outcome", sa.String(16), primary_key=True),
        sa.Column("revision", sa.BigInteger, nullable=False),
        sa.Column("content", sa.JSON(none_as_null=True)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("installation_revision > 0 AND revision > 0",
                           name=op.f("ck_sales_work_draft_sales_work_draft_positive_revision")),
        sa.CheckConstraint("outcome IN ('no_answer', 'quote', 'agreed', 'promise', 'refusal')",
                           name=op.f("ck_sales_work_draft_sales_work_draft_outcome")),
        schema="sales",
    )


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("LOCK TABLE sales.sales_work_draft IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM sales.sales_work_draft) THEN
                RAISE EXCEPTION 'Sales drafts and their revision fences must be preserved';
            END IF;
        END;
        $$
    """)
    op.drop_table("sales_work_draft", schema="sales")
