"""Preserve expected task results and participants independently of completion."""

import sqlalchemy as sa
from alembic import op

revision = "0284"
down_revision = "0283"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "deal_task_plan",
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("sales.deal_task.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("details", sa.JSON(), nullable=False),
        schema="sales",
    )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one().lower() != "read committed":
            raise RuntimeError("Task plan downgrade requires READ COMMITTED")
        connection.exec_driver_sql("LOCK TABLE sales.deal_task_plan IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT 1 FROM sales.deal_task_plan LIMIT 1").first():
        raise RuntimeError("Task plan data must be preserved before downgrading")
    receipts = sa.table("deal_task_create_receipt", sa.column("command", sa.JSON()), schema="sales")
    if connection.execute(sa.select(1).where(receipts.c.command["plan"].as_string().is_not(None)).limit(1)).first():
        raise RuntimeError("Task plan receipts must be preserved before downgrading")
    op.drop_table("deal_task_plan", schema="sales")
