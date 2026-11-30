CREATE FUNCTION accounting.verify_monetary_freight_return(
    org integer, shipment_key integer, return_receipt integer, return_line integer, origin jsonb, act_digest text
) RETURNS boolean LANGUAGE plpgsql STABLE AS $verify$
DECLARE line accounting.shipment_return_accounting_line; proof jsonb;
BEGIN
  SELECT l.* INTO line FROM accounting.shipment_return_accounting_line l
  JOIN accounting.shipment_return_accounting_receipt r ON r.id=l.receipt_id AND r.organization_id=org
  WHERE r.id=return_receipt AND r.shipment_receipt_id=shipment_key AND l.id=return_line
    AND l.accounting_line_id IS NOT NULL AND l.restored_cost_byn>0
    AND EXISTS (SELECT 1 FROM jsonb_array_elements(r.snapshot::jsonb->'split_cogs') g
                WHERE g->'quality_line_id'=to_jsonb(l.quality_line_id));
  IF NOT FOUND THEN RETURN false; END IF;
  proof := accounting.valued_customer_return_basis(
      org,shipment_key,line.line_source,line.receipt_line_id,line.source_movement_id);
  IF (proof->'origin'=origin AND proof->>'act_digest'=act_digest
      AND line.quantity<=(proof->>'full_quantity')::numeric) IS NOT TRUE THEN RETURN false; END IF;
  PERFORM accounting.verify_split_return_journal(return_receipt);
  RETURN true;
END $verify$;

CREATE FUNCTION accounting.unconsumed_monetary_freight_stock(
    org integer, admission integer, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $source$
DECLARE proof jsonb;
BEGIN
  proof := accounting.read_monetary_return_fifo_source(org,admission,cutoff,before_entry);
  IF proof IS NULL THEN RETURN NULL; END IF;
  -- A further issue of this monetary layer must be represented in the trace
  -- before its share can move from stock to any later sale.
  IF EXISTS (
    SELECT 1 FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
    WHERE e.organization_id=org AND e.posting_date<=cutoff AND (before_entry IS NULL OR e.id<before_entry)
      AND l.account_code=proof->>'account_code' AND l.dimensions::jsonb=proof->'inventory_dimensions'
      AND l.quantity IS NOT NULL AND l.id<>(proof->>'line_id')::integer
  ) OR EXISTS (
    SELECT 1 FROM wms.physical_shipment_act act
    CROSS JOIN LATERAL jsonb_array_elements(act.snapshot::jsonb->'lines') physical
    CROSS JOIN LATERAL jsonb_array_elements(physical->'origin_slices') slice
    LEFT JOIN accounting.shipment_accounting_receipt s ON s.organization_id=act.organization_id
      AND s.source='wms:physical-shipment:'||act.organization_id||':'||act.source_key
    WHERE act.organization_id=org AND act.operation_date<=cutoff
      AND (before_entry IS NULL OR s.anchor_entry_id<before_entry)
      AND slice->'receipt_line_id'=proof->'receipt_line_id' AND slice->'source_movement_id'=proof->'source_movement_id'
  ) THEN RAISE EXCEPTION 'Monetary return freight needs the later stock issue in its verified history'; END IF;
  RETURN proof;
END $source$;

-- Live posting checks unposted physical acts, while an archived replay uses
-- only movements with a confirmed ledger position before its saved cutoff.
CREATE FUNCTION accounting.require_current_monetary_freight_stock() RETURNS trigger
LANGUAGE plpgsql AS $guard$
DECLARE target jsonb;
BEGIN
  FOR target IN SELECT value FROM jsonb_array_elements(NEW.calculation->'destinations')
                WHERE value ? 'monetary_admission_line_id'
  LOOP
    IF accounting.unconsumed_monetary_freight_stock(NEW.organization_id,
        (target->>'monetary_admission_line_id')::integer,'infinity'::date,NULL) IS NULL THEN
      RAISE EXCEPTION 'Monetary return freight requires currently verified stock';
    END IF;
  END LOOP;
  RETURN NULL;
END $guard$;

CREATE CONSTRAINT TRIGGER require_current_monetary_freight_stock AFTER INSERT ON accounting.late_pool_package
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
WHEN (NEW.calculation::jsonb @? '$.destinations[*].monetary_admission_line_id')
EXECUTE FUNCTION accounting.require_current_monetary_freight_stock();
