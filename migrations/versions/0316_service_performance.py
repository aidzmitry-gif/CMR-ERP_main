"""Preserve each confirmed service act and its exact automatic posting."""
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0316"
down_revision = "0315"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "service_performance",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False),
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("sales.deal_document.id"), nullable=False),
        sa.Column("document_version", sa.Integer(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("act_number", sa.String(80), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("entry_id", sa.Integer(), sa.ForeignKey("accounting.entry.id"), unique=True, nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.UniqueConstraint("organization_id", "document_id", "act_number", name="uq_service_performance_act"),
        sa.UniqueConstraint("organization_id", "request_key", name="uq_service_performance_request"),
        schema="sales",
    )
    op.create_index("ix_service_performance_document_id", "service_performance", ["document_id"], schema="sales")
    if op.get_bind().dialect.name == "postgresql":
        definition = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
        op.execute(sa.text(definition.replace(":", r"\:")))


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
            raise RuntimeError("Service act downgrade requires READ COMMITTED")
        op.execute("LOCK TABLE sales.deal_document, accounting.entry, accounting.line, "
                   "sales.service_performance IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT 1 FROM sales.service_performance LIMIT 1").first():
        raise RuntimeError("Cannot downgrade with posted service acts")
    if connection.dialect.name == "postgresql":
        op.execute("""
            DROP TRIGGER prevent_service_invoice_cancellation ON sales.deal_document;
            DROP TRIGGER require_service_performance ON accounting.entry;
            DROP TRIGGER prevent_service_entry_line_addition ON accounting.line;
            DROP FUNCTION sales.prevent_service_invoice_cancellation();
            DROP FUNCTION sales.require_service_performance();
            DROP FUNCTION sales.prevent_service_entry_line_addition();
            DROP TRIGGER check_service_performance ON sales.service_performance;
            DROP FUNCTION sales.check_service_performance();
        """)
    op.drop_table("service_performance", schema="sales")
