"""Independently verify foreign shipment valuation against PostgreSQL originals."""

from pathlib import Path

from alembic import op

revision = "0243"
down_revision = "0242"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8-sig"))


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("""
            DROP FUNCTION accounting.verify_fx_shipment_value(integer, integer, jsonb);
            DROP FUNCTION accounting.fx_shipment_share(numeric, numeric, numeric);
            DROP FUNCTION accounting.fx_shipment_normalized_rate(numeric, integer, numeric);
            DROP FUNCTION accounting.frozen_shipment_commercial_for_currency(integer, integer, text);
        """)
