"""Validate frozen invoice amounts independently before saving a shipment receipt."""

from pathlib import Path

from alembic import op

revision = "0227"
down_revision = "0226"
branch_labels = None
depends_on = None


def _apply(direction: str) -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(f".{direction}.sql").read_text(encoding="utf-8"))


def upgrade() -> None:
    _apply("up")


def downgrade() -> None:
    _apply("down")
