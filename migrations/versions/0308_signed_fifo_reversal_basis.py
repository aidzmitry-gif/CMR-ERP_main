"""Independently reconstruct and compare the complete signed FIFO reversal basis."""

from pathlib import Path

from alembic import op

revision = "0308"
down_revision = "0307"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        DROP FUNCTION accounting.validate_split_pool_reversal_basis(integer,integer,date,integer,jsonb);
        DROP FUNCTION accounting.split_pool_reversal_basis(integer,integer,date,integer);
        DROP FUNCTION accounting.fifo_shipment_split_delta(integer,integer,text,jsonb,date,integer,numeric,numeric,boolean);
    """)
