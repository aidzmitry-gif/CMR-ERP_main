LOCK TABLE wms.shipment_return_stock_admission_line IN SHARE ROW EXCLUSIVE MODE;

CREATE TABLE accounting.quantity_return_fifo_source (
    admission_line_id integer PRIMARY KEY REFERENCES wms.shipment_return_stock_admission_line(id) ON DELETE RESTRICT,
    registration_token integer NOT NULL UNIQUE CHECK (registration_token > 0)
);

CREATE FUNCTION accounting.assign_quantity_return_fifo_token() RETURNS trigger
LANGUAGE plpgsql AS $register$
DECLARE source record;
BEGIN
    IF NEW.registration_token IS NOT NULL THEN
        RAISE EXCEPTION 'Return FIFO registration token is database assigned';
    END IF;
    SELECT a.organization_id, a.accounting_receipt_id, arl.restored_cost_byn INTO STRICT source
    FROM wms.shipment_return_stock_admission_line al
    JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id AND a.organization_id=al.organization_id
    JOIN accounting.shipment_return_accounting_line arl
      ON arl.receipt_id=a.accounting_receipt_id AND arl.quality_line_id=al.quality_line_id
    WHERE al.id=NEW.admission_line_id AND a.status='admitted'
      AND al.accounting_line_id IS NULL AND arl.accounting_line_id IS NULL;
    PERFORM 1 FROM accounting.organization WHERE id=source.organization_id FOR UPDATE;
    IF NOT wms.verify_quantity_return_admission(source.accounting_receipt_id, source.restored_cost_byn) THEN
        RAISE EXCEPTION 'Return FIFO source has no verified zero-cost basis';
    END IF;
    NEW.registration_token := nextval(pg_get_serial_sequence('accounting.entry','id')::regclass);
    RETURN NEW;
END $register$;

CREATE TRIGGER assign_quantity_return_fifo_token BEFORE INSERT ON accounting.quantity_return_fifo_source
FOR EACH ROW EXECUTE FUNCTION accounting.assign_quantity_return_fifo_token();
CREATE TRIGGER immutable_quantity_return_fifo_source BEFORE UPDATE OR DELETE ON accounting.quantity_return_fifo_source
FOR EACH ROW EXECUTE FUNCTION accounting.reject_history_mutation();
CREATE TRIGGER no_truncate_quantity_return_fifo_source BEFORE TRUNCATE ON accounting.quantity_return_fifo_source
FOR EACH STATEMENT EXECUTE FUNCTION accounting.reject_history_mutation();

CREATE FUNCTION accounting.register_quantity_return_fifo_source() RETURNS trigger
LANGUAGE plpgsql AS $register$
BEGIN
    IF NEW.accounting_line_id IS NULL THEN
        INSERT INTO accounting.quantity_return_fifo_source(admission_line_id) VALUES (NEW.id);
    END IF;
    RETURN NEW;
END $register$;

CREATE TRIGGER register_quantity_return_fifo_source AFTER INSERT ON wms.shipment_return_stock_admission_line
FOR EACH ROW EXECUTE FUNCTION accounting.register_quantity_return_fifo_source();

-- Existing admitted lots retain their physical date. Their replay token starts at
-- this migration, so a previously recorded same-day valuation never sees them retroactively.
INSERT INTO accounting.quantity_return_fifo_source(admission_line_id)
SELECT al.id FROM wms.shipment_return_stock_admission_line al
JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id
WHERE al.accounting_line_id IS NULL
ORDER BY a.organization_id,a.admitted_on,a.id,al.id;

CREATE FUNCTION accounting.read_quantity_return_fifo_source(
    target_org integer, target_admission_line integer, as_of_date date, before_token integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $source$
DECLARE basis record;
BEGIN
    SELECT q.registration_token, a.id AS admission_id, a.admitted_on,
           ar.id AS accounting_receipt_id, ar.anchor_entry_id AS return_anchor_entry_id,
           al.id AS admission_line_id, al.quality_line_id, al.source_movement_id,
           al.receipt_line_id, al.warehouse_id, al.warehouse, al.sku_code,
           al.internal_lot_id AS lot, al.quantity, claim.proof->>'account' AS account,
           arl.restored_cost_byn
      INTO basis
    FROM accounting.quantity_return_fifo_source q
    JOIN wms.shipment_return_stock_admission_line al ON al.id=q.admission_line_id
    JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id AND a.organization_id=al.organization_id
    JOIN accounting.shipment_return_accounting_receipt ar
      ON ar.id=a.accounting_receipt_id AND ar.organization_id=a.organization_id
    JOIN accounting.shipment_return_accounting_line arl ON arl.receipt_id=ar.id AND arl.quality_line_id=al.quality_line_id
    CROSS JOIN LATERAL (
        SELECT item->'origin' AS proof
        FROM jsonb_array_elements(ar.snapshot::jsonb->'quantity_origins') item
        WHERE item->'quality_line_id'=to_jsonb(al.quality_line_id)
    ) claim
    WHERE q.admission_line_id=target_admission_line AND a.organization_id=target_org
      AND a.status='admitted' AND ar.posting_date<=a.admitted_on AND a.admitted_on<=as_of_date
      AND (before_token IS NULL OR q.registration_token<before_token)
      AND q.registration_token>ar.anchor_entry_id
      AND al.accounting_line_id IS NULL AND arl.accounting_line_id IS NULL
      AND al.internal_lot_id='return:'||al.quality_line_id::text
      AND arl.internal_lot_id=al.internal_lot_id AND arl.quantity=al.quantity
      AND arl.warehouse_id=al.warehouse_id AND arl.warehouse=al.warehouse AND arl.sku_code=al.sku_code
      AND split_part(claim.proof->>'account','.',1)='41';
    IF NOT FOUND THEN RETURN NULL; END IF;
    PERFORM wms.native_origin_validate_receipt_movement(basis.source_movement_id);
    IF NOT wms.verify_quantity_return_admission(basis.accounting_receipt_id,basis.restored_cost_byn) THEN
        RETURN NULL;
    END IF;
    -- Until adjustments to this typed layer are independently replayable,
    -- a ledger movement over the same return lot makes zero cost ambiguous.
    IF EXISTS (
        SELECT 1 FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
        WHERE e.organization_id=target_org AND e.posting_date<=as_of_date
          AND (before_token IS NULL OR e.id<before_token)
          AND split_part(l.account_code,'.',1)='41'
          AND l.dimensions->>'warehouse'=basis.warehouse AND l.dimensions->>'sku'=basis.sku_code
          AND l.dimensions->>'lot'=basis.lot
    ) THEN RETURN NULL; END IF;
    RETURN jsonb_build_object(
        'kind','quantity_customer_return','organization_id',target_org,
        'account',basis.account,'admitted_on',basis.admitted_on,'registration_token',basis.registration_token,
        'admission_id',basis.admission_id,'admission_line_id',basis.admission_line_id,
        'accounting_receipt_id',basis.accounting_receipt_id,'return_anchor_entry_id',basis.return_anchor_entry_id,
        'quality_line_id',basis.quality_line_id,'receipt_line_id',basis.receipt_line_id,
        'source_movement_id',basis.source_movement_id,'warehouse_id',basis.warehouse_id,
        'quantity',basis.quantity::text,'amount_byn','0.00',
        'inventory_dimensions',jsonb_build_object('warehouse',basis.warehouse,'sku',basis.sku_code,'lot',basis.lot)
    );
END $source$;
