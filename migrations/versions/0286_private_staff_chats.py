"""Separate direct staff messages from customer communication."""

import sqlalchemy as sa
from alembic import op

revision = "0286"
down_revision = "0285"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "staff_thread",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False),
        sa.Column("deal_id", sa.Integer(), sa.ForeignKey("sales.deal.id")),
        sa.Column("member_a", sa.Integer(), sa.ForeignKey("app_user.id"), nullable=False),
        sa.Column("member_b", sa.Integer(), sa.ForeignKey("app_user.id"), nullable=False),
        sa.Column("read_a", sa.Integer(), server_default="0", nullable=False),
        sa.Column("read_b", sa.Integer(), server_default="0", nullable=False),
        sa.UniqueConstraint("organization_id", "deal_id", "member_a", "member_b",
                            name="staff_thread_pair_scope", postgresql_nulls_not_distinct=True),
        sa.CheckConstraint("member_a < member_b", name="staff_thread_sorted_pair"),
        schema="sales",
    )
    op.create_index("ix_sales_staff_thread_organization_id", "staff_thread", ["organization_id"], schema="sales")
    op.create_table(
        "staff_message",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("thread_id", sa.Integer(), sa.ForeignKey("sales.staff_thread.id"), nullable=False),
        sa.Column("sender_id", sa.Integer(), sa.ForeignKey("app_user.id"), nullable=False),
        sa.Column("request_key", sa.Uuid(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("thread_id", "sender_id", "request_key", name="staff_message_request"),
        sa.CheckConstraint("length(trim(body)) between 1 and 4000", name="staff_message_body_length"),
        schema="sales",
    )
    op.create_index("ix_sales_staff_message_thread_id", "staff_message", ["thread_id"], schema="sales")
    op.create_table(
        "chat_panel_preference",
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("app_user.id"), primary_key=True),
        sa.Column("split_groups", sa.Boolean(), nullable=False),
        schema="sales",
    )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one().lower() != "read committed":
            raise RuntimeError("Staff chat downgrade requires READ COMMITTED")
        connection.exec_driver_sql(
            "LOCK TABLE sales.staff_thread, sales.staff_message, sales.chat_panel_preference IN ACCESS EXCLUSIVE MODE",
        )
    if any(connection.exec_driver_sql(f"SELECT 1 FROM sales.{table} LIMIT 1").first()
           for table in ("staff_thread", "chat_panel_preference")):
        raise RuntimeError("Staff conversations and preferences must be preserved before downgrade")
    op.drop_table("chat_panel_preference", schema="sales")
    op.drop_table("staff_message", schema="sales")
    op.drop_table("staff_thread", schema="sales")
