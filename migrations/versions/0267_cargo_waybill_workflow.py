"""Store confirmed cargo and bind paper and electronic waybills to one shipment."""

from pathlib import Path

from alembic import op

revision = "0267"
down_revision = "0266"
branch_labels = None
depends_on = None

_SCHEMA = Path(__file__).resolve().parents[2] / "modules" / "wms"
_STEPS = ("cargo_confirmation", "paper_waybill", "electronic_waybill")


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        for step in _STEPS:
            op.execute((_SCHEMA / f"{step}_guards.sql").read_text(encoding="utf-8"))


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        for step in reversed(_STEPS):
            op.execute((_SCHEMA / f"{step}_guards.down.sql").read_text(encoding="utf-8"))
