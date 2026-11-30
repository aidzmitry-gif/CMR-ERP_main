"""Add default-off, receipt-bound native origin guards without rewriting old guards."""

from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0208"
down_revision = "0207"
branch_labels = None
depends_on = None

_PARTICIPANT_TABLES = (
    "invoice_reservation",
    "reservation_version",
    "physical_shipment_act",
    "physical_shipment_line",
    "invoice_reservation_release",
    "invoice_reservation_release_line",
    "invoice_remainder_release",
    "invoice_remainder_release_line",
)
_PROTECTED_TABLES = (
    "warehouse_directory",
    "stock_movement",
    "receipt",
    "receipt_line",
    "primary_receipt_binding",
    *_PARTICIPANT_TABLES,
)
# Reverse installation order; no CASCADE and no deletion of pre-existing guards.
_FUNCTIONS = (
    "wms.native_origin_guard_truncate()",
    "wms.native_origin_validate_participant()",
    "wms.native_origin_guard_participant()",
    "wms.native_origin_guard_stock_movement()",
    "wms.native_origin_validate_scope(integer, text, text)",
    "wms.native_origin_validate_document(integer)",
    "wms.native_origin_events(integer)",
    "wms.native_origin_validate_package(text, integer)",
    "wms.native_origin_validate_before(integer, text, integer, jsonb)",
    "wms.native_origin_validate_reservation(integer)",
    "wms.native_origin_subtract_slices(jsonb, jsonb)",
    "wms.native_origin_validate_slices(jsonb, numeric, integer, integer, text, text)",
    "wms.native_origin_validate_receipt_movement(integer)",
    "wms.native_origin_guard_receipt()",
    "wms.native_origin_guard_warehouse()",
    "wms.native_origin_policy_matches(integer, jsonb)",
    "wms.native_origin_history_exists(integer, text)",
    "wms.native_origin_lock_snapshot(jsonb)",
    "wms.native_origin_lock_names(text, text)",
    "wms.native_origin_lock_name(text)",
    "wms.native_origin_qty(jsonb)",
    "wms.native_origin_id(jsonb)",
    "wms.native_origin_keys(jsonb, text[])",
    "wms.native_origin_require(boolean, text)",
)


def upgrade():
    connection = op.get_bind()
    canonical = connection.exec_driver_sql(
        "SELECT provolatile FROM pg_proc "
        "WHERE oid=to_regprocedure('accounting.financial_sha(jsonb)')"
    ).scalar_one_or_none()
    if canonical != "i":
        raise RuntimeError("Existing immutable accounting.financial_sha(jsonb) is required")
    op.add_column(
        "warehouse_directory",
        sa.Column("origin_tracking_required", sa.Boolean(), server_default=sa.false(), nullable=False),
        schema="wms",
    )
    root = Path(__file__).resolve().parents[2]
    op.execute((root / "modules" / "wms" / "native_origin_guards.sql").read_text(encoding="utf-8"))


def downgrade():
    connection = op.get_bind()
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Native origin downgrade requires read committed isolation")
    connection.exec_driver_sql(
        "LOCK TABLE " + ", ".join(f"wms.{table}" for table in _PROTECTED_TABLES)
        + " IN ACCESS EXCLUSIVE MODE"
    )
    # Refuse even malformed/partial native snapshots, rather than deleting evidence.
    protected = connection.execute(sa.text("""
        SELECT EXISTS (SELECT 1 FROM wms.warehouse_directory WHERE origin_tracking_required)
        OR EXISTS (
            SELECT 1 FROM (
                SELECT snapshot::jsonb AS snap FROM wms.invoice_reservation
                UNION ALL SELECT snapshot::jsonb FROM wms.physical_shipment_act
                UNION ALL SELECT snapshot::jsonb FROM wms.invoice_reservation_release
                UNION ALL SELECT snapshot::jsonb FROM wms.invoice_remainder_release
            ) history
            WHERE snap ?| ARRAY['origin_policy', 'command_digest', 'command']
               OR jsonb_path_exists(snap, '$.**.origin_slices')
               OR jsonb_path_exists(snap, '$.**.warehouse_id')
        )
        OR EXISTS (SELECT 1 FROM wms.stock_movement WHERE doc_ref LIKE :pending_reference)
    """), {"pending_reference": "native-origin-pending:%"}).scalar_one()
    if protected:
        raise RuntimeError("Native origin policy/history must be preserved; refusing downgrade")
    for name, table in (
        ("native_origin_warehouse_guard", "warehouse_directory"),
        ("native_origin_receipt_guard", "receipt"),
        ("native_origin_stock_movement_guard", "stock_movement"),
        ("native_origin_stock_movement_complete", "stock_movement"),
    ):
        connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name} ON wms.{table}")
    for table in _PARTICIPANT_TABLES:
        for suffix in ("lock", "complete"):
            connection.exec_driver_sql(
                f"DROP TRIGGER IF EXISTS native_origin_{table}_{suffix} ON wms.{table}"
            )
    for table in _PROTECTED_TABLES:
        connection.exec_driver_sql(
            f"DROP TRIGGER IF EXISTS native_origin_{table}_truncate ON wms.{table}"
        )
    for function in _FUNCTIONS:
        connection.exec_driver_sql(f"DROP FUNCTION IF EXISTS {function}")
    op.drop_column("warehouse_directory", "origin_tracking_required", schema="wms")
