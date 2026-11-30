"""Independently verify the first foreign service act against accounting sources."""
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0318"
down_revision = "0317"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        definition = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
        connection.execute(sa.text(definition.replace(":", r"\:")))


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP FUNCTION accounting.verify_first_foreign_service_value(integer,integer,date,jsonb,jsonb)")
