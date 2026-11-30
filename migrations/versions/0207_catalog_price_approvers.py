"""Add organization-scoped catalog price publisher grants."""

import sqlalchemy as sa
from alembic import op

revision = "0207"
down_revision = "0206"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "catalog_price_access_grant",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("authority", sa.String(length=32), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.CheckConstraint("id > 0", name="catalog_price_grant_id_positive"),
        sa.CheckConstraint(
            "authority IN ('director', 'price_responsible')",
            name="catalog_price_grant_authority",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["accounting.organization.id"],
            name="fk_catalog_price_grant_organization",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["app_user.id"], name="fk_catalog_price_grant_user",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_catalog_price_access_grant"),
        sa.UniqueConstraint(
            "organization_id", "user_id", name="uq_catalog_price_grant_org_user",
        ),
        schema="sales",
    )


def downgrade():
    connection = op.get_bind()
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if isolation != "read committed":
        raise RuntimeError("Catalog price grants require a read committed downgrade guard")
    connection.exec_driver_sql(
        "LOCK TABLE sales.catalog_price_access_grant IN ACCESS EXCLUSIVE MODE"
    )
    count = connection.exec_driver_sql(
        "SELECT count(*) FROM sales.catalog_price_access_grant"
    ).scalar_one()
    if count:
        raise RuntimeError("Cannot downgrade while catalog price grants are populated")
    op.drop_table("catalog_price_access_grant", schema="sales")
