"""Post verified BYN client returns from immutable WMS QC evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0234"
down_revision = "0233"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "shipment_return_accounting_receipt",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("organization_id", sa.Integer,
                  sa.ForeignKey("accounting.organization.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("shipment_receipt_id", sa.Integer,
                  sa.ForeignKey("accounting.shipment_accounting_receipt.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("intake_id", sa.Integer,
                  sa.ForeignKey("wms.shipment_return_intake.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("quality_decision_id", sa.Integer,
                  sa.ForeignKey("wms.shipment_return_quality_decision.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("baseline_record_id", sa.Integer,
                  sa.ForeignKey("accounting.shipment_return_reconciliation.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_key", sa.String(36), nullable=False),
        sa.Column("intake_request_key", sa.String(36), nullable=False),
        sa.Column("source", sa.String(160), nullable=False),
        sa.Column("act_digest", sa.String(64), nullable=False),
        sa.Column("intake_digest", sa.String(64), nullable=False),
        sa.Column("quality_digest", sa.String(64), nullable=False),
        sa.Column("baseline_record_digest", sa.String(64), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("basis_digest", sa.String(64), nullable=False),
        sa.Column("document_date", sa.Date, nullable=False),
        sa.Column("operation_date", sa.Date, nullable=False),
        sa.Column("posting_date", sa.Date, nullable=False),
        sa.Column("policy_id", sa.Integer,
                  sa.ForeignKey("accounting.policy.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("anchor_entry_id", sa.Integer,
                  sa.ForeignKey("accounting.entry.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("snapshot", sa.JSON, nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("organization_id", "request_key", name="uq_return_accounting_request"),
        sa.UniqueConstraint("organization_id", "source", name="uq_return_accounting_source"),
        sa.UniqueConstraint("quality_decision_id", name="uq_return_accounting_quality"),
        sa.UniqueConstraint("anchor_entry_id", name="uq_return_accounting_anchor"),
        sa.CheckConstraint(
            "organization_id > 0 AND shipment_receipt_id > 0 AND intake_id > 0 "
            "AND quality_decision_id > 0 AND baseline_record_id > 0 AND anchor_entry_id > 0",
            name=op.f("ck_shipment_return_accounting_receipt_return_accounting_positive_anchors"),
        ),
        sa.CheckConstraint(
            "length(act_digest) = 64 AND length(intake_digest) = 64 "
            "AND length(quality_digest) = 64 AND length(baseline_record_digest) = 64 "
            "AND length(request_digest) = 64 "
            "AND length(basis_digest) = 64 AND length(digest) = 64",
            name=op.f("ck_shipment_return_accounting_receipt_return_accounting_digest_lengths"),
        ),
        schema="accounting",
    )
    op.create_index(
        "ix_return_accounting_source_id",
        "shipment_return_accounting_receipt",
        ["organization_id", "source_key", "id"],
        schema="accounting",
    )
    op.create_table(
        "shipment_return_accounting_line",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("receipt_id", sa.Integer,
                  sa.ForeignKey("accounting.shipment_return_accounting_receipt.id", ondelete="RESTRICT"),
                  nullable=False),
        sa.Column("quality_line_id", sa.Integer,
                  sa.ForeignKey("wms.shipment_return_quality_decision_line.id", ondelete="RESTRICT"),
                  nullable=False),
        sa.Column("intake_line_id", sa.Integer,
                  sa.ForeignKey("wms.shipment_return_intake_line.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("accounting_entry_id", sa.Integer,
                  sa.ForeignKey("accounting.entry.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("accounting_line_id", sa.Integer,
                  sa.ForeignKey("accounting.line.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("line_no", sa.Integer, nullable=False),
        sa.Column("line_source", sa.String(200), nullable=False),
        sa.Column("original_lot", sa.String(200), nullable=False),
        sa.Column("receipt_line_id", sa.Integer,
                  sa.ForeignKey("wms.receipt_line.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_movement_id", sa.Integer,
                  sa.ForeignKey("wms.stock_movement.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("warehouse_id", sa.Integer,
                  sa.ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("warehouse", sa.String(128), nullable=False),
        sa.Column("sku_code", sa.String(64), nullable=False),
        sa.Column("unit", sa.String(16), nullable=False),
        sa.Column("quantity", sa.Numeric(14, 2), nullable=False),
        sa.Column("internal_lot_id", sa.String(64), nullable=False),
        sa.Column("original_cogs_byn", sa.Numeric(20, 2), nullable=False),
        sa.Column("late_cogs_byn", sa.Numeric(20, 2), nullable=False),
        sa.Column("restored_cost_byn", sa.Numeric(20, 2), nullable=False),
        sa.UniqueConstraint("receipt_id", "quality_line_id", name="uq_return_accounting_line_quality"),
        sa.UniqueConstraint("quality_line_id", name="uq_return_accounting_line_source"),
        sa.UniqueConstraint("accounting_line_id", name="uq_return_accounting_line_ledger"),
        sa.UniqueConstraint("receipt_id", "internal_lot_id", name="uq_return_accounting_internal_lot"),
        sa.CheckConstraint(
            "quantity > 0 AND quantity < 1000000000000 AND restored_cost_byn > 0 "
            "AND original_cogs_byn >= 0 AND late_cogs_byn >= 0 "
            "AND restored_cost_byn = original_cogs_byn + late_cogs_byn",
            name=op.f("ck_shipment_return_accounting_line_return_accounting_line_positive_basis"),
        ),
        sa.CheckConstraint(
            "internal_lot_id = 'return:' || CAST(quality_line_id AS TEXT)",
            name=op.f("ck_shipment_return_accounting_line_return_accounting_internal_lot"),
        ),
        schema="accounting",
    )
    op.create_index(
        "ix_return_accounting_line_receipt",
        "shipment_return_accounting_line",
        ["receipt_id", "id"],
        schema="accounting",
    )
    op.create_index(
        "ix_return_accounting_line_warehouse_sku",
        "shipment_return_accounting_line",
        ["warehouse_id", "sku_code", "id"],
        schema="accounting",
    )
    op.execute("""
        CREATE FUNCTION accounting.guard_shipment_return_accounting_header()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE source_row RECORD;
                intake_row RECORD;
                quality_row RECORD;
                control_row RECORD;
                baseline_row RECORD;
        BEGIN
            SELECT id, organization_id, source, act_digest, anchor_entry_id
              INTO source_row
              FROM accounting.shipment_accounting_receipt
             WHERE id = NEW.shipment_receipt_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Original shipment accounting receipt is missing';
            END IF;
            SELECT id, organization_id, source_key, request_key, act_id, act_digest,
                   record_digest, warehouse_id, warehouse, accepted_on, baseline_record_id,
                   baseline_record_digest
              INTO intake_row
              FROM wms.shipment_return_intake
             WHERE id = NEW.intake_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Physical return intake is missing';
            END IF;
            SELECT id, organization_id, source_key, intake_request_key, intake_id,
                   intake_digest, decision_digest, warehouse_id, warehouse, status, decided_at
              INTO quality_row
              FROM wms.shipment_return_quality_decision
             WHERE id = NEW.quality_decision_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Final return quality decision is missing';
            END IF;
            IF source_row.organization_id IS DISTINCT FROM NEW.organization_id
               OR source_row.source IS DISTINCT FROM 'wms:physical-shipment:' || NEW.organization_id::text || ':' || NEW.source_key
               OR source_row.act_digest IS DISTINCT FROM NEW.act_digest
               OR intake_row.organization_id IS DISTINCT FROM NEW.organization_id
               OR intake_row.source_key IS DISTINCT FROM NEW.source_key
               OR intake_row.request_key IS DISTINCT FROM NEW.intake_request_key
               OR intake_row.act_digest IS DISTINCT FROM NEW.act_digest
               OR intake_row.record_digest IS DISTINCT FROM NEW.intake_digest
               OR intake_row.baseline_record_id IS DISTINCT FROM NEW.baseline_record_id
               OR intake_row.baseline_record_digest IS DISTINCT FROM NEW.baseline_record_digest
               OR quality_row.organization_id IS DISTINCT FROM NEW.organization_id
               OR quality_row.source_key IS DISTINCT FROM NEW.source_key
               OR quality_row.intake_request_key IS DISTINCT FROM NEW.intake_request_key
               OR quality_row.intake_id IS DISTINCT FROM NEW.intake_id
               OR quality_row.intake_digest IS DISTINCT FROM NEW.intake_digest
               OR quality_row.decision_digest IS DISTINCT FROM NEW.quality_digest
               OR quality_row.status IS DISTINCT FROM 'final'
               OR NEW.operation_date IS DISTINCT FROM intake_row.accepted_on
               OR NEW.document_date IS DISTINCT FROM intake_row.accepted_on
               OR NEW.posting_date < intake_row.accepted_on
               OR NEW.posting_date IS DISTINCT FROM (CURRENT_TIMESTAMP AT TIME ZONE 'Europe/Minsk')::date
               OR (quality_row.decided_at AT TIME ZONE 'Europe/Minsk')::date > NEW.posting_date
               OR quality_row.warehouse_id IS DISTINCT FROM intake_row.warehouse_id
               OR quality_row.warehouse IS DISTINCT FROM intake_row.warehouse THEN
                RAISE EXCEPTION 'Return accounting header is not bound to exact posted act, intake and QC';
            END IF;
            SELECT id, record_digest, snapshot
              INTO baseline_row
              FROM accounting.shipment_return_reconciliation
             WHERE id = intake_row.baseline_record_id
             FOR SHARE;
            IF NOT FOUND OR baseline_row.record_digest IS DISTINCT FROM intake_row.baseline_record_digest
               OR jsonb_typeof(baseline_row.snapshot::jsonb->'coverage') IS DISTINCT FROM 'array'
               OR jsonb_array_length(baseline_row.snapshot::jsonb->'coverage') = 0
               OR EXISTS (
                   SELECT 1 FROM jsonb_array_elements(baseline_row.snapshot::jsonb->'coverage') c
                    WHERE (c->>'confirmed_return_quantity')::numeric <> 0
               ) THEN
                RAISE EXCEPTION 'Return accounting requires exact zero legacy return coverage';
            END IF;
            IF NEW.source IS DISTINCT FROM 'accounting:shipment-return:' || NEW.organization_id::text || ':'
                || NEW.source_key || ':' || NEW.quality_decision_id::text THEN
                RAISE EXCEPTION 'Customer return source identity is not canonical';
            END IF;
            SELECT organization_id, source, version, month, entry_id
              INTO control_row
              FROM accounting.source_control
             WHERE organization_id = NEW.organization_id AND source = NEW.source
             FOR SHARE;
            IF NOT FOUND OR control_row.version IS DISTINCT FROM 1
               OR control_row.month IS DISTINCT FROM to_char(NEW.posting_date, 'YYYY-MM')
               OR control_row.entry_id IS DISTINCT FROM NEW.anchor_entry_id THEN
                RAISE EXCEPTION 'Return accounting SourceControl is missing or points to another entry';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION accounting.guard_shipment_return_accounting_line()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE header_row RECORD;
                quality_line RECORD;
                ledger_line RECORD;
        BEGIN
            SELECT r.organization_id, r.source, r.quality_decision_id, r.intake_id
              INTO header_row
              FROM accounting.shipment_return_accounting_receipt r
             WHERE r.id = NEW.receipt_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Return accounting receipt is missing';
            END IF;
            SELECT q.id, q.decision_id, q.intake_id, q.intake_line_id, q.line_source, q.lot,
                   q.receipt_line_id, q.source_movement_id, q.warehouse_id, q.warehouse, q.sku_code,
                   q.unit, q.expected_quantity, q.ready_for_available_stock_quantity,
                   q.rework_quantity, q.return_to_supplier_quantity, q.writeoff_quantity
              INTO quality_line
              FROM wms.shipment_return_quality_decision_line q
             WHERE q.id = NEW.quality_line_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Return accounting line has no exact final QC origin';
            END IF;
            SELECT l.entry_id, l.side, l.category, l.cash, l.amount, l.quantity, l.dimensions,
                   e.organization_id, e.source, e.operation
              INTO ledger_line
              FROM accounting.line l
              JOIN accounting.entry e ON e.id = l.entry_id
             WHERE l.id = NEW.accounting_line_id
             FOR SHARE OF l, e;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Return accounting inventory line is missing';
            END IF;
            IF quality_line.decision_id IS DISTINCT FROM header_row.quality_decision_id
               OR quality_line.intake_id IS DISTINCT FROM header_row.intake_id
               OR quality_line.intake_line_id IS DISTINCT FROM NEW.intake_line_id
               OR quality_line.line_source IS DISTINCT FROM NEW.line_source
               OR quality_line.lot IS DISTINCT FROM NEW.original_lot
               OR quality_line.receipt_line_id IS DISTINCT FROM NEW.receipt_line_id
               OR quality_line.source_movement_id IS DISTINCT FROM NEW.source_movement_id
               OR quality_line.warehouse_id IS DISTINCT FROM NEW.warehouse_id
               OR quality_line.warehouse IS DISTINCT FROM NEW.warehouse
               OR quality_line.sku_code IS DISTINCT FROM NEW.sku_code
               OR quality_line.unit IS DISTINCT FROM NEW.unit
               OR quality_line.expected_quantity IS DISTINCT FROM NEW.quantity
               OR quality_line.ready_for_available_stock_quantity IS DISTINCT FROM NEW.quantity
               OR quality_line.rework_quantity <> 0 OR quality_line.return_to_supplier_quantity <> 0
               OR quality_line.writeoff_quantity <> 0 THEN
                RAISE EXCEPTION 'Return accounting line is not the complete ready quantity of its QC origin';
            END IF;
            IF ledger_line.organization_id IS DISTINCT FROM header_row.organization_id
               OR ledger_line.entry_id IS DISTINCT FROM NEW.accounting_entry_id
               OR ledger_line.operation IS DISTINCT FROM 'customer_return'
               OR (ledger_line.source IS DISTINCT FROM header_row.source
                   AND ledger_line.source NOT LIKE header_row.source || ':part:%')
               OR ledger_line.side IS DISTINCT FROM 'debit'
               OR ledger_line.category IS DISTINCT FROM 'asset'
               OR ledger_line.cash IS DISTINCT FROM FALSE
               OR ledger_line.quantity IS DISTINCT FROM NEW.quantity
               OR ledger_line.amount IS DISTINCT FROM NEW.restored_cost_byn
               OR ledger_line.dimensions->>'return_quality_line_id' IS DISTINCT FROM NEW.quality_line_id::text
               OR ledger_line.dimensions->>'lot' IS DISTINCT FROM NEW.internal_lot_id
               OR ledger_line.dimensions->>'warehouse' IS DISTINCT FROM NEW.warehouse
               OR ledger_line.dimensions->>'sku' IS DISTINCT FROM NEW.sku_code
               OR ledger_line.dimensions->>'original_lot' IS DISTINCT FROM NEW.original_lot
               OR NEW.internal_lot_id IS DISTINCT FROM 'return:' || CAST(NEW.quality_line_id AS TEXT) THEN
                RAISE EXCEPTION 'Return accounting locator does not match its exact asset journal line';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION accounting.assert_shipment_return_accounting_complete()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE expected_count integer;
                actual_count integer;
        BEGIN
            SELECT count(*) INTO expected_count
              FROM wms.shipment_return_quality_decision_line
             WHERE decision_id = NEW.quality_decision_id;
            SELECT count(*) INTO actual_count
              FROM accounting.shipment_return_accounting_line
             WHERE receipt_id = NEW.id;
            IF expected_count = 0 OR actual_count <> expected_count THEN
                RAISE EXCEPTION 'Accounting return receipt must expose every exact QC line once';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION accounting.guard_shipment_return_accounting_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Return accounting receipts are immutable';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_accounting_header
        BEFORE INSERT ON accounting.shipment_return_accounting_receipt
        FOR EACH ROW EXECUTE FUNCTION accounting.guard_shipment_return_accounting_header()
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_accounting_line
        BEFORE INSERT ON accounting.shipment_return_accounting_line
        FOR EACH ROW EXECUTE FUNCTION accounting.guard_shipment_return_accounting_line()
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER assert_shipment_return_accounting_complete
        AFTER INSERT ON accounting.shipment_return_accounting_receipt
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION accounting.assert_shipment_return_accounting_complete()
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_accounting_receipt_mutation
        BEFORE UPDATE OR DELETE OR TRUNCATE ON accounting.shipment_return_accounting_receipt
        FOR EACH STATEMENT EXECUTE FUNCTION accounting.guard_shipment_return_accounting_mutation()
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_accounting_line_mutation
        BEFORE UPDATE OR DELETE OR TRUNCATE ON accounting.shipment_return_accounting_line
        FOR EACH STATEMENT EXECUTE FUNCTION accounting.guard_shipment_return_accounting_mutation()
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("LOCK TABLE accounting.shipment_return_accounting_receipt, "
               "accounting.shipment_return_accounting_line, accounting.source_control, "
               "accounting.entry IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_receipt)
               OR EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_line)
               OR EXISTS (SELECT 1 FROM accounting.source_control
                          WHERE source LIKE 'accounting:shipment-return:%')
               OR EXISTS (SELECT 1 FROM accounting.entry
                          WHERE source LIKE 'accounting:shipment-return:%') THEN
                RAISE EXCEPTION 'Posted customer returns must be preserved before downgrade';
            END IF;
        END;
        $$
    """)
    op.execute("DROP TRIGGER guard_shipment_return_accounting_line_mutation "
               "ON accounting.shipment_return_accounting_line")
    op.execute("DROP TRIGGER guard_shipment_return_accounting_receipt_mutation "
               "ON accounting.shipment_return_accounting_receipt")
    op.execute("DROP TRIGGER guard_shipment_return_accounting_line "
               "ON accounting.shipment_return_accounting_line")
    op.execute("DROP TRIGGER guard_shipment_return_accounting_header "
               "ON accounting.shipment_return_accounting_receipt")
    op.execute("DROP TRIGGER assert_shipment_return_accounting_complete "
               "ON accounting.shipment_return_accounting_receipt")
    op.drop_table("shipment_return_accounting_line", schema="accounting")
    op.drop_table("shipment_return_accounting_receipt", schema="accounting")
    op.execute("DROP FUNCTION accounting.guard_shipment_return_accounting_mutation()")
    op.execute("DROP FUNCTION accounting.assert_shipment_return_accounting_complete()")
    op.execute("DROP FUNCTION accounting.guard_shipment_return_accounting_line()")
    op.execute("DROP FUNCTION accounting.guard_shipment_return_accounting_header()")
