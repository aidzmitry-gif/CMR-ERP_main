-- A fresh snapshot after the chain of locks must include admissions made by
-- the previous application interface before the new trigger takes effect.
DO $isolation$
BEGIN
  IF current_setting('transaction_isolation')<>'read committed' THEN
    RAISE EXCEPTION 'Monetary return registration upgrade requires read committed isolation';
  END IF;
END $isolation$;

-- Use the same lock order as the WMS admission API before assigning backfill tokens.
LOCK TABLE accounting.organization IN SHARE ROW EXCLUSIVE MODE;
DO $lock$
BEGIN
  PERFORM id FROM accounting.organization ORDER BY id FOR UPDATE;
END $lock$;
LOCK TABLE wms.shipment_return_stock_admission_line IN SHARE ROW EXCLUSIVE MODE;

CREATE TABLE accounting.monetary_return_fifo_source (
    admission_line_id integer PRIMARY KEY
        REFERENCES wms.shipment_return_stock_admission_line(id) ON DELETE RESTRICT,
    registration_token integer NOT NULL UNIQUE CHECK (registration_token > 0)
);

CREATE VIEW accounting.monetary_return_admission_evidence AS
SELECT al.organization_id, al.id AS admission_line_id, a.id AS admission_id, a.admitted_on,
       al.quality_line_id, al.receipt_line_id, al.source_movement_id, al.warehouse_id,
       al.warehouse, al.sku_code, al.internal_lot_id, al.quantity, ar.shipment_receipt_id,
       ar.id AS accounting_receipt_id, arl.id AS return_line_id, ar.anchor_entry_id, ar.posting_date,
       e.id AS entry_id, e.digest AS entry_digest, l.id AS line_id, l.account_code, l.amount,
       l.dimensions::jsonb AS inventory_dimensions
FROM wms.shipment_return_stock_admission_line al
JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id AND a.organization_id=al.organization_id
  AND a.status='admitted' AND a.warehouse_id=al.warehouse_id AND a.warehouse=al.warehouse
JOIN accounting.shipment_return_accounting_receipt ar ON ar.id=a.accounting_receipt_id
  AND ar.organization_id=a.organization_id AND ar.digest=a.accounting_digest
  AND ar.quality_digest=a.quality_digest AND ar.quality_decision_id=a.quality_decision_id
  AND ar.posting_date<=a.admitted_on
JOIN accounting.shipment_return_accounting_line arl ON arl.receipt_id=ar.id
  AND arl.quality_line_id=al.quality_line_id AND arl.accounting_line_id=al.accounting_line_id
  AND arl.internal_lot_id=al.internal_lot_id AND arl.quantity=al.quantity
  AND arl.warehouse_id=al.warehouse_id AND arl.warehouse=al.warehouse AND arl.sku_code=al.sku_code
JOIN accounting.entry anchor ON anchor.id=ar.anchor_entry_id AND anchor.organization_id=ar.organization_id
  AND anchor.source=ar.source AND anchor.operation='customer_return' AND anchor.posting_date=ar.posting_date
JOIN accounting.source_control control ON control.organization_id=ar.organization_id AND control.source=ar.source
  AND control.version=1 AND control.entry_id=anchor.id
JOIN accounting.entry e ON e.id=arl.accounting_entry_id AND e.organization_id=ar.organization_id
  AND e.id>=anchor.id AND e.operation='customer_return' AND e.posting_date=anchor.posting_date
  AND (e.source=ar.source OR starts_with(e.source,ar.source||':part:'))
JOIN accounting.line l ON l.id=arl.accounting_line_id AND l.entry_id=e.id
  AND l.side='debit' AND l.category='asset' AND NOT l.cash AND l.currency='BYN'
  AND split_part(l.account_code,'.',1)='41' AND l.quantity=al.quantity
  AND l.amount=arl.restored_cost_byn AND l.amount>0
  AND l.dimensions->>'warehouse'=al.warehouse AND l.dimensions->>'sku'=al.sku_code
  AND l.dimensions->>'lot'=al.internal_lot_id AND l.dimensions->>'return_quality_line_id'=al.quality_line_id::text
WHERE EXISTS (
  SELECT 1 FROM jsonb_array_elements(ar.snapshot::jsonb->'pages') page
  WHERE (page->>'entry_id')::integer=e.id AND page->>'digest'=e.digest
);

