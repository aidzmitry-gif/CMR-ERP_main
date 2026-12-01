"""Use one index for line and organization lookups in the input VAT register."""

from alembic import op

revision = "0380"
down_revision = "0379"
branch_labels = None
depends_on = None

TABLE = "input_vat_register_entry"
SCHEMA = "accounting"
LINE_INDEX = "ix_accounting_input_vat_register_entry_line_id"
LINE_ORG_INDEX = "ix_input_vat_register_line_org"


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.create_index(LINE_ORG_INDEX, TABLE, ["line_id", "organization_id"], schema=SCHEMA)
        op.drop_index(LINE_INDEX, table_name=TABLE, schema=SCHEMA)


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.create_index(LINE_INDEX, TABLE, ["line_id"], schema=SCHEMA)
        op.drop_index(LINE_ORG_INDEX, table_name=TABLE, schema=SCHEMA)
