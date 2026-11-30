"""Add an optional deal catalog currency preference; no backfill or money change."""

import sqlalchemy as sa
from alembic import op

revision = "0213"
down_revision = "0212"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("deal", sa.Column("catalog_price_currency", sa.String(3), nullable=True), schema="sales")
    op.create_foreign_key(
        "fk_sales_deal_catalog_price_currency", "deal", "ref_currency",
        ["catalog_price_currency"], ["code"], source_schema="sales",
    )
    op.create_check_constraint(
        "catalog_price_currency_ascii", "deal",
        "catalog_price_currency IS NULL OR (length(catalog_price_currency) = 3 "
        "AND (catalog_price_currency COLLATE \"C\") ~ '^[A-Z]{3}$')",
        schema="sales",
    )


def downgrade() -> None:
    connection = op.get_bind()
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if not isinstance(isolation, str) or isolation.lower() != "read committed":
        raise RuntimeError("Deal catalog price currency downgrade requires READ COMMITTED")
    connection.exec_driver_sql("LOCK TABLE sales.deal IN ACCESS EXCLUSIVE MODE")
    override = connection.exec_driver_sql(
        "SELECT 1 FROM sales.deal WHERE catalog_price_currency IS NOT NULL LIMIT 1"
    ).first()
    if override is not None:
        raise RuntimeError("Cannot downgrade while deal catalog price currency overrides remain")
    # No audit, document, amount, or price history is altered by this downgrade.
    op.drop_constraint(
        op.f("ck_deal_catalog_price_currency_ascii"), "deal", schema="sales", type_="check",
    )
    op.drop_constraint(
        "fk_sales_deal_catalog_price_currency", "deal", schema="sales", type_="foreignkey",
    )
    op.drop_column("deal", "catalog_price_currency", schema="sales")
