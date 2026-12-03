"""Preserve a resolved Bitrix task's link to its ERP lead."""

import sqlalchemy as sa
from alembic import op

revision = "0387"
down_revision = "0386"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("deal_task_crm_link", sa.Column("lead_id", sa.Integer()), schema="sales")
    op.create_foreign_key(
        op.f("fk_deal_task_crm_link_lead_id_lead"),
        "deal_task_crm_link", "lead", ["lead_id"], ["id"],
        source_schema="sales", referent_schema="leads",
    )
    op.create_check_constraint(
        op.f("ck_deal_task_crm_link_lead_target"), "deal_task_crm_link",
        "lead_id IS NULL OR (entity_type IS NOT NULL AND entity_type = 'L' AND deal_id IS NULL)",
        schema="sales",
    )
    op.create_index(
        op.f("ix_sales_deal_task_crm_link_lead_id"), "deal_task_crm_link", ["lead_id"], schema="sales",
    )


def downgrade() -> None:
    op.execute("LOCK TABLE sales.deal_task_crm_link IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM sales.deal_task_crm_link WHERE lead_id IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade: resolved task lead links would be lost';
            END IF;
        END $$;
    """)
    op.drop_index(op.f("ix_sales_deal_task_crm_link_lead_id"), table_name="deal_task_crm_link", schema="sales")
    op.drop_constraint(op.f("ck_deal_task_crm_link_lead_target"), "deal_task_crm_link", type_="check", schema="sales")
    op.drop_constraint(op.f("fk_deal_task_crm_link_lead_id_lead"), "deal_task_crm_link", type_="foreignkey", schema="sales")
    op.drop_column("deal_task_crm_link", "lead_id", schema="sales")
