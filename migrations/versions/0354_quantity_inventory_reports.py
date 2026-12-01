"""Expose verified quantity-only inventory movements to dated reports."""

from pathlib import Path

from alembic import op

revision = "0354"
down_revision = "0353"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP FUNCTION accounting.quantity_inventory_report_events(integer,date,text,text,text)")
