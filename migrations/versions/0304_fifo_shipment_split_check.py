"""Verify signed FIFO shipment cost shares independently in PostgreSQL."""

from pathlib import Path

from alembic import op

revision = "0304"
down_revision = "0303"
branch_labels = None
depends_on = None

FUNCTION = "accounting.fifo_shipment_split_delta(integer,integer,text,jsonb,date,integer,numeric,numeric)"


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(f"DROP FUNCTION {FUNCTION}")
