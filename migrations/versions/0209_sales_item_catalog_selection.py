"""Persist an explicit immutable catalog price selection on a deal item."""

import sqlalchemy as sa
from alembic import op

revision = "0209"
down_revision = "0208"
branch_labels = None
depends_on = None

_TABLE = "deal_item"
_SCHEMA = "sales"
_FK = "fk_deal_item_catalog_price_version"
_PAIR = "deal_item_catalog_selection_pair"
_NO_NET = "deal_item_catalog_selection_no_net_price"


def upgrade() -> None:
    op.add_column(_TABLE, sa.Column("catalog_price_version_id", sa.Integer(), nullable=True), schema=_SCHEMA)
    op.add_column(_TABLE, sa.Column("catalog_price_selected_on", sa.Date(), nullable=True), schema=_SCHEMA)
    op.create_foreign_key(
        _FK, _TABLE, "catalog_price_version", ["catalog_price_version_id"], ["id"],
        source_schema=_SCHEMA, referent_schema=_SCHEMA,
    )
    op.create_check_constraint(
        _PAIR, _TABLE,
        "(catalog_price_version_id IS NULL AND catalog_price_selected_on IS NULL) "
        "OR (catalog_price_version_id IS NOT NULL AND catalog_price_selected_on IS NOT NULL)",
        schema=_SCHEMA,
    )
    op.create_check_constraint(
        _NO_NET, _TABLE,
        "catalog_price_version_id IS NULL OR unit_price IS NULL",
        schema=_SCHEMA,
    )


def downgrade() -> None:
    connection = op.get_bind()
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Catalog selection downgrade requires READ COMMITTED")
    connection.exec_driver_sql("LOCK TABLE sales.deal_item IN ACCESS EXCLUSIVE MODE")
    selected = connection.execute(sa.text(
        "SELECT 1 FROM sales.deal_item "
        "WHERE catalog_price_version_id IS NOT NULL OR catalog_price_selected_on IS NOT NULL "
        "LIMIT 1"
    )).first()
    if selected is not None:
        raise RuntimeError("Cannot downgrade catalog selection while deal items retain saved bindings")
    op.drop_constraint(_NO_NET, _TABLE, schema=_SCHEMA, type_="check")
    op.drop_constraint(_PAIR, _TABLE, schema=_SCHEMA, type_="check")
    op.drop_constraint(_FK, _TABLE, schema=_SCHEMA, type_="foreignkey")
    op.drop_column(_TABLE, "catalog_price_selected_on", schema=_SCHEMA)
    op.drop_column(_TABLE, "catalog_price_version_id", schema=_SCHEMA)
