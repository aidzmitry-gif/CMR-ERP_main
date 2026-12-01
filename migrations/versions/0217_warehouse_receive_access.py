"""Add an independent, explicitly granted warehouse receipt capability."""

import sqlalchemy as sa
from alembic import op

revision = "0217"
down_revision = "0216"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "warehouse_employee_access",
        sa.Column("can_receive", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        schema="wms",
    )


def downgrade() -> None:
    connection = op.get_bind()
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if not isinstance(isolation, str) or isolation.lower() != "read committed":
        raise RuntimeError("Warehouse receipt access downgrade requires READ COMMITTED")
    connection.exec_driver_sql("LOCK TABLE wms.warehouse_employee_access IN ACCESS EXCLUSIVE MODE")
    if connection.execute(sa.text(
        "SELECT 1 FROM wms.warehouse_employee_access WHERE can_receive LIMIT 1"
    )).first() is not None:
        raise RuntimeError("Cannot downgrade while warehouse receipt access is assigned")
    op.drop_column("warehouse_employee_access", "can_receive", schema="wms")
