CREATE FUNCTION accounting.quantity_customer_return_origin(
  org integer, shipment_id integer, physical_source text, wms_line integer, incoming_movement integer
) RETURNS jsonb LANGUAGE sql STABLE AS $origin$
  WITH candidates AS (
    SELECT c->'quantity_origin'||jsonb_build_object('shipped_quantity',slice->>'qty') AS proof
    FROM accounting.shipment_accounting_receipt shipment
    CROSS JOIN LATERAL jsonb_array_elements(shipment.snapshot::jsonb->'costs') c
    CROSS JOIN LATERAL jsonb_array_elements(shipment.snapshot::jsonb#>'{act,snapshot,lines}') physical
    CROSS JOIN LATERAL jsonb_array_elements(coalesce(physical->'origin_slices','[]')) slice
    JOIN wms.receipt_line received ON received.id=(slice->>'receipt_line_id')::integer
    WHERE shipment.id=shipment_id AND shipment.organization_id=org
      AND shipment.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
      AND shipment.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
      AND c ? 'quantity_origin' AND (c->>'issue_cost_byn')::numeric=0
      AND physical->>'source'=physical_source
      AND received.id=wms_line AND (slice->>'source_movement_id')::integer=incoming_movement
      AND received.batch_ref=c#>>'{inventory_dimensions,lot}'
      AND physical->>'warehouse'=c#>>'{inventory_dimensions,warehouse}'
      AND physical->>'sku_code'=c#>>'{inventory_dimensions,sku}'
      AND (slice->>'qty')::numeric>0
      AND (SELECT sum((m->>'quantity')::numeric) FROM jsonb_array_elements(shipment.snapshot::jsonb->'mapping') m
           WHERE m->>'line_source'=physical_source AND m->>'account'=c->>'account'
             AND m->>'lot'=received.batch_ref)=(slice->>'qty')::numeric
      AND c->'quantity_origin'=accounting.wms_shipment_quantity_origin(org,
        (shipment.snapshot#>>'{act,act_id}')::integer,(c#>>'{quantity_origin,entry_id}')::integer,
        (c#>>'{quantity_origin,line_id}')::integer,(c->>'issue_quantity')::numeric)
  )
  SELECT proof FROM candidates WHERE (SELECT count(*) FROM candidates)=1
$origin$;

CREATE FUNCTION accounting.verify_quantity_return_package(receipt_key integer) RETURNS void
LANGUAGE plpgsql AS $verify$
DECLARE header accounting.shipment_return_accounting_receipt; item record; expense record; proof jsonb;
        claims jsonb; verified_count integer := 0;
BEGIN
  SELECT * INTO STRICT header FROM accounting.shipment_return_accounting_receipt WHERE id=receipt_key;
  claims := header.snapshot::jsonb->'quantity_origins';
  FOR item IN
    SELECT * FROM accounting.shipment_return_accounting_line l
    WHERE l.receipt_id=receipt_key AND l.accounting_line_id IS NULL
  LOOP
    proof := accounting.quantity_customer_return_origin(header.organization_id,header.shipment_receipt_id,
        item.line_source,item.receipt_line_id,item.source_movement_id);
    IF proof IS NULL OR header.snapshot::jsonb ? 'fx_return_basis'
       OR item.accounting_entry_id IS DISTINCT FROM header.anchor_entry_id
       OR proof->>'act_digest' IS DISTINCT FROM header.act_digest
       OR proof#>>'{inventory_dimensions,warehouse}' IS DISTINCT FROM item.warehouse
       OR proof#>>'{inventory_dimensions,sku}' IS DISTINCT FROM item.sku_code
       OR proof#>>'{inventory_dimensions,lot}' IS DISTINCT FROM item.original_lot
       OR (SELECT count(*) FROM jsonb_array_elements(claims) claim
           WHERE claim=jsonb_build_object('quality_line_id',item.quality_line_id,'origin',proof))<>1
       OR (SELECT sum(prior.quantity) FROM accounting.shipment_return_accounting_line prior
           JOIN accounting.shipment_return_accounting_receipt h ON h.id=prior.receipt_id
           WHERE h.shipment_receipt_id=header.shipment_receipt_id AND h.organization_id=header.organization_id
             AND h.anchor_entry_id<=header.anchor_entry_id
             AND prior.line_source=item.line_source AND prior.original_lot=item.original_lot
             AND prior.receipt_line_id=item.receipt_line_id AND prior.source_movement_id=item.source_movement_id)
               >(proof->>'shipped_quantity')::numeric THEN
      RAISE EXCEPTION 'Quantity return has no exact sealed acquisition and QC locator';
    END IF;

    -- No omitted active adjustment may be turned into a zero-valued return.
    FOR expense IN
      SELECT DISTINCT p.id AS package_id, rev.entry_id AS reversal_id
      FROM accounting.late_pool_package p
      JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=header.organization_id
      CROSS JOIN LATERAL jsonb_array_elements(p.calculation::jsonb->'pools') pool
      CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') move
      LEFT JOIN accounting.pool_expense_reversal rev ON rev.original_entry_id=e.id
        AND rev.organization_id=header.organization_id AND rev.entry_id<header.anchor_entry_id
        AND EXISTS (SELECT 1 FROM accounting.entry re WHERE re.id=rev.entry_id AND re.posting_date<=header.posting_date)
      WHERE p.organization_id=header.organization_id AND e.id<header.anchor_entry_id AND e.posting_date<=header.posting_date
        AND move->>'kind'='shipment_split' AND move->>'quantity_only'='true'
        AND (move->>'receipt_id')::integer=header.shipment_receipt_id
        AND move#>'{baseline,layers,0,inventory_dimensions}'=proof->'inventory_dimensions'
        AND jsonb_array_length(move->'destinations')>0
    LOOP
      IF expense.reversal_id IS NULL THEN
        RAISE EXCEPTION 'Quantity return still carries an active shipment expense';
      END IF;
      PERFORM accounting.verify_pool_expense_reversal(expense.reversal_id);
    END LOOP;
    verified_count := verified_count+1;
  END LOOP;
  IF claims IS NULL AND verified_count=0 THEN RETURN; END IF;
  IF jsonb_array_length(claims) IS DISTINCT FROM verified_count OR verified_count=0 THEN
    RAISE EXCEPTION 'Quantity return claims must cover each nonmonetary QC line once';
  END IF;
  IF (SELECT count(*) FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
      WHERE e.organization_id=header.organization_id AND (e.source=header.source OR starts_with(e.source,header.source||':part:'))
        AND l.quantity IS NOT NULL) <>
     (SELECT count(*) FROM accounting.shipment_return_accounting_line l
      WHERE l.receipt_id=receipt_key AND l.accounting_line_id IS NOT NULL) THEN
    RAISE EXCEPTION 'Quantity return cannot create an extra inventory journal line';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_line
                WHERE receipt_id=receipt_key AND accounting_line_id IS NOT NULL)
     AND EXISTS (SELECT 1 FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
                 WHERE e.organization_id=header.organization_id
                   AND (e.source=header.source OR starts_with(e.source,header.source||':part:'))
                   AND l.account_code ~ '^(41|90[.]4)([.]|$)') THEN
    RAISE EXCEPTION 'A wholly quantity-only return cannot create a cost journal line';
  END IF;
END
$verify$;
