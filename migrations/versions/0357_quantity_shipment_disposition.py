"""Follow an exact zero-cost FIFO shipment through returns and warehouse resale."""

from pathlib import Path

from alembic import op

revision = "0357"
down_revision = "0356"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP FUNCTION accounting.quantity_shipment_disposition(integer,integer,integer,integer,date,integer)")
