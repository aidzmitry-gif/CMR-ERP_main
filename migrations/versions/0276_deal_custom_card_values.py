"""Keep user-defined CRM deal values across template versions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0276"
down_revision = "0275"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "deal_custom_card_values",
        sa.Column("deal_id", sa.Integer(), sa.ForeignKey("sales.deal_ownership.deal_id"), primary_key=True),
        sa.Column("funnel", sa.String(32), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("values", JSONB(), nullable=False),
        sa.CheckConstraint("revision > 0", name="crm_deal_custom_positive_revision"),
        sa.CheckConstraint("jsonb_typeof(\"values\") = 'object'", name="crm_deal_custom_object"),
        schema="sales",
    )


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("LOCK TABLE sales.deal_custom_card_values IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'CRM custom field downgrade requires READ COMMITTED';
            END IF;
            IF EXISTS (SELECT 1 FROM sales.deal_custom_card_values) THEN
                RAISE EXCEPTION 'CRM custom field data must be preserved before downgrading';
            END IF;
        END $$
    """)
    op.drop_table("deal_custom_card_values", schema="sales")
