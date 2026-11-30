"""Add explicit employee capabilities for each warehouse.

WMS depends on the enabled HR module for the employee identity foreign key.
"""

import sqlalchemy as sa
from alembic import op

revision = "0211"
down_revision = "0210"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "warehouse_employee_access",
        sa.Column("warehouse_id", sa.Integer(), nullable=False),
        sa.Column("employee_id", sa.Integer(), nullable=False),
        sa.Column("can_read", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("can_select", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("can_reserve", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.ForeignKeyConstraint(
            ["warehouse_id"],
            ["wms.warehouse_directory.id"],
            name="fk_wms_warehouse_employee_access_wh",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["hr.employee.id"],
            name="fk_wms_warehouse_employee_access_emp",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "warehouse_id", "employee_id", name="pk_wms_warehouse_employee_access"
        ),
        schema="wms",
    )


def downgrade() -> None:
    connection = op.get_bind()
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if not isinstance(isolation, str) or isolation.lower() != "read committed":
        raise RuntimeError("Warehouse access downgrade requires READ COMMITTED")

    connection.exec_driver_sql(
        "LOCK TABLE wms.warehouse_employee_access IN ACCESS EXCLUSIVE MODE"
    )
    existing_access = connection.execute(
        sa.text("SELECT 1 FROM wms.warehouse_employee_access LIMIT 1")
    ).first()
    if existing_access is not None:
        raise RuntimeError("Cannot downgrade while warehouse employee access rows remain")

    op.drop_table("warehouse_employee_access", schema="wms")
