CREATE FUNCTION accounting.monetary_freight_reversal_supported(calculation jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $supported$
  SELECT calculation @? '$.destinations[*].monetary_admission_line_id'
    AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(calculation->'destinations') d
                    WHERE d->>'kind' NOT IN ('inventory','shipment_split','entry'));
$supported$;

CREATE FUNCTION accounting.monetary_freight_reversal_lines(
    org integer, package_key integer, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql AS $basis$
DECLARE p accounting.late_pool_package; expense accounting.entry; destination jsonb; origin jsonb; result jsonb;
BEGIN
  SELECT * INTO STRICT p FROM accounting.late_pool_package WHERE id=package_key AND organization_id=org;
  SELECT * INTO STRICT expense FROM accounting.entry WHERE id=p.late_entry_id AND organization_id=org;
  IF accounting.monetary_freight_reversal_supported(p.calculation) IS NOT TRUE
     OR cutoff<expense.posting_date OR (before_entry IS NOT NULL AND before_entry<=expense.id)
     OR p.calculation#>>'{document,expense_scope}' IS DISTINCT FROM 'itemized_inventory'
     OR p.calculation#>>'{document,currency}' IS DISTINCT FROM 'BYN'
     OR p.calculation->>'inventory_method' IS DISTINCT FROM 'fifo'
     OR EXISTS (SELECT 1 FROM accounting.late_pool_output_cost_link link WHERE link.package_id=p.id) THEN
    RAISE EXCEPTION 'Monetary freight reversal requires its confirmed FIFO source';
  END IF;
  PERFORM accounting.verify_late_pool_package(p.id);
  IF EXISTS (
      SELECT 1 FROM accounting.late_pool_package later
      JOIN accounting.entry booked ON booked.id=later.late_entry_id AND booked.organization_id=org
      WHERE later.organization_id=org AND booked.id>expense.id
        AND (before_entry IS NULL OR booked.id<before_entry)
        AND EXISTS (
          SELECT 1 FROM jsonb_array_elements(p.calculation->'source_apportionment') a
          JOIN jsonb_array_elements(later.calculation->'source_apportionment') b
            ON a->'source_entry_id'=b->'source_entry_id' AND a->'source_line_id'=b->'source_line_id'
        ) AND NOT EXISTS (
          SELECT 1 FROM accounting.pool_expense_reversal rev
          JOIN accounting.entry reversed ON reversed.id=rev.entry_id AND reversed.organization_id=org
          WHERE rev.original_entry_id=booked.id AND rev.organization_id=org AND reversed.posting_date<=cutoff
            AND (before_entry IS NULL OR reversed.id<before_entry)
        )
  ) THEN
    RAISE EXCEPTION 'Reverse the last active monetary freight first';
  END IF;
  IF EXISTS (
      SELECT 1 FROM jsonb_array_elements(p.calculation->'destinations') d
      JOIN accounting.line l ON l.account_code=d->>'account' AND l.quantity IS NOT NULL
        AND l.dimensions->>'warehouse'=d#>>'{dimensions,warehouse}' AND l.dimensions->>'sku'=d#>>'{dimensions,sku}'
        AND l.dimensions->>'lot'=d#>>'{dimensions,lot}'
      JOIN accounting.entry booked ON booked.id=l.entry_id AND booked.organization_id=org
      WHERE d->>'kind'='inventory' AND booked.id>expense.id AND (before_entry IS NULL OR booked.id<before_entry)
  ) OR EXISTS (
      SELECT 1 FROM jsonb_array_elements(p.calculation->'destinations') d
      LEFT JOIN accounting.entry page ON d->>'kind'='entry' AND page.id=(d->>'identity')::integer
        AND page.organization_id=org AND page.operation='inventory_sale'
      JOIN accounting.shipment_accounting_receipt sale ON sale.organization_id=org AND
        (d->>'kind'='shipment_split' AND sale.id=(d->>'identity')::integer
         OR page.source= sale.source OR starts_with(page.source,sale.source||':part:'))
      JOIN accounting.shipment_return_accounting_receipt returned
        ON returned.organization_id=org AND returned.shipment_receipt_id=sale.id
      JOIN accounting.shipment_return_accounting_line portion ON portion.receipt_id=returned.id
      WHERE returned.anchor_entry_id>expense.id AND (before_entry IS NULL OR returned.anchor_entry_id<before_entry)
        AND (d->>'kind'='shipment_split' AND portion.original_lot=d#>>'{inventory_dimensions,lot}'
            AND portion.warehouse=d#>>'{inventory_dimensions,warehouse}'
            AND portion.sku_code=d#>>'{inventory_dimensions,sku}'
          OR page.id IS NOT NULL AND EXISTS (
            SELECT 1 FROM jsonb_array_elements(p.calculation->'pools') pool
            CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') movement
            CROSS JOIN LATERAL jsonb_array_elements(movement#>'{baseline,layers}') layer
            WHERE movement->>'kind'='entry' AND movement->'entry_id'=d->'identity'
              AND portion.original_lot=layer#>>'{inventory_dimensions,lot}'
              AND portion.warehouse=layer#>>'{inventory_dimensions,warehouse}'
              AND portion.sku_code=layer#>>'{inventory_dimensions,sku}'
          ))
  ) OR EXISTS (
      SELECT 1 FROM jsonb_array_elements(p.calculation->'destinations') d
      JOIN wms.physical_shipment_line physical ON physical.warehouse=d#>>'{dimensions,warehouse}'
        AND physical.sku_code=d#>>'{dimensions,sku}'
      JOIN wms.physical_shipment_act act ON act.id=physical.act_id AND act.organization_id=org
      CROSS JOIN LATERAL jsonb_array_elements(act.snapshot::jsonb->'lines') snapshot_line
      LEFT JOIN accounting.shipment_accounting_receipt booked ON booked.organization_id=org
        AND booked.source='wms:physical-shipment:'||org||':'||act.source_key
      WHERE d->>'kind'='inventory' AND NOT (d ? 'monetary_admission_line_id')
        AND snapshot_line->>'source'=physical.source
        AND (booked.anchor_entry_id IS NULL AND before_entry IS NULL
             OR booked.anchor_entry_id>expense.id AND (before_entry IS NULL OR booked.anchor_entry_id<before_entry))
        AND (NOT (snapshot_line ? 'origin_slices') OR EXISTS (
          SELECT 1 FROM jsonb_array_elements(snapshot_line->'origin_slices') slice
          JOIN wms.stock_movement incoming ON incoming.id=(slice->>'source_movement_id')::integer
            AND incoming.organization_id=org AND incoming.warehouse=physical.warehouse
            AND incoming.sku_code=physical.sku_code AND incoming.batch_ref=d#>>'{dimensions,lot}'
        ))
  ) THEN
    RAISE EXCEPTION 'Later stock movement needs a new monetary freight reversal allocation';
  END IF;
  FOR destination IN SELECT value FROM jsonb_array_elements(p.calculation->'destinations')
                     WHERE value ? 'monetary_admission_line_id'
  LOOP
    origin := accounting.unconsumed_monetary_freight_stock(
        org,(destination->>'monetary_admission_line_id')::integer,
        CASE WHEN before_entry IS NULL THEN 'infinity'::date ELSE cutoff END,before_entry);
    IF (origin->'entry_id'=destination->'source_entry_id' AND origin->'line_id'=destination->'source_line_id'
        AND origin->'inventory_dimensions'=destination->'dimensions'
        AND origin->'account_code'=destination->'account') IS NOT TRUE THEN
      RAISE EXCEPTION 'Monetary freight reversal requires its exact returned stock line';
    END IF;
  END LOOP;
  -- Original line order is part of the authenticated package. Preserve it in
  -- the reversal and keep the inventory link pointing at its acquisition debit.
  SELECT jsonb_agg(jsonb_build_object(
      'kind',CASE WHEN link.value_line_id IS NOT NULL THEN 'inventory'
                  WHEN l.account_code ~ '^18([.]|$)' THEN 'vat'
                  WHEN l.dimensions::jsonb ? 'expense_source_line' THEN 'period'
                  WHEN l.account_code ~ '^90[.]4([.]|$)' THEN 'sold' ELSE 'period' END,
      'source_entry_id',coalesce(link.acquisition_entry_id,l.entry_id),
      'source_line_id',coalesce(link.acquisition_line_id,l.id),
      'account',l.account_code,'dimensions',l.dimensions,
      'side',CASE l.side WHEN 'debit' THEN 'credit' ELSE 'debit' END,
      'amount_byn',l.amount::numeric(20,2)::text
  ) ORDER BY l.id) INTO result
  FROM accounting.line l
  LEFT JOIN accounting.late_pool_inventory_value_link link ON link.package_id=p.id AND link.value_line_id=l.id
  WHERE l.entry_id=expense.id AND l.id<>(SELECT max(id) FROM accounting.line WHERE entry_id=expense.id);
  IF result IS NULL THEN RAISE EXCEPTION 'Monetary freight has no verified value lines'; END IF;
  RETURN result;
END $basis$;

CREATE FUNCTION accounting.verify_current_monetary_freight_reversal()
RETURNS trigger LANGUAGE plpgsql AS $guard$
DECLARE p accounting.late_pool_package; booked_on date;
BEGIN
  SELECT * INTO p FROM accounting.late_pool_package
  WHERE late_entry_id=NEW.original_entry_id AND organization_id=NEW.organization_id;
  IF accounting.monetary_freight_reversal_supported(p.calculation) THEN
    SELECT posting_date INTO STRICT booked_on FROM accounting.entry WHERE id=NEW.entry_id;
    PERFORM accounting.monetary_freight_reversal_lines(NEW.organization_id,p.id,booked_on,NULL);
  END IF;
  RETURN NULL;
END $guard$;

CREATE CONSTRAINT TRIGGER verify_current_monetary_freight_reversal
AFTER INSERT ON accounting.pool_expense_reversal DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION accounting.verify_current_monetary_freight_reversal();
