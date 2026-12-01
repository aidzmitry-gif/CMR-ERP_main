"""Add immutable native WMS custody receipts for client returns."""

import sqlalchemy as sa
from alembic import op

revision = "0232"
down_revision = "0231"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "shipment_return_intake",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("organization_id", sa.Integer,
                  sa.ForeignKey("accounting.organization.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("act_id", sa.Integer,
                  sa.ForeignKey("wms.physical_shipment_act.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("warehouse_id", sa.Integer,
                  sa.ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("warehouse", sa.String(128), nullable=False),
        sa.Column("source_key", sa.String(36), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("accepted_on", sa.Date, nullable=False),
        sa.Column("act_digest", sa.String(64), nullable=False),
        sa.Column("baseline_record_id", sa.Integer,
                  sa.ForeignKey("accounting.shipment_return_reconciliation.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("baseline_record_digest", sa.String(64), nullable=False),
        sa.Column("baseline_cutoff_date", sa.Date, nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("custody_reference", sa.String(255), nullable=False),
        sa.Column("status", sa.String(24), server_default="pending_control", nullable=False),
        sa.Column("evidence_refs", sa.JSON, nullable=False),
        sa.Column("snapshot", sa.JSON, nullable=False),
        sa.Column("record_digest", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("organization_id", "request_key", name="uq_return_intake_org_request"),
        sa.CheckConstraint("organization_id > 0 AND act_id > 0 AND baseline_record_id > 0",
                           name=op.f("ck_shipment_return_intake_return_intake_positive_anchors")),
        sa.CheckConstraint("warehouse_id > 0",
                           name=op.f("ck_shipment_return_intake_return_intake_warehouse_positive")),
        sa.CheckConstraint("status = 'pending_control'",
                           name=op.f("ck_shipment_return_intake_return_intake_pending_control")),
        sa.CheckConstraint("baseline_cutoff_date <= accepted_on",
                           name=op.f("ck_shipment_return_intake_return_intake_baseline_not_future")),
        sa.CheckConstraint("length(act_digest) = 64 AND length(baseline_record_digest) = 64 "
                           "AND length(request_digest) = 64 AND length(record_digest) = 64",
                           name=op.f("ck_shipment_return_intake_return_intake_digest_lengths")),
        schema="wms",
    )
    op.create_index(
        "ix_return_intake_source_id",
        "shipment_return_intake",
        ["organization_id", "source_key", "id"],
        schema="wms",
    )
    op.create_table(
        "shipment_return_intake_line",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("intake_id", sa.Integer,
                  sa.ForeignKey("wms.shipment_return_intake.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("line_source", sa.String(200), nullable=False),
        sa.Column("lot", sa.String(200), nullable=False),
        sa.Column("receipt_line_id", sa.Integer,
                  sa.ForeignKey("wms.receipt_line.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_movement_id", sa.Integer,
                  sa.ForeignKey("wms.stock_movement.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("warehouse_id", sa.Integer,
                  sa.ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("warehouse", sa.String(128), nullable=False),
        sa.Column("sku_code", sa.String(64), nullable=False),
        sa.Column("accepted_quantity", sa.Numeric(14, 2), nullable=False),
        sa.UniqueConstraint("intake_id", "line_source", "lot", "receipt_line_id",
                            name="uq_return_intake_line_lot"),
        sa.CheckConstraint("accepted_quantity > 0 AND accepted_quantity < 1000000000000",
                           name=op.f("ck_shipment_return_intake_line_return_intake_line_positive_quantity")),
        schema="wms",
    )
    op.create_index(
        "ix_return_intake_line_intake_id",
        "shipment_return_intake_line",
        ["intake_id", "id"],
        schema="wms",
    )
    op.execute("""
        CREATE FUNCTION wms.guard_shipment_return_intake_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Physical return intake records are immutable';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_intake_mutation
        BEFORE UPDATE OR DELETE OR TRUNCATE ON wms.shipment_return_intake
        FOR EACH STATEMENT
        EXECUTE FUNCTION wms.guard_shipment_return_intake_mutation()
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_intake_line_mutation
        BEFORE UPDATE OR DELETE OR TRUNCATE ON wms.shipment_return_intake_line
        FOR EACH STATEMENT
        EXECUTE FUNCTION wms.guard_shipment_return_intake_mutation()
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("LOCK TABLE wms.shipment_return_intake, wms.shipment_return_intake_line IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM wms.shipment_return_intake)
               OR EXISTS (SELECT 1 FROM wms.shipment_return_intake_line) THEN
                RAISE EXCEPTION 'Physical return intake custody records must be preserved before downgrade';
            END IF;
        END;
        $$
    """)
    op.drop_table("shipment_return_intake_line", schema="wms")
    op.drop_table("shipment_return_intake", schema="wms")
    op.execute("DROP FUNCTION wms.guard_shipment_return_intake_mutation()")
