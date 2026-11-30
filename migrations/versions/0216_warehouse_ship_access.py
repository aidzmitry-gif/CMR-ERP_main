"""Add an independent explicit warehouse shipment capability."""

import sqlalchemy as sa
from alembic import op

revision = "0216"
down_revision = "0215"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "warehouse_employee_access",
        sa.Column("can_ship", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        schema="wms",
    )


def downgrade() -> None:
    connection = op.get_bind()
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if not isinstance(isolation, str) or isolation.lower() != "read committed":
        raise RuntimeError("Warehouse shipment access downgrade requires READ COMMITTED")

    connection.exec_driver_sql(
        "LOCK TABLE wms.warehouse_employee_access IN ACCESS EXCLUSIVE MODE"
    )
    assigned = connection.execute(
        sa.text("SELECT 1 FROM wms.warehouse_employee_access WHERE can_ship LIMIT 1")
    ).first()
    if assigned is not None:
        raise RuntimeError("Cannot downgrade while warehouse shipment access is assigned")

    op.drop_column("warehouse_employee_access", "can_ship", schema="wms")
