"""Store explicitly confirmed CRM receiving methods."""

import sqlalchemy as sa
from alembic import op

revision = "0277"
down_revision = "0276"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "deal_receiving_method",
        sa.Column("deal_id", sa.Integer(), sa.ForeignKey("sales.deal_ownership.deal_id"), primary_key=True),
        sa.Column("method", sa.String(16), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.CheckConstraint("revision > 0", name="crm_deal_receiving_positive_revision"),
        sa.CheckConstraint("method IN ('courier', 'pickup')", name="crm_deal_receiving_method_value"),
        schema="sales",
    )


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("LOCK TABLE sales.deal_receiving_method IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Receiving method downgrade requires READ COMMITTED';
            END IF;
            IF EXISTS (SELECT 1 FROM sales.deal_receiving_method) THEN
                RAISE EXCEPTION 'Preserve confirmed receiving methods before downgrading';
            END IF;
        END $$
    """)
    op.drop_table("deal_receiving_method", schema="sales")
