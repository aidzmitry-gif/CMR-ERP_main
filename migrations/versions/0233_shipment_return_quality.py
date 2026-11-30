"""Add immutable WMS quality disposition evidence for client returns."""

import sqlalchemy as sa
from alembic import op

revision = "0233"
down_revision = "0232"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return

    # A composite source FK proves that each quality row points to a physical
    # intake line belonging to the exact intake named by the decision header.
    op.create_index(
        "uq_return_intake_line_intake_id_id",
        "shipment_return_intake_line",
        ["intake_id", "id"],
        unique=True,
        schema="wms",
    )
    op.create_table(
        "shipment_return_quality_decision",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("organization_id", sa.Integer,
                  sa.ForeignKey("accounting.organization.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("intake_id", sa.Integer,
                  sa.ForeignKey("wms.shipment_return_intake.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_key", sa.String(36), nullable=False),
        sa.Column("intake_request_key", sa.String(36), nullable=False),
        sa.Column("warehouse_id", sa.Integer,
                  sa.ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("warehouse", sa.String(128), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("intake_digest", sa.String(64), nullable=False),
        sa.Column("expected_state", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), server_default="final", nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("decision_reason", sa.String(1000), nullable=False),
        sa.Column("evidence_refs", sa.JSON, nullable=False),
        sa.Column("snapshot", sa.JSON, nullable=False),
        sa.Column("decision_digest", sa.String(64), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("organization_id", "request_key", name="uq_return_quality_org_request"),
        sa.UniqueConstraint("intake_id", name="uq_return_quality_intake"),
        sa.CheckConstraint("organization_id > 0 AND intake_id > 0 AND warehouse_id > 0",
                           name=op.f("ck_shipment_return_quality_decision_return_quality_positive_anchors")),
        sa.CheckConstraint("expected_state = 'pending' AND status = 'final'",
                           name=op.f("ck_shipment_return_quality_decision_return_quality_final_state")),
        sa.CheckConstraint("length(intake_digest) = 64 AND length(request_digest) = 64 "
                           "AND length(decision_digest) = 64",
                           name=op.f("ck_shipment_return_quality_decision_return_quality_digest_lengths")),
        schema="wms",
    )
    op.create_index(
        "ix_return_quality_org_intake",
        "shipment_return_quality_decision",
        ["organization_id", "intake_id"],
        schema="wms",
    )
    op.create_table(
        "shipment_return_quality_decision_line",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("decision_id", sa.Integer,
                  sa.ForeignKey("wms.shipment_return_quality_decision.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("intake_id", sa.Integer,
                  sa.ForeignKey("wms.shipment_return_intake.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("intake_line_id", sa.Integer, nullable=False),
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
        sa.Column("unit", sa.String(16), nullable=False),
        sa.Column("expected_quantity", sa.Numeric(14, 2), nullable=False),
        sa.Column("ready_for_available_stock_quantity", sa.Numeric(14, 2), nullable=False),
        sa.Column("rework_quantity", sa.Numeric(14, 2), nullable=False),
        sa.Column("return_to_supplier_quantity", sa.Numeric(14, 2), nullable=False),
        sa.Column("writeoff_quantity", sa.Numeric(14, 2), nullable=False),
        sa.UniqueConstraint("decision_id", "intake_line_id", name="uq_return_quality_decision_line"),
        sa.ForeignKeyConstraint(
            ["intake_id", "intake_line_id"],
            ["wms.shipment_return_intake_line.intake_id", "wms.shipment_return_intake_line.id"],
            name="fk_return_quality_exact_intake_line",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "expected_quantity > 0 AND expected_quantity < 1000000000000 "
            "AND ready_for_available_stock_quantity >= 0 "
            "AND rework_quantity >= 0 AND return_to_supplier_quantity >= 0 "
            "AND writeoff_quantity >= 0 "
            "AND ready_for_available_stock_quantity + rework_quantity "
            "+ return_to_supplier_quantity + writeoff_quantity = expected_quantity",
            name=op.f("ck_shipment_return_quality_decision_line_return_quality_line_complete_split"),
        ),
        schema="wms",
    )
    op.create_index(
        "ix_return_quality_decision_line_header",
        "shipment_return_quality_decision_line",
        ["decision_id", "id"],
        schema="wms",
    )
    op.create_index(
        "ix_return_quality_decision_line_intake",
        "shipment_return_quality_decision_line",
        ["intake_id", "intake_line_id"],
        schema="wms",
    )
    op.execute("""
        CREATE FUNCTION wms.guard_shipment_return_quality_header_insert()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE source_row RECORD;
        BEGIN
            SELECT organization_id, source_key, request_key, warehouse_id, warehouse, record_digest, status
              INTO source_row
              FROM wms.shipment_return_intake
             WHERE id = NEW.intake_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Return quality decision intake does not exist';
            END IF;
            IF source_row.organization_id IS DISTINCT FROM NEW.organization_id
               OR source_row.source_key IS DISTINCT FROM NEW.source_key
               OR source_row.request_key IS DISTINCT FROM NEW.intake_request_key
               OR source_row.warehouse_id IS DISTINCT FROM NEW.warehouse_id
               OR source_row.warehouse IS DISTINCT FROM NEW.warehouse
               OR source_row.record_digest IS DISTINCT FROM NEW.intake_digest
               OR source_row.status IS DISTINCT FROM 'pending_control' THEN
                RAISE EXCEPTION 'Return quality decision does not match a pending exact intake';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION wms.guard_shipment_return_quality_line_insert()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE source_line RECORD;
                decision RECORD;
                source_unit text;
                source_unit_count integer;
        BEGIN
            SELECT accepted_quantity, line_source, lot, receipt_line_id, source_movement_id,
                   warehouse_id, warehouse, sku_code
              INTO source_line
              FROM wms.shipment_return_intake_line
             WHERE intake_id = NEW.intake_id AND id = NEW.intake_line_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Return quality line has no exact physical intake origin';
            END IF;
            SELECT intake_id, warehouse_id, warehouse
              INTO decision
              FROM wms.shipment_return_quality_decision
             WHERE id = NEW.decision_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Return quality header does not exist';
            END IF;
            IF decision.intake_id IS DISTINCT FROM NEW.intake_id
               OR source_line.accepted_quantity IS DISTINCT FROM NEW.expected_quantity
               OR source_line.line_source IS DISTINCT FROM NEW.line_source
               OR source_line.lot IS DISTINCT FROM NEW.lot
               OR source_line.receipt_line_id IS DISTINCT FROM NEW.receipt_line_id
               OR source_line.source_movement_id IS DISTINCT FROM NEW.source_movement_id
               OR source_line.warehouse_id IS DISTINCT FROM NEW.warehouse_id
               OR source_line.warehouse IS DISTINCT FROM NEW.warehouse
               OR source_line.sku_code IS DISTINCT FROM NEW.sku_code
               OR decision.warehouse_id IS DISTINCT FROM NEW.warehouse_id
               OR decision.warehouse IS DISTINCT FROM NEW.warehouse THEN
                RAISE EXCEPTION 'Return quality line differs from its immutable intake origin';
            END IF;
            SELECT count(*), min(lower(rtrim(btrim(invoice_line.item->>'unit'), '.')))
              INTO source_unit_count, source_unit
              FROM wms.shipment_return_intake intake
              JOIN wms.physical_shipment_act act
                ON act.id = intake.act_id AND act.organization_id = intake.organization_id
               AND act.digest = intake.act_digest
              JOIN wms.physical_shipment_line physical_line
                ON physical_line.act_id = act.id AND physical_line.source = NEW.line_source
              JOIN sales.deal_document document
                ON document.id = act.document_id AND document.version = act.document_version
               AND document.content_sha256 = act.content_sha256
              CROSS JOIN LATERAL jsonb_array_elements(
                  CASE WHEN jsonb_typeof(document.snapshot_json::jsonb->'lines') = 'array'
                       THEN document.snapshot_json::jsonb->'lines' ELSE '[]'::jsonb END
              ) AS invoice_line(item)
             WHERE intake.id = NEW.intake_id
               AND physical_line.line_no::text = invoice_line.item->>'line_no'
               AND physical_line.sku_code = invoice_line.item->>'sku_code';
            IF source_unit_count <> 1 OR source_unit IS NULL OR source_unit IS DISTINCT FROM NEW.unit THEN
                RAISE EXCEPTION 'Quality unit does not match the frozen source invoice line';
            END IF;
            IF source_unit IN ('шт', 'штука')
               AND (NEW.ready_for_available_stock_quantity <> trunc(NEW.ready_for_available_stock_quantity)
                 OR NEW.rework_quantity <> trunc(NEW.rework_quantity)
                 OR NEW.return_to_supplier_quantity <> trunc(NEW.return_to_supplier_quantity)
                 OR NEW.writeoff_quantity <> trunc(NEW.writeoff_quantity)) THEN
                RAISE EXCEPTION 'Piece-quality outcomes must be whole quantities';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION wms.assert_shipment_return_quality_complete()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE expected_count integer;
                covered_count integer;
        BEGIN
            SELECT count(*) INTO expected_count
              FROM wms.shipment_return_intake_line
             WHERE intake_id = NEW.intake_id;
            SELECT count(*) INTO covered_count
              FROM wms.shipment_return_quality_decision_line
             WHERE decision_id = NEW.id;
            IF expected_count = 0 OR covered_count <> expected_count THEN
                RAISE EXCEPTION 'Quality decision must cover every physical intake line exactly once';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION wms.guard_shipment_return_quality_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Return quality decisions are immutable';
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION wms.guard_return_intake_line_insert_after_quality()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE parent_id integer;
        BEGIN
            -- Match the quality writer's intake-header lock to serialize a late
            -- origin append against final coverage validation.
            SELECT id INTO parent_id
              FROM wms.shipment_return_intake
             WHERE id = NEW.intake_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Physical return intake header does not exist';
            END IF;
            IF EXISTS (
                SELECT 1 FROM wms.shipment_return_quality_decision
                 WHERE intake_id = NEW.intake_id
            ) THEN
                RAISE EXCEPTION 'Cannot append a physical intake line after final quality decision';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_quality_header_insert
        BEFORE INSERT ON wms.shipment_return_quality_decision
        FOR EACH ROW EXECUTE FUNCTION wms.guard_shipment_return_quality_header_insert()
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_quality_line_insert
        BEFORE INSERT ON wms.shipment_return_quality_decision_line
        FOR EACH ROW EXECUTE FUNCTION wms.guard_shipment_return_quality_line_insert()
    """)
    op.execute("""
        CREATE TRIGGER guard_return_intake_line_insert_after_quality
        BEFORE INSERT ON wms.shipment_return_intake_line
        FOR EACH ROW EXECUTE FUNCTION wms.guard_return_intake_line_insert_after_quality()
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER assert_shipment_return_quality_complete
        AFTER INSERT ON wms.shipment_return_quality_decision
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION wms.assert_shipment_return_quality_complete()
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_quality_mutation
        BEFORE UPDATE OR DELETE OR TRUNCATE ON wms.shipment_return_quality_decision
        FOR EACH STATEMENT EXECUTE FUNCTION wms.guard_shipment_return_quality_mutation()
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_quality_line_mutation
        BEFORE UPDATE OR DELETE OR TRUNCATE ON wms.shipment_return_quality_decision_line
        FOR EACH STATEMENT EXECUTE FUNCTION wms.guard_shipment_return_quality_mutation()
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("LOCK TABLE wms.shipment_return_intake, wms.shipment_return_intake_line, "
               "wms.shipment_return_quality_decision, "
               "wms.shipment_return_quality_decision_line IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM wms.shipment_return_quality_decision)
               OR EXISTS (SELECT 1 FROM wms.shipment_return_quality_decision_line) THEN
                RAISE EXCEPTION 'Return quality decisions must be preserved before downgrade';
            END IF;
        END;
        $$
    """)
    op.drop_table("shipment_return_quality_decision_line", schema="wms")
    op.drop_table("shipment_return_quality_decision", schema="wms")
    op.execute("DROP TRIGGER guard_return_intake_line_insert_after_quality ON wms.shipment_return_intake_line")
    op.execute("DROP FUNCTION wms.guard_return_intake_line_insert_after_quality()")
    op.execute("DROP FUNCTION wms.guard_shipment_return_quality_mutation()")
    op.execute("DROP FUNCTION wms.assert_shipment_return_quality_complete()")
    op.execute("DROP FUNCTION wms.guard_shipment_return_quality_line_insert()")
    op.execute("DROP FUNCTION wms.guard_shipment_return_quality_header_insert()")
    op.drop_index("uq_return_intake_line_intake_id_id", table_name="shipment_return_intake_line", schema="wms")
