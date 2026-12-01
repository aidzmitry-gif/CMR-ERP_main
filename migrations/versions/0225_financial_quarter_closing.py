"""Register atomic financial quarter closing packages."""

from pathlib import Path

from alembic import op

revision = "0225"
down_revision = "0224"
branch_labels = None
depends_on = None


def _apply(direction: str) -> None:
    if op.get_context().dialect.name == "postgresql":
        sql = Path(__file__).with_suffix(f".{direction}.sql").read_text(encoding="utf-8")
        op.execute(sql)


def upgrade() -> None:
    _apply("up")


def downgrade() -> None:
    _apply("down")
