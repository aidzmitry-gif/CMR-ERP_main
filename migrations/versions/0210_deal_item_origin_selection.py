"""Persist a verified draft origin selection on a deal item."""

import sqlalchemy as sa
from alembic import op

revision = "0210"
down_revision = "0209"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("deal_item", sa.Column("origin_selection", sa.JSON(), nullable=True), schema="sales")


def downgrade() -> None:
    connection = op.get_bind()
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if not isinstance(isolation, str) or isolation.lower() != "read committed":
        raise RuntimeError("Origin selection downgrade requires READ COMMITTED")
    connection.exec_driver_sql(
        "LOCK TABLE sales.deal_item, sales.deal_item_request, sales.deal_document "
        "IN ACCESS EXCLUSIVE MODE"
    )
    live_selection = connection.execute(sa.text(
        "SELECT 1 FROM sales.deal_item WHERE origin_selection IS NOT NULL LIMIT 1"
    )).first()
    historical_receipt = connection.execute(sa.text(
        "SELECT 1 FROM sales.deal_item_request "
        "WHERE result::jsonb ? 'origin_selection' LIMIT 1"
    )).first()
    issued_snapshot = connection.execute(sa.text(
        "SELECT 1 FROM sales.deal_document "
        "WHERE snapshot_json::jsonb @> CAST(:marker AS jsonb) "
        "LIMIT 1"
    ), {"marker": '{"items":[{"origin_selection_version":1}]}'}).first()
    if live_selection is not None or historical_receipt is not None or issued_snapshot is not None:
        raise RuntimeError("Cannot downgrade while deal-item origin selection history remains")
    op.drop_column("deal_item", "origin_selection", schema="sales")
