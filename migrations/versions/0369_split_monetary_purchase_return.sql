CREATE FUNCTION accounting.monetary_purchase_return_slices(
  org integer, shipment_id integer, physical_source text, target_lot text
) RETURNS TABLE(receipt_line_id integer, source_movement_id integer, shipped_quantity numeric, original_byn numeric)
LANGUAGE sql STABLE AS $slices$
  WITH origin AS (
    SELECT physical.line, m.qty, m.cents
    FROM accounting.shipment_accounting_receipt s
    CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb#>'{act,snapshot,lines}') physical(line)
    CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c
    CROSS JOIN LATERAL (
      SELECT sum((row->>'quantity')::numeric) qty, sum((row->>'cost_byn')::numeric)*100 cents
      FROM jsonb_array_elements(s.snapshot::jsonb->'mapping') row
      WHERE row->>'line_source'=physical_source AND row->>'lot'=target_lot
      HAVING count(DISTINCT row->>'account')=1 AND min(row->>'account')=c->>'account'
    ) m
    WHERE s.id=shipment_id AND s.organization_id=org
      AND s.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
      AND s.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
      AND physical.line->>'source'=physical_source AND c->>'method'='fifo'
      AND c#>>'{inventory_dimensions,warehouse}'=physical.line->>'warehouse'
      AND c#>>'{inventory_dimensions,sku}'=physical.line->>'sku_code'
      AND c#>>'{inventory_dimensions,lot}'=target_lot
      AND jsonb_array_length(coalesce(c->'inventory_layers','[]'))=1
      AND m.qty>0 AND m.cents>0 AND m.cents=trunc(m.cents)
      AND m.qty=accounting.quantity_shipment_lot_line_quantity(physical.line,target_lot)
      AND accounting.wms_shipment_quantity_origin(org, (s.snapshot#>>'{act,act_id}')::integer,
        (c#>>'{inventory_layers,0,source_entry_id}')::integer, (c#>>'{inventory_layers,0,source_line_id}')::integer,
        (c->>'issue_quantity')::numeric)->>'act_digest'=s.act_digest
  ), shares AS (
    SELECT received.id, (part->>'source_movement_id')::integer movement, (part->>'qty')::numeric quantity,
           o.qty, o.cents, sum((part->>'qty')::numeric) OVER (ORDER BY n) through_qty, n
    FROM origin o
    CROSS JOIN LATERAL jsonb_array_elements(o.line->'origin_slices') WITH ORDINALITY parts(part,n)
    JOIN wms.receipt_line received ON received.id=(part->>'receipt_line_id')::integer AND received.batch_ref=target_lot
    WHERE (SELECT count(*) FROM origin)=1
  )
  SELECT id,movement,quantity,(div(cents*through_qty,qty)-div(cents*(through_qty-quantity),qty))/100
  FROM shares WHERE (SELECT count(*) FROM shares)>1 ORDER BY n
$slices$;

CREATE FUNCTION accounting.verify_monetary_purchase_return_slices(receipt_key integer)
RETURNS void LANGUAGE plpgsql STABLE AS $verify$
DECLARE r accounting.shipment_return_accounting_receipt; returned record; source record;
        previous_qty numeric; previous_cost numeric;
BEGIN
  SELECT * INTO STRICT r FROM accounting.shipment_return_accounting_receipt WHERE id=receipt_key;
  FOR returned IN
    SELECT l.*
    FROM accounting.shipment_return_accounting_line l
    JOIN accounting.shipment_accounting_receipt s ON s.id=r.shipment_receipt_id AND s.organization_id=r.organization_id
    WHERE l.receipt_id=r.id AND l.accounting_line_id IS NOT NULL
      AND s.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
      AND s.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
      AND EXISTS (
        SELECT 1 FROM jsonb_array_elements(s.snapshot::jsonb#>'{act,snapshot,lines}') physical
        CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c
        WHERE physical->>'source'=l.line_source AND c->>'method'='fifo' AND (c->>'issue_cost_byn')::numeric>0
          AND c#>>'{inventory_dimensions,lot}'=l.original_lot
          AND c#>>'{inventory_dimensions,sku}'=physical->>'sku_code'
          AND c#>>'{inventory_dimensions,warehouse}'=physical->>'warehouse'
          AND 1 < (
            SELECT count(*) FROM jsonb_array_elements(coalesce(physical->'origin_slices','[]')) slice
            JOIN wms.receipt_line incoming ON incoming.id=(slice->>'receipt_line_id')::integer
            WHERE incoming.batch_ref=l.original_lot
          )
      )
  LOOP
    SELECT p.* INTO source
    FROM accounting.monetary_purchase_return_slices(r.organization_id,r.shipment_receipt_id,
             returned.line_source,returned.original_lot) p
    WHERE p.receipt_line_id=returned.receipt_line_id AND p.source_movement_id=returned.source_movement_id;
    IF NOT FOUND OR source.original_byn<=0 OR returned.late_cogs_byn<>0 THEN
      RAISE EXCEPTION 'Monetary return has no exact originating receipt cost';
    END IF;
    SELECT coalesce(sum(l.quantity),0), coalesce(sum(l.original_cogs_byn),0)
    INTO previous_qty,previous_cost
    FROM accounting.shipment_return_accounting_receipt h
    JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
    WHERE h.organization_id=r.organization_id AND h.shipment_receipt_id=r.shipment_receipt_id
      AND h.anchor_entry_id<r.anchor_entry_id AND h.posting_date<=r.posting_date
      AND (l.line_source,l.original_lot,l.receipt_line_id,l.source_movement_id)=
          (returned.line_source,returned.original_lot,returned.receipt_line_id,returned.source_movement_id);
    IF previous_qty+returned.quantity>source.shipped_quantity
       OR previous_cost<>div(200*source.original_byn*previous_qty+source.shipped_quantity,2*source.shipped_quantity)/100
       OR returned.original_cogs_byn+previous_cost<>
          div(200*source.original_byn*(previous_qty+returned.quantity)+source.shipped_quantity,2*source.shipped_quantity)/100 THEN
      RAISE EXCEPTION 'Monetary return differs from its exact cumulative receipt share';
    END IF;
  END LOOP;
END $verify$;