CREATE FUNCTION accounting.assign_monetary_return_fifo_token() RETURNS trigger
LANGUAGE plpgsql AS $register$
DECLARE org integer; evidence accounting.monetary_return_admission_evidence;
BEGIN
  IF NEW.registration_token IS NOT NULL THEN
    RAISE EXCEPTION 'Monetary return registration token is database assigned';
  END IF;
  SELECT organization_id INTO STRICT org
  FROM wms.shipment_return_stock_admission_line WHERE id=NEW.admission_line_id;
  PERFORM 1 FROM accounting.organization WHERE id=org FOR UPDATE;
  SELECT * INTO evidence FROM accounting.monetary_return_admission_evidence
  WHERE admission_line_id=NEW.admission_line_id AND organization_id=org;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'Monetary return registration requires the exact sealed stock debit';
  END IF;
  PERFORM wms.native_origin_validate_receipt_movement(evidence.source_movement_id);
  NEW.registration_token := nextval(pg_get_serial_sequence('accounting.entry','id')::regclass);
  IF NEW.registration_token<=evidence.entry_id THEN
    RAISE EXCEPTION 'Monetary return registration must follow the posted return';
  END IF;
  RETURN NEW;
END $register$;

CREATE TRIGGER assign_monetary_return_fifo_token BEFORE INSERT ON accounting.monetary_return_fifo_source
FOR EACH ROW EXECUTE FUNCTION accounting.assign_monetary_return_fifo_token();
CREATE TRIGGER immutable_monetary_return_fifo_source BEFORE UPDATE OR DELETE OR TRUNCATE
ON accounting.monetary_return_fifo_source FOR EACH STATEMENT EXECUTE FUNCTION accounting.reject_history_mutation();

CREATE FUNCTION accounting.register_monetary_return_fifo_source() RETURNS trigger
LANGUAGE plpgsql AS $register$
BEGIN
  IF EXISTS (SELECT 1 FROM accounting.line WHERE id=NEW.accounting_line_id AND split_part(account_code,'.',1)='41') THEN
    INSERT INTO accounting.monetary_return_fifo_source(admission_line_id) VALUES (NEW.id);
  END IF;
  RETURN NEW;
END $register$;

CREATE TRIGGER register_monetary_return_fifo_source AFTER INSERT ON wms.shipment_return_stock_admission_line
FOR EACH ROW WHEN (NEW.accounting_line_id IS NOT NULL)
EXECUTE FUNCTION accounting.register_monetary_return_fifo_source();

-- Older verified admissions receive the migration's token; no historical
-- financial cutoff can retroactively see a newly registered stock event.
INSERT INTO accounting.monetary_return_fifo_source(admission_line_id)
SELECT admission_line_id FROM accounting.monetary_return_admission_evidence
ORDER BY organization_id, admitted_on, admission_id, admission_line_id;

CREATE FUNCTION accounting.read_monetary_return_fifo_source(
    target_org integer, target_admission_line integer, as_of_date date, before_token integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $source$
DECLARE evidence accounting.monetary_return_admission_evidence; token integer;
BEGIN
  SELECT q.registration_token INTO token
  FROM accounting.monetary_return_fifo_source q
  WHERE q.admission_line_id=target_admission_line AND (before_token IS NULL OR q.registration_token<before_token);
  IF NOT FOUND THEN RETURN NULL; END IF;
  SELECT * INTO evidence FROM accounting.monetary_return_admission_evidence
  WHERE admission_line_id=target_admission_line AND organization_id=target_org
    AND admitted_on<=as_of_date AND entry_id<token;
  IF NOT FOUND THEN RETURN NULL; END IF;
  PERFORM wms.native_origin_validate_receipt_movement(evidence.source_movement_id);
  RETURN (to_jsonb(evidence)-'amount')||jsonb_build_object(
    'kind','monetary_customer_return','registration_token',token,'quantity',evidence.quantity::text,
    'amount_byn',evidence.amount::numeric(20,2)::text,
    'physical_dimensions',jsonb_build_object('warehouse',evidence.warehouse,'sku',evidence.sku_code,
                                              'lot',evidence.internal_lot_id)
  );
END $source$;
