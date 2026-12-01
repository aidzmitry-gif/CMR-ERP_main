"""Verify exact late freight allocation from sealed FIFO return history in PostgreSQL."""

from pathlib import Path

from alembic import op

revision = "0359"
down_revision = "0358"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("""
            DROP FUNCTION accounting.quantity_shipment_expense_distribution(integer,integer,integer,integer,date,integer,numeric)
        """)
