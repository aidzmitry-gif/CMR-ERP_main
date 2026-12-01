"""Admit only 0234-accounted, intact QC customer returns as WMS stock origins."""

import sqlalchemy as sa
from alembic import op

revision = "0235"
down_revision = "0234"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return

    op.create_table(
        "shipment_return_stock_admission",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("organization_id", sa.Integer,
                  sa.ForeignKey("accounting.organization.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_key", sa.String(36), nullable=False),
        sa.Column("intake_id", sa.Integer,
                  sa.ForeignKey("wms.shipment_return_intake.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("intake_request_key", sa.String(36), nullable=False),
        sa.Column("quality_decision_id", sa.Integer,
                  sa.ForeignKey("wms.shipment_return_quality_decision.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("accounting_receipt_id", sa.Integer,
                  sa.ForeignKey("accounting.shipment_return_accounting_receipt.id", ondelete="RESTRICT"),
                  nullable=False),
        sa.Column("receipt_id", sa.Integer,
                  sa.ForeignKey("wms.receipt.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("warehouse_id", sa.Integer,
                  sa.ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("warehouse", sa.String(128), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("expected_state", sa.String(24), nullable=False),
        sa.Column("status", sa.String(16), server_default="admitted", nullable=False),
        sa.Column("quality_digest", sa.String(64), nullable=False),
        sa.Column("accounting_digest", sa.String(64), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("record_digest", sa.String(64), nullable=False),
        sa.Column("admitted_on", sa.Date, nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("snapshot", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("organization_id", "request_key", name="uq_return_stock_admission_org_request"),
        sa.UniqueConstraint("quality_decision_id", name="uq_return_stock_admission_quality"),
        sa.UniqueConstraint("receipt_id", name="uq_return_stock_admission_receipt"),
        sa.UniqueConstraint("id", "organization_id", name="uq_return_stock_admission_id_org"),
        sa.CheckConstraint(
            "organization_id > 0 AND quality_decision_id > 0 AND accounting_receipt_id > 0 "
            "AND receipt_id > 0 AND warehouse_id > 0",
            name=op.f("ck_shipment_return_stock_admission_return_stock_admission_anchors"),
        ),
        sa.CheckConstraint("status = 'admitted' AND expected_state = 'quality_final'",
                           name=op.f("ck_shipment_return_stock_admission_return_stock_admission_state")),
        sa.CheckConstraint("length(quality_digest) = 64 AND length(accounting_digest) = 64 "
                           "AND length(request_digest) = 64 AND length(record_digest) = 64",
                           name=op.f("ck_shipment_return_stock_admission_return_stock_admission_digests")),
        schema="wms",
    )
    op.create_index("ix_return_stock_admission_org_intake", "shipment_return_stock_admission",
                    ["organization_id", "intake_id"], schema="wms")
    op.create_table(
        "shipment_return_stock_admission_line",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("admission_id", sa.Integer, nullable=False),
        sa.Column("organization_id", sa.Integer, nullable=False),
        sa.Column("quality_line_id", sa.Integer,
                  sa.ForeignKey("wms.shipment_return_quality_decision_line.id", ondelete="RESTRICT"),
                  nullable=False),
        sa.Column("accounting_line_id", sa.Integer,
                  sa.ForeignKey("accounting.line.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("receipt_line_id", sa.Integer,
                  sa.ForeignKey("wms.receipt_line.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_movement_id", sa.Integer,
                  sa.ForeignKey("wms.stock_movement.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("warehouse_id", sa.Integer,
                  sa.ForeignKey("wms.warehouse_directory.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("warehouse", sa.String(128), nullable=False),
        sa.Column("sku_code", sa.String(64), nullable=False),
        sa.Column("unit", sa.String(16), nullable=False),
        sa.Column("internal_lot_id", sa.String(64), nullable=False),
        sa.Column("quantity", sa.Numeric(14, 2), nullable=False),
        sa.ForeignKeyConstraint(
            ["admission_id", "organization_id"],
            ["wms.shipment_return_stock_admission.id", "wms.shipment_return_stock_admission.organization_id"],
            name="fk_return_stock_admission_line_org", ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("quality_line_id", name="uq_return_stock_admission_line_quality"),
        sa.UniqueConstraint("accounting_line_id", name="uq_return_stock_admission_line_accounting"),
        sa.UniqueConstraint("receipt_line_id", name="uq_return_stock_admission_line_receipt"),
        sa.UniqueConstraint("source_movement_id", name="uq_return_stock_admission_line_movement"),
        sa.CheckConstraint("organization_id > 0 AND quality_line_id > 0 AND accounting_line_id > 0 "
                           "AND receipt_line_id > 0 AND source_movement_id > 0 AND warehouse_id > 0",
                           name=op.f("ck_shipment_return_stock_admission_line_return_stock_admission_line_anchors")),
        sa.CheckConstraint("quantity > 0 AND quantity < 1000000000000",
                           name=op.f("ck_shipment_return_stock_admission_line_return_stock_admission_line_quantity")),
        schema="wms",
    )
    op.create_index("ix_return_stock_admission_line_header", "shipment_return_stock_admission_line",
                    ["admission_id", "id"], schema="wms")

    # Keep 0208 as the historical installation source. This versioned replacement
    # widens the accepted source only when the exact 0234/0233 chain proves it.
    op.execute("""
        CREATE OR REPLACE FUNCTION wms.native_origin_guard_receipt() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE strict_old boolean; strict_new boolean;
        BEGIN
          IF TG_OP='INSERT' THEN PERFORM wms.native_origin_lock_names(NULL,NEW.warehouse);
          ELSIF TG_OP='DELETE' THEN PERFORM wms.native_origin_lock_names(OLD.warehouse,NULL);
          ELSE PERFORM wms.native_origin_lock_names(OLD.warehouse,NEW.warehouse); END IF;
          IF TG_OP<>'INSERT' THEN
            SELECT EXISTS(SELECT 1 FROM wms.warehouse_directory d WHERE d.origin_tracking_required
              AND d.name=OLD.warehouse AND (OLD.organization_id IS NULL OR d.organization_id=OLD.organization_id)) INTO strict_old;
          END IF;
          IF TG_OP='DELETE' THEN
            PERFORM wms.native_origin_require(NOT strict_old AND OLD.source<>'customer_return',
              'Strict origin receipt history is immutable'); RETURN OLD;
          END IF;
          SELECT EXISTS(SELECT 1 FROM wms.warehouse_directory d WHERE d.origin_tracking_required
            AND d.name=NEW.warehouse AND (NEW.organization_id IS NULL OR d.organization_id=NEW.organization_id)) INTO strict_new;
          IF NEW.source='customer_return' THEN
            PERFORM wms.native_origin_require(strict_new AND NEW.organization_id>0
              AND NEW.status='accepted'
              AND NEW.entity_ref ~ '^customer-return-admission:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',
              'Customer return receipts require one verified stock admission command');
          ELSIF strict_new THEN
            PERFORM wms.native_origin_require(NEW.organization_id>0 AND NEW.source='procurement',
              'Strict origin receipts require an owned procurement basis');
          END IF;
          IF TG_OP='UPDATE' AND OLD.source='customer_return' THEN
            PERFORM wms.native_origin_require(false,'Customer return receipt identity is immutable');
          END IF;
          IF TG_OP='UPDATE' AND (strict_old OR strict_new) THEN
            PERFORM wms.native_origin_require(ROW(NEW.id,NEW.organization_id,NEW.warehouse,NEW.source)
              IS NOT DISTINCT FROM ROW(OLD.id,OLD.organization_id,OLD.warehouse,OLD.source),
              'Strict origin receipt scope is immutable');
          END IF;
          RETURN NEW;
        END $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION wms.native_origin_validate_receipt_movement(p_id integer) RETURNS void
        LANGUAGE plpgsql AS $$
        DECLARE m wms.stock_movement; l wms.receipt_line; r wms.receipt;
        BEGIN
          SELECT * INTO m FROM wms.stock_movement WHERE id=p_id;
          SELECT * INTO l FROM wms.receipt_line WHERE id=m.receipt_line_id;
          SELECT * INTO r FROM wms.receipt WHERE id=l.receipt_id;
          PERFORM wms.native_origin_require(m.id IS NOT NULL AND m.organization_id>0
            AND m.kind='in' AND m.reason='receipt' AND l.id IS NOT NULL AND r.id IS NOT NULL
            AND r.organization_id=m.organization_id AND r.status='accepted'
            AND r.warehouse=m.warehouse AND l.sku_code=m.sku_code AND l.accepted_qty>0
            AND m.qty=l.accepted_qty AND m.batch_ref IS NOT DISTINCT FROM l.batch_ref
            AND m.location_id IS NOT DISTINCT FROM l.location_id AND m.doc_ref=r.number
            AND (
              (r.source='procurement' AND EXISTS(SELECT 1 FROM wms.primary_receipt_binding b,
                LATERAL jsonb_array_elements(b.line_bindings::jsonb) e
                WHERE b.receipt_id=r.id AND b.organization_id=m.organization_id
                  AND e->'receipt_line_id'=to_jsonb(l.id) AND e->>'sku_code'=l.sku_code))
              OR
              (r.source='customer_return' AND EXISTS(
                SELECT 1
                  FROM wms.shipment_return_stock_admission a
                  JOIN wms.shipment_return_stock_admission_line al ON al.admission_id=a.id
                  JOIN wms.shipment_return_quality_decision qd ON qd.id=a.quality_decision_id
                  JOIN wms.shipment_return_quality_decision_line ql ON ql.id=al.quality_line_id
                  JOIN accounting.shipment_return_accounting_line arl
                    ON arl.quality_line_id=ql.id AND arl.accounting_line_id=al.accounting_line_id
                  JOIN accounting.line ledger_line ON ledger_line.id=arl.accounting_line_id
                  JOIN accounting.entry ledger_entry ON ledger_entry.id=ledger_line.entry_id
                 WHERE a.receipt_id=r.id AND a.organization_id=m.organization_id
                   AND a.status='admitted' AND a.warehouse=r.warehouse
                   AND qd.organization_id=a.organization_id AND qd.status='final'
                   AND qd.decision_digest=a.quality_digest
                   AND qd.intake_id=a.intake_id AND qd.source_key=a.source_key
                   AND qd.warehouse_id=a.warehouse_id AND qd.warehouse=a.warehouse
                   AND ql.decision_id=qd.id AND ql.intake_id=a.intake_id
                   AND ql.ready_for_available_stock_quantity=ql.expected_quantity
                   AND ql.rework_quantity=0 AND ql.return_to_supplier_quantity=0 AND ql.writeoff_quantity=0
                   AND al.organization_id=a.organization_id AND al.quality_line_id=ql.id
                   AND al.receipt_line_id=l.id AND al.source_movement_id=m.id
                   AND al.warehouse_id=a.warehouse_id AND al.warehouse=a.warehouse
                   AND al.sku_code=l.sku_code AND al.quantity=l.accepted_qty
                   AND al.internal_lot_id=l.batch_ref AND al.internal_lot_id='return:'||ql.id::text
                   AND al.quantity=arl.quantity AND al.internal_lot_id=arl.internal_lot_id
                   AND al.warehouse_id=arl.warehouse_id AND al.warehouse=arl.warehouse
                   AND al.sku_code=arl.sku_code AND al.unit=arl.unit
                   AND arl.receipt_id=a.accounting_receipt_id
                   AND arl.restored_cost_byn=ledger_line.amount AND ledger_line.quantity=al.quantity
                   AND ledger_line.entry_id=arl.accounting_entry_id AND ledger_line.side='debit'
                   AND ledger_line.category='asset' AND ledger_line.cash=false AND ledger_line.currency='BYN'
                   AND ledger_line.dimensions->>'lot'=al.internal_lot_id
                   AND ledger_line.dimensions->>'warehouse'=al.warehouse
                   AND ledger_line.dimensions->>'sku'=al.sku_code
                   AND ledger_line.dimensions->>'return_quality_line_id'=ql.id::text
                   AND ledger_entry.operation='customer_return' AND ledger_entry.organization_id=a.organization_id
                   AND ledger_entry.posting_date<=a.admitted_on
                   AND l.expected_qty=al.quantity AND l.rejected_qty=0
                   AND m.kind='in' AND m.reason='receipt' AND m.organization_id=a.organization_id
                   AND m.warehouse=a.warehouse AND m.qty=al.quantity AND m.batch_ref=al.internal_lot_id
                   AND m.doc_ref=r.number AND m.location_id IS NOT DISTINCT FROM l.location_id
              ))
            ), 'Native origin must be a proved procurement or accounted customer-return receipt line');
        END $$
    """)

    op.execute("""
        CREATE FUNCTION wms.assert_shipment_return_stock_admission(p_id integer)
        RETURNS void LANGUAGE plpgsql AS $$
        DECLARE a wms.shipment_return_stock_admission; r wms.receipt;
                expected_count integer; covered_count integer; receipt_line_count integer;
        BEGIN
          SELECT * INTO a FROM wms.shipment_return_stock_admission WHERE id=p_id;
          IF NOT FOUND THEN RETURN; END IF;
          SELECT * INTO r FROM wms.receipt WHERE id=a.receipt_id;
          IF r.id IS NULL OR r.organization_id IS DISTINCT FROM a.organization_id
             OR r.source IS DISTINCT FROM 'customer_return' OR r.status IS DISTINCT FROM 'accepted'
             OR r.warehouse IS DISTINCT FROM a.warehouse
             OR r.entity_ref IS DISTINCT FROM 'customer-return-admission:'||a.request_key THEN
            RAISE EXCEPTION 'Return stock admission receipt does not match its immutable header';
          END IF;
          IF a.admitted_on IS DISTINCT FROM (now() AT TIME ZONE 'Europe/Minsk')::date THEN
            RAISE EXCEPTION 'Customer return stock admission must use the current Minsk date';
          END IF;
          IF EXISTS(
            SELECT 1 FROM wms.shipment_return_quality_decision_line ql
             WHERE ql.decision_id=a.quality_decision_id
               AND (ql.ready_for_available_stock_quantity<>ql.expected_quantity
                 OR ql.rework_quantity<>0 OR ql.return_to_supplier_quantity<>0 OR ql.writeoff_quantity<>0)
          ) THEN RAISE EXCEPTION 'Only intact full quality lines can be admitted'; END IF;
          SELECT count(*) INTO expected_count FROM wms.shipment_return_quality_decision_line ql
           WHERE ql.decision_id=a.quality_decision_id AND ql.ready_for_available_stock_quantity>0;
          SELECT count(*) INTO covered_count FROM wms.shipment_return_stock_admission_line al
           WHERE al.admission_id=a.id;
          SELECT count(*) INTO receipt_line_count FROM wms.receipt_line l WHERE l.receipt_id=a.receipt_id;
          IF expected_count=0 OR covered_count<>expected_count OR receipt_line_count<>expected_count THEN
            RAISE EXCEPTION 'Return admission must cover every intact quality line with one receipt and movement';
          END IF;
          IF EXISTS(
            SELECT 1 FROM wms.shipment_return_stock_admission_line al
            WHERE al.admission_id=a.id
              AND NOT EXISTS(SELECT 1 FROM wms.stock_movement m
               WHERE m.id=al.source_movement_id AND m.receipt_line_id=al.receipt_line_id
                 AND m.organization_id=a.organization_id AND m.warehouse=a.warehouse
                 AND m.sku_code=al.sku_code AND m.kind='in' AND m.reason='receipt'
                 AND m.qty=al.quantity AND m.batch_ref=al.internal_lot_id)
          ) THEN RAISE EXCEPTION 'Return admission is missing its exact stock movement'; END IF;
        END;
        $$
    """)

    op.execute("""
        CREATE FUNCTION wms.guard_shipment_return_stock_admission_insert()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE qd RECORD; ac RECORD; rec RECORD; wh RECORD; intake RECORD;
        BEGIN
          PERFORM wms.native_origin_lock_name(NEW.warehouse);
          SELECT id,organization_id,source_key,intake_request_key,intake_id,warehouse_id,warehouse,decision_digest,
                 intake_digest,status
            INTO qd FROM wms.shipment_return_quality_decision WHERE id=NEW.quality_decision_id FOR UPDATE;
          SELECT id,organization_id,source_key,intake_id,intake_request_key,quality_decision_id,
                 intake_digest,quality_digest,digest,posting_date
            INTO ac FROM accounting.shipment_return_accounting_receipt WHERE id=NEW.accounting_receipt_id FOR UPDATE;
          SELECT id,organization_id,source,entity_ref,warehouse,status
            INTO rec FROM wms.receipt WHERE id=NEW.receipt_id FOR UPDATE;
          SELECT id,organization_id,source_key,request_key,warehouse_id,warehouse,record_digest
            INTO intake FROM wms.shipment_return_intake WHERE id=NEW.intake_id FOR UPDATE;
          SELECT id,organization_id,name,origin_tracking_required,is_active
            INTO wh FROM wms.warehouse_directory WHERE id=NEW.warehouse_id FOR SHARE;
          IF qd.id IS NULL OR ac.id IS NULL OR rec.id IS NULL OR wh.id IS NULL
             OR qd.organization_id IS DISTINCT FROM NEW.organization_id
             OR qd.source_key IS DISTINCT FROM NEW.source_key
             OR qd.intake_request_key IS DISTINCT FROM NEW.intake_request_key
             OR qd.intake_id IS DISTINCT FROM NEW.intake_id
             OR qd.warehouse_id IS DISTINCT FROM NEW.warehouse_id
             OR qd.warehouse IS DISTINCT FROM NEW.warehouse
             OR qd.decision_digest IS DISTINCT FROM NEW.quality_digest
             OR qd.intake_digest IS DISTINCT FROM intake.record_digest OR qd.status IS DISTINCT FROM 'final'
             OR intake.id IS DISTINCT FROM NEW.intake_id
             OR intake.organization_id IS DISTINCT FROM NEW.organization_id
             OR intake.source_key IS DISTINCT FROM NEW.source_key
             OR intake.request_key IS DISTINCT FROM NEW.intake_request_key
             OR intake.warehouse_id IS DISTINCT FROM NEW.warehouse_id
             OR intake.warehouse IS DISTINCT FROM NEW.warehouse
             OR ac.organization_id IS DISTINCT FROM NEW.organization_id
             OR ac.source_key IS DISTINCT FROM NEW.source_key
             OR ac.intake_id IS DISTINCT FROM qd.intake_id
             OR ac.intake_request_key IS DISTINCT FROM NEW.intake_request_key
             OR ac.quality_decision_id IS DISTINCT FROM qd.id
             OR ac.intake_digest IS DISTINCT FROM intake.record_digest
             OR ac.quality_digest IS DISTINCT FROM NEW.quality_digest
             OR ac.digest IS DISTINCT FROM NEW.accounting_digest
             OR rec.organization_id IS DISTINCT FROM NEW.organization_id
             OR rec.source IS DISTINCT FROM 'customer_return' OR rec.status IS DISTINCT FROM 'accepted'
             OR rec.warehouse IS DISTINCT FROM NEW.warehouse
             OR rec.entity_ref IS DISTINCT FROM 'customer-return-admission:'||NEW.request_key
             OR wh.organization_id IS DISTINCT FROM NEW.organization_id
             OR wh.name IS DISTINCT FROM NEW.warehouse OR wh.origin_tracking_required IS DISTINCT FROM true
             OR wh.is_active IS DISTINCT FROM true
             OR NEW.admitted_on IS DISTINCT FROM (now() AT TIME ZONE 'Europe/Minsk')::date THEN
            RAISE EXCEPTION 'Return stock admission must match exact current QC, accounting, receipt and warehouse evidence';
          END IF;
          RETURN NEW;
        END;
        $$
    """)

    op.execute("""
        CREATE FUNCTION wms.guard_shipment_return_stock_admission_line_insert()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE a RECORD; ql RECORD; arl RECORD; ledger_line RECORD;
                receipt_line RECORD; movement RECORD;
        BEGIN
          SELECT id,organization_id,intake_id,quality_decision_id,accounting_receipt_id,
                 receipt_id,warehouse_id,warehouse,status
            INTO a FROM wms.shipment_return_stock_admission WHERE id=NEW.admission_id FOR UPDATE;
          SELECT id,decision_id,intake_id,intake_line_id,line_source,lot,receipt_line_id,source_movement_id,
                 warehouse_id,warehouse,sku_code,unit,expected_quantity,ready_for_available_stock_quantity,
                 rework_quantity,return_to_supplier_quantity,writeoff_quantity
            INTO ql FROM wms.shipment_return_quality_decision_line WHERE id=NEW.quality_line_id FOR SHARE;
          SELECT id,receipt_id,quality_line_id,accounting_entry_id,accounting_line_id,
                 warehouse_id,warehouse,sku_code,unit,quantity,internal_lot_id,restored_cost_byn
            INTO arl FROM accounting.shipment_return_accounting_line
           WHERE accounting_line_id=NEW.accounting_line_id FOR SHARE;
          SELECT entry_id,side,category,cash,currency,quantity,amount,dimensions
            INTO ledger_line FROM accounting.line WHERE id=NEW.accounting_line_id FOR SHARE;
          SELECT id,receipt_id,sku_code,expected_qty,accepted_qty,rejected_qty,batch_ref,location_id
            INTO receipt_line FROM wms.receipt_line WHERE id=NEW.receipt_line_id FOR SHARE;
          SELECT id,organization_id,sku_code,warehouse,kind,qty,reason,batch_ref,doc_ref,
                 receipt_line_id,location_id
            INTO movement FROM wms.stock_movement WHERE id=NEW.source_movement_id FOR SHARE;
          IF a.id IS NULL OR ql.id IS NULL OR arl.id IS NULL OR ledger_line.entry_id IS NULL
             OR receipt_line.id IS NULL OR movement.id IS NULL
             OR a.organization_id IS DISTINCT FROM NEW.organization_id
             OR a.status IS DISTINCT FROM 'admitted'
             OR ql.decision_id IS DISTINCT FROM a.quality_decision_id
             OR ql.intake_id IS DISTINCT FROM a.intake_id
             OR ql.ready_for_available_stock_quantity IS DISTINCT FROM ql.expected_quantity
             OR ql.rework_quantity<>0 OR ql.return_to_supplier_quantity<>0 OR ql.writeoff_quantity<>0
             OR NEW.organization_id IS DISTINCT FROM a.organization_id
             OR NEW.quality_line_id IS DISTINCT FROM ql.id
             OR NEW.accounting_line_id IS DISTINCT FROM arl.accounting_line_id
             OR NEW.warehouse_id IS DISTINCT FROM a.warehouse_id OR NEW.warehouse IS DISTINCT FROM a.warehouse
             OR NEW.sku_code IS DISTINCT FROM ql.sku_code OR NEW.unit IS DISTINCT FROM ql.unit
             OR NEW.quantity IS DISTINCT FROM ql.ready_for_available_stock_quantity
             OR NEW.internal_lot_id IS DISTINCT FROM 'return:'||ql.id::text
             OR NEW.quantity IS DISTINCT FROM arl.quantity OR NEW.internal_lot_id IS DISTINCT FROM arl.internal_lot_id
             OR arl.receipt_id IS DISTINCT FROM a.accounting_receipt_id
             OR arl.quality_line_id IS DISTINCT FROM ql.id
             OR arl.warehouse_id IS DISTINCT FROM a.warehouse_id OR arl.warehouse IS DISTINCT FROM a.warehouse
             OR arl.sku_code IS DISTINCT FROM ql.sku_code OR arl.unit IS DISTINCT FROM ql.unit
             OR ledger_line.entry_id IS DISTINCT FROM arl.accounting_entry_id OR ledger_line.side IS DISTINCT FROM 'debit'
             OR ledger_line.category IS DISTINCT FROM 'asset' OR ledger_line.cash IS DISTINCT FROM false
             OR ledger_line.currency IS DISTINCT FROM 'BYN' OR ledger_line.quantity IS DISTINCT FROM NEW.quantity
             OR ledger_line.amount IS DISTINCT FROM arl.restored_cost_byn
             OR ledger_line.dimensions->>'lot' IS DISTINCT FROM NEW.internal_lot_id
             OR ledger_line.dimensions->>'warehouse' IS DISTINCT FROM NEW.warehouse
             OR ledger_line.dimensions->>'sku' IS DISTINCT FROM NEW.sku_code
             OR ledger_line.dimensions->>'return_quality_line_id' IS DISTINCT FROM ql.id::text
             OR receipt_line.receipt_id IS DISTINCT FROM a.receipt_id
             OR receipt_line.sku_code IS DISTINCT FROM NEW.sku_code
             OR receipt_line.expected_qty IS DISTINCT FROM NEW.quantity
             OR receipt_line.accepted_qty IS DISTINCT FROM NEW.quantity
             OR receipt_line.rejected_qty IS DISTINCT FROM 0
             OR receipt_line.batch_ref IS DISTINCT FROM NEW.internal_lot_id
             OR movement.receipt_line_id IS DISTINCT FROM receipt_line.id
             OR movement.organization_id IS DISTINCT FROM NEW.organization_id
             OR movement.sku_code IS DISTINCT FROM NEW.sku_code OR movement.warehouse IS DISTINCT FROM NEW.warehouse
             OR movement.kind IS DISTINCT FROM 'in' OR movement.reason IS DISTINCT FROM 'receipt'
             OR movement.qty IS DISTINCT FROM NEW.quantity OR movement.batch_ref IS DISTINCT FROM NEW.internal_lot_id
             OR movement.doc_ref IS DISTINCT FROM (SELECT number FROM wms.receipt WHERE id=a.receipt_id)
             OR movement.location_id IS DISTINCT FROM receipt_line.location_id THEN
            RAISE EXCEPTION 'Return stock admission line differs from exact QC, ledger or WMS origin';
          END IF;
          RETURN NEW;
        END;
        $$
    """)

    op.execute("""
        CREATE FUNCTION wms.guard_customer_return_receipt_line()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE old_source text; new_source text; a RECORD; matched integer;
        BEGIN
          IF TG_OP='UPDATE' THEN
            SELECT source INTO old_source FROM wms.receipt WHERE id=OLD.receipt_id;
            SELECT source INTO new_source FROM wms.receipt WHERE id=NEW.receipt_id;
            IF old_source='customer_return' OR new_source='customer_return' THEN
              RAISE EXCEPTION 'Customer return receipt lines are immutable';
            END IF;
            RETURN NEW;
          ELSIF TG_OP='DELETE' THEN
            SELECT source INTO old_source FROM wms.receipt WHERE id=OLD.receipt_id;
            IF old_source='customer_return' THEN RAISE EXCEPTION 'Customer return receipt lines are immutable'; END IF;
            RETURN OLD;
          END IF;
          SELECT id,organization_id,quality_decision_id,accounting_receipt_id,warehouse_id,warehouse,status
            INTO a FROM wms.shipment_return_stock_admission WHERE receipt_id=NEW.receipt_id FOR SHARE;
          SELECT source INTO new_source FROM wms.receipt WHERE id=NEW.receipt_id;
          IF new_source='customer_return' THEN
            SELECT count(*) INTO matched
              FROM accounting.shipment_return_accounting_line al
              JOIN wms.shipment_return_quality_decision_line ql ON ql.id=al.quality_line_id
              WHERE al.receipt_id=a.accounting_receipt_id AND al.internal_lot_id=NEW.batch_ref
                AND al.sku_code=NEW.sku_code AND al.quantity=NEW.accepted_qty
                AND ql.decision_id=a.quality_decision_id
                AND ql.ready_for_available_stock_quantity=ql.expected_quantity
                AND ql.rework_quantity=0 AND ql.return_to_supplier_quantity=0 AND ql.writeoff_quantity=0;
            IF a.id IS NULL OR matched<>1 OR NEW.expected_qty IS DISTINCT FROM NEW.accepted_qty
               OR NEW.rejected_qty IS DISTINCT FROM 0 THEN
              RAISE EXCEPTION 'Customer return receipt line has no exact intact QC and accounting origin';
            END IF;
          END IF;
          RETURN NEW;
        END;
        $$
    """)

    op.execute("""
        CREATE FUNCTION wms.guard_return_stock_admission_immutable()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'Customer return stock admission records are immutable'; END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION wms.assert_customer_return_receipt_admitted()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE admission_id integer;
        BEGIN
          IF NEW.source='customer_return' THEN
            SELECT id INTO admission_id FROM wms.shipment_return_stock_admission
             WHERE receipt_id=NEW.id AND organization_id=NEW.organization_id;
            IF admission_id IS NULL THEN
              RAISE EXCEPTION 'Customer return receipt cannot commit without its immutable admission';
            END IF;
            PERFORM wms.assert_shipment_return_stock_admission(admission_id);
          END IF;
          RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION wms.assert_return_stock_admission_trigger()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE admission_id integer;
        BEGIN
          IF TG_TABLE_NAME='shipment_return_stock_admission' THEN
            admission_id:=NEW.id;
          ELSE
            admission_id:=NEW.admission_id;
          END IF;
          PERFORM wms.assert_shipment_return_stock_admission(admission_id);
          RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE FUNCTION wms.assert_customer_return_receipt_line_complete()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE source text; admission_id integer;
        BEGIN
          SELECT r.source INTO source FROM wms.receipt r WHERE r.id=NEW.receipt_id;
          IF source='customer_return' THEN
            SELECT a.id INTO admission_id FROM wms.shipment_return_stock_admission a
             WHERE a.receipt_id=NEW.receipt_id;
            IF admission_id IS NULL THEN
              RAISE EXCEPTION 'Customer return receipt line has no immutable stock admission';
            END IF;
            PERFORM wms.assert_shipment_return_stock_admission(admission_id);
          END IF;
          RETURN NEW;
        END;
        $$
    """)

    op.execute("""
        CREATE TRIGGER guard_shipment_return_stock_admission_insert
        BEFORE INSERT ON wms.shipment_return_stock_admission
        FOR EACH ROW EXECUTE FUNCTION wms.guard_shipment_return_stock_admission_insert()
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_stock_admission_line_insert
        BEFORE INSERT ON wms.shipment_return_stock_admission_line
        FOR EACH ROW EXECUTE FUNCTION wms.guard_shipment_return_stock_admission_line_insert()
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_stock_admission_immutable
        BEFORE UPDATE OR DELETE OR TRUNCATE ON wms.shipment_return_stock_admission
        FOR EACH STATEMENT EXECUTE FUNCTION wms.guard_return_stock_admission_immutable()
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_stock_admission_line_immutable
        BEFORE UPDATE OR DELETE OR TRUNCATE ON wms.shipment_return_stock_admission_line
        FOR EACH STATEMENT EXECUTE FUNCTION wms.guard_return_stock_admission_immutable()
    """)
    op.execute("""
        CREATE TRIGGER guard_customer_return_receipt_line
        BEFORE INSERT OR UPDATE OR DELETE ON wms.receipt_line
        FOR EACH ROW EXECUTE FUNCTION wms.guard_customer_return_receipt_line()
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER assert_customer_return_receipt_admitted
        AFTER INSERT ON wms.receipt DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION wms.assert_customer_return_receipt_admitted()
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER assert_customer_return_receipt_line_complete
        AFTER INSERT ON wms.receipt_line DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION wms.assert_customer_return_receipt_line_complete()
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER assert_shipment_return_stock_admission_complete
        AFTER INSERT ON wms.shipment_return_stock_admission DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION wms.assert_return_stock_admission_trigger()
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER assert_shipment_return_stock_admission_line_complete
        AFTER INSERT ON wms.shipment_return_stock_admission_line DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION wms.assert_return_stock_admission_trigger()
    """)
    # 0206's deferred movement guard requires every receipt movement to have a
    # procurement primary_receipt_binding. Preserve that exact rule for normal
    # receipts, but route the new customer_return source through the stricter
    # 0235 verifier, which binds the movement to QC and the 0234 ledger line.
    op.execute("""
        CREATE OR REPLACE FUNCTION wms.validate_receipt_movement_origin() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE source_line wms.receipt_line;
        DECLARE receipt wms.receipt;
        DECLARE binding wms.primary_receipt_binding;
        BEGIN
            IF NEW.receipt_line_id IS NULL THEN RETURN NEW; END IF;
            SELECT * INTO source_line FROM wms.receipt_line WHERE id = NEW.receipt_line_id;
            IF source_line.id IS NULL THEN
                RAISE EXCEPTION 'Receipt movement origin has no physical line' USING ERRCODE = '23514';
            END IF;
            SELECT * INTO receipt FROM wms.receipt WHERE id = source_line.receipt_id;
            IF receipt.source = 'customer_return' THEN
                PERFORM wms.native_origin_validate_receipt_movement(NEW.id);
                RETURN NEW;
            END IF;
            SELECT * INTO binding FROM wms.primary_receipt_binding WHERE receipt_id = source_line.receipt_id;
            IF receipt.id IS NULL OR binding.receipt_id IS NULL
               OR receipt.status <> 'accepted'
               OR NEW.organization_id IS DISTINCT FROM receipt.organization_id
               OR NEW.organization_id IS DISTINCT FROM binding.organization_id
               OR NEW.sku_code <> source_line.sku_code
               OR NEW.warehouse <> receipt.warehouse
               OR NEW.qty <= 0 OR source_line.accepted_qty IS NULL
               OR NEW.qty <> source_line.accepted_qty
               OR NEW.location_id IS DISTINCT FROM source_line.location_id
               OR NEW.batch_ref <> source_line.batch_ref
               OR NEW.doc_ref <> receipt.number
               OR NEW.kind <> 'in' OR NEW.reason <> 'receipt'
               OR NOT EXISTS (
                   SELECT 1 FROM jsonb_array_elements(binding.line_bindings::jsonb) AS line
                   WHERE (line->>'receipt_line_id')::integer = source_line.id
                     AND line->>'sku_code' = source_line.sku_code
               ) THEN
                RAISE EXCEPTION 'Receipt movement origin differs from its primary physical line'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("LOCK TABLE wms.shipment_return_stock_admission, wms.shipment_return_stock_admission_line "
               "IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
          IF EXISTS(SELECT 1 FROM wms.shipment_return_stock_admission)
             OR EXISTS(SELECT 1 FROM wms.shipment_return_stock_admission_line)
             OR EXISTS(SELECT 1 FROM wms.receipt WHERE source='customer_return')
             THEN
            RAISE EXCEPTION 'Customer return stock admissions and dependent origins must be preserved before downgrade';
          END IF;
        END $$
    """)
    op.execute("DROP TRIGGER assert_shipment_return_stock_admission_line_complete ON wms.shipment_return_stock_admission_line")
    op.execute("DROP TRIGGER assert_shipment_return_stock_admission_complete ON wms.shipment_return_stock_admission")
    op.execute("DROP TRIGGER assert_customer_return_receipt_admitted ON wms.receipt")
    op.execute("DROP TRIGGER assert_customer_return_receipt_line_complete ON wms.receipt_line")
    op.execute("DROP TRIGGER guard_customer_return_receipt_line ON wms.receipt_line")
    op.execute("DROP TRIGGER guard_shipment_return_stock_admission_line_immutable ON wms.shipment_return_stock_admission_line")
    op.execute("DROP TRIGGER guard_shipment_return_stock_admission_immutable ON wms.shipment_return_stock_admission")
    op.execute("DROP TRIGGER guard_shipment_return_stock_admission_line_insert ON wms.shipment_return_stock_admission_line")
    op.execute("DROP TRIGGER guard_shipment_return_stock_admission_insert ON wms.shipment_return_stock_admission")
    op.execute("DROP FUNCTION wms.assert_return_stock_admission_trigger()")
    op.execute("DROP FUNCTION wms.assert_customer_return_receipt_admitted()")
    op.execute("DROP FUNCTION wms.assert_customer_return_receipt_line_complete()")
    op.execute("DROP FUNCTION wms.guard_return_stock_admission_immutable()")
    op.execute("DROP FUNCTION wms.guard_customer_return_receipt_line()")
    op.execute("DROP FUNCTION wms.guard_shipment_return_stock_admission_line_insert()")
    op.execute("DROP FUNCTION wms.guard_shipment_return_stock_admission_insert()")
    op.execute("DROP FUNCTION wms.assert_shipment_return_stock_admission(integer)")
    op.drop_index("ix_return_stock_admission_line_header", table_name="shipment_return_stock_admission_line", schema="wms")
    op.drop_table("shipment_return_stock_admission_line", schema="wms")
    op.drop_index("ix_return_stock_admission_org_intake", table_name="shipment_return_stock_admission", schema="wms")
    op.drop_table("shipment_return_stock_admission", schema="wms")
    op.execute("""
        CREATE OR REPLACE FUNCTION wms.native_origin_guard_receipt() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE strict_old boolean; strict_new boolean;
        BEGIN
          IF TG_OP='INSERT' THEN PERFORM wms.native_origin_lock_names(NULL,NEW.warehouse);
          ELSIF TG_OP='DELETE' THEN PERFORM wms.native_origin_lock_names(OLD.warehouse,NULL);
          ELSE PERFORM wms.native_origin_lock_names(OLD.warehouse,NEW.warehouse); END IF;
          IF TG_OP<>'INSERT' THEN
            SELECT EXISTS(SELECT 1 FROM wms.warehouse_directory d WHERE d.origin_tracking_required
              AND d.name=OLD.warehouse AND (OLD.organization_id IS NULL OR d.organization_id=OLD.organization_id)) INTO strict_old;
          END IF;
          IF TG_OP='DELETE' THEN
            PERFORM wms.native_origin_require(NOT strict_old,'Strict origin receipt history is immutable'); RETURN OLD;
          END IF;
          SELECT EXISTS(SELECT 1 FROM wms.warehouse_directory d WHERE d.origin_tracking_required
            AND d.name=NEW.warehouse AND (NEW.organization_id IS NULL OR d.organization_id=NEW.organization_id)) INTO strict_new;
          IF strict_new THEN
            PERFORM wms.native_origin_require(NEW.organization_id>0 AND NEW.source='procurement',
              'Strict origin receipts require an owned procurement basis');
          END IF;
          IF TG_OP='UPDATE' AND (strict_old OR strict_new) THEN
            PERFORM wms.native_origin_require(ROW(NEW.id,NEW.organization_id,NEW.warehouse,NEW.source)
              IS NOT DISTINCT FROM ROW(OLD.id,OLD.organization_id,OLD.warehouse,OLD.source),
              'Strict origin receipt scope is immutable');
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION wms.native_origin_validate_receipt_movement(p_id integer) RETURNS void
        LANGUAGE plpgsql AS $$
        DECLARE m wms.stock_movement; l wms.receipt_line; r wms.receipt;
        BEGIN
          SELECT * INTO m FROM wms.stock_movement WHERE id=p_id;
          SELECT * INTO l FROM wms.receipt_line WHERE id=m.receipt_line_id;
          SELECT * INTO r FROM wms.receipt WHERE id=l.receipt_id;
          PERFORM wms.native_origin_require(m.id IS NOT NULL AND m.organization_id>0
            AND m.kind='in' AND m.reason='receipt' AND l.id IS NOT NULL AND r.id IS NOT NULL
            AND r.organization_id=m.organization_id AND r.source='procurement' AND r.status='accepted'
            AND r.warehouse=m.warehouse AND l.sku_code=m.sku_code AND l.accepted_qty>0
            AND m.qty=l.accepted_qty AND m.batch_ref IS NOT DISTINCT FROM l.batch_ref
            AND m.location_id IS NOT DISTINCT FROM l.location_id AND m.doc_ref=r.number
            AND EXISTS(SELECT 1 FROM wms.primary_receipt_binding b,
              LATERAL jsonb_array_elements(b.line_bindings::jsonb) e
              WHERE b.receipt_id=r.id AND b.organization_id=m.organization_id
                AND e->'receipt_line_id'=to_jsonb(l.id) AND e->>'sku_code'=l.sku_code),
            'Native origin must be a positive accepted procurement QC receipt line');
        END $$
    """)
    # Restore the historical 0206 movement validation body while keeping its
    # existing deferred trigger attached. The downgrade guard above guarantees
    # that no customer_return origin remains when this function is restored.
    op.execute("""
        CREATE OR REPLACE FUNCTION wms.validate_receipt_movement_origin() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE source_line wms.receipt_line;
        DECLARE receipt wms.receipt;
        DECLARE binding wms.primary_receipt_binding;
        BEGIN
            IF NEW.receipt_line_id IS NULL THEN RETURN NEW; END IF;
            SELECT * INTO source_line FROM wms.receipt_line WHERE id = NEW.receipt_line_id;
            IF source_line.id IS NULL THEN
                RAISE EXCEPTION 'Receipt movement origin has no physical line' USING ERRCODE = '23514';
            END IF;
            SELECT * INTO receipt FROM wms.receipt WHERE id = source_line.receipt_id;
            SELECT * INTO binding FROM wms.primary_receipt_binding WHERE receipt_id = source_line.receipt_id;
            IF receipt.id IS NULL OR binding.receipt_id IS NULL
               OR receipt.status <> 'accepted'
               OR NEW.organization_id IS DISTINCT FROM receipt.organization_id
               OR NEW.organization_id IS DISTINCT FROM binding.organization_id
               OR NEW.sku_code <> source_line.sku_code
               OR NEW.warehouse <> receipt.warehouse
               OR NEW.qty <= 0 OR source_line.accepted_qty IS NULL
               OR NEW.qty <> source_line.accepted_qty
               OR NEW.location_id IS DISTINCT FROM source_line.location_id
               OR NEW.batch_ref <> source_line.batch_ref
               OR NEW.doc_ref <> receipt.number
               OR NEW.kind <> 'in' OR NEW.reason <> 'receipt'
               OR NOT EXISTS (
                   SELECT 1 FROM jsonb_array_elements(binding.line_bindings::jsonb) AS line
                   WHERE (line->>'receipt_line_id')::integer = source_line.id
                     AND line->>'sku_code' = source_line.sku_code
               ) THEN
                RAISE EXCEPTION 'Receipt movement origin differs from its primary physical line'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$
    """)
