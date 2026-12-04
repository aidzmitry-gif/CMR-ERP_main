CREATE FUNCTION accounting.weighted_zero_slice_return_origin(
    org integer, shipment_id integer, physical_source text, wms_line integer, incoming_movement integer,
    returned_qty numeric, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql AS $origin$
DECLARE source record; proof jsonb; prior_qty numeric; latest date; valued_history boolean;
BEGIN
    IF returned_qty IS NULL OR returned_qty<=0 OR cutoff IS NULL THEN RETURN NULL; END IF;
    WITH candidates AS (
        SELECT shipment.act_digest,(shipment.snapshot#>>'{act,act_id}')::integer AS act_id,
            cost, incoming.batch_ref AS lot, share.shipped_quantity
        FROM accounting.shipment_accounting_receipt shipment
        JOIN wms.receipt_line incoming ON incoming.id=wms_line
        CROSS JOIN LATERAL jsonb_array_elements(shipment.snapshot::jsonb->'costs') cost
        CROSS JOIN LATERAL accounting.weighted_purchase_return_slices(
            org,shipment_id,physical_source,incoming.batch_ref) share
        WHERE shipment.id=shipment_id AND shipment.organization_id=org
          AND shipment.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
          AND shipment.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
          AND (before_entry IS NULL OR shipment.anchor_entry_id<before_entry)
          AND (shipment.command->>'posting_date')::date<=cutoff
          AND (shipment.snapshot#>>'{act,snapshot,operation_date}')::date<=cutoff
          AND share.receipt_line_id=wms_line AND share.source_movement_id=incoming_movement
          AND share.original_byn=0 AND share.shipped_quantity>0
          AND cost->>'method'='weighted_average'
          AND cost#>>'{inventory_dimensions,lot}'=incoming.batch_ref
          AND cost#>>'{inventory_dimensions,sku}'=incoming.sku_code
          AND EXISTS (
            SELECT 1 FROM jsonb_array_elements(shipment.snapshot::jsonb#>'{act,snapshot,lines}') physical
            WHERE physical->>'source'=physical_source
              AND physical->>'warehouse'=cost#>>'{inventory_dimensions,warehouse}'
              AND physical->>'sku_code'=incoming.sku_code
          )
    )
    SELECT * INTO source FROM candidates WHERE (SELECT count(*) FROM candidates)=1;
    IF NOT FOUND THEN RETURN NULL; END IF;

    proof := accounting.wms_shipment_quantity_origin(org,source.act_id,
        (source.cost#>>'{inventory_layers,0,source_entry_id}')::integer,
        (source.cost#>>'{inventory_layers,0,source_line_id}')::integer,
        (source.cost->>'issue_quantity')::numeric);
    IF proof IS NULL OR proof->>'act_digest' IS DISTINCT FROM source.act_digest
       OR proof->>'account' IS DISTINCT FROM source.cost->>'account'
       OR proof->'inventory_dimensions' IS DISTINCT FROM source.cost->'inventory_dimensions'
       OR accounting.weighted_freight_return_sources(org,shipment_id,physical_source,
           proof->>'account',proof->'inventory_dimensions',cutoff,before_entry,wms_line,incoming_movement)
           IS DISTINCT FROM '[]'::jsonb THEN
        RETURN NULL;
    END IF;

    SELECT coalesce(sum(item.quantity),0),max(receipt.posting_date),
        coalesce(bool_or(item.accounting_line_id IS NOT NULL OR item.original_cogs_byn<>0
                         OR item.late_cogs_byn<>0 OR item.restored_cost_byn<>0),false)
    INTO prior_qty,latest,valued_history
    FROM accounting.shipment_return_accounting_receipt receipt
    JOIN accounting.shipment_return_accounting_line item ON item.receipt_id=receipt.id
    WHERE receipt.organization_id=org AND receipt.shipment_receipt_id=shipment_id
      AND (before_entry IS NULL OR receipt.anchor_entry_id<before_entry)
      AND (item.line_source,item.original_lot,item.receipt_line_id,item.source_movement_id)=
          (physical_source,source.lot,wms_line,incoming_movement);
    IF latest>cutoff OR valued_history OR prior_qty+returned_qty>source.shipped_quantity THEN
        RETURN NULL;
    END IF;
    RETURN proof||jsonb_build_object(
        'kind','rounded_purchase_return','weighted_receipt_slice',true,
        'shipped_quantity',source.shipped_quantity::numeric(24,6)::text,'source_cost_byn','0.00',
        'previous_quantity',prior_qty::numeric(24,6)::text,'return_quantity',returned_qty::numeric(24,6)::text
    );
END
$origin$;
