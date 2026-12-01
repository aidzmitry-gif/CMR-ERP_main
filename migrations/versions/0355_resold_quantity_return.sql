CREATE FUNCTION accounting.quantity_customer_return_origin(
    org integer, shipment_id integer, physical_source text, wms_line integer, incoming_movement integer
) RETURNS jsonb LANGUAGE sql STABLE AS $origin$
    WITH resale AS (
        -- The committed 0353 cost has already been independently verified.
        -- Rebind that exact physical slice and the immutable parent registration,
        -- without replaying valuation of every former sale and return in the chain.
        SELECT c->'return_quantity_origin'||jsonb_build_object(
          'shipped_quantity', (slice.quantity::numeric(14,2))::text,
          'act_digest', shipment.act_digest, 'resale_entry_id', shipment.anchor_entry_id
        ) AS proof
        FROM accounting.shipment_accounting_receipt shipment
        JOIN accounting.entry e ON e.id=shipment.anchor_entry_id AND e.organization_id=shipment.organization_id
          AND e.operation='inventory_sale' AND e.source=shipment.source
        JOIN wms.physical_shipment_act act ON act.id=(shipment.snapshot#>>'{act,act_id}')::integer
          AND act.organization_id=shipment.organization_id AND act.digest=shipment.act_digest
          AND shipment.source='wms:physical-shipment:'||act.organization_id||':'||act.source_key
        CROSS JOIN LATERAL jsonb_array_elements(shipment.snapshot::jsonb->'costs') c
        JOIN accounting.quantity_return_fifo_source q
          ON q.admission_line_id=(c#>>'{return_quantity_origin,admission_line_id}')::integer
          AND q.registration_token=(c#>>'{return_quantity_origin,registration_token}')::integer
        JOIN wms.shipment_return_stock_admission_line al ON al.id=q.admission_line_id
          AND al.organization_id=shipment.organization_id AND al.accounting_line_id IS NULL
        JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id
          AND a.organization_id=al.organization_id AND a.status='admitted' AND a.admitted_on<=act.operation_date
        JOIN accounting.shipment_return_accounting_receipt ar
          ON ar.id=a.accounting_receipt_id AND ar.organization_id=a.organization_id
          AND ar.anchor_entry_id=(c#>>'{return_quantity_origin,return_anchor_entry_id}')::integer
        JOIN accounting.shipment_accounting_receipt earlier
          ON earlier.id=ar.shipment_receipt_id AND earlier.organization_id=ar.organization_id
        JOIN accounting.shipment_return_accounting_line arl
          ON arl.receipt_id=ar.id AND arl.quality_line_id=al.quality_line_id
          AND arl.accounting_line_id IS NULL AND arl.restored_cost_byn=0
        CROSS JOIN LATERAL accounting.quantity_return_act_slices(org,act.id,c->'return_quantity_origin') slice
        WHERE shipment.id=shipment_id AND shipment.organization_id=org
          AND shipment.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
          AND shipment.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
          AND c#>>'{return_quantity_origin,kind}'='quantity_customer_return'
          AND c->>'method'='fifo' AND (c->>'issue_cost_byn')::numeric=0
          AND earlier.anchor_entry_id<ar.anchor_entry_id
          AND ar.anchor_entry_id<q.registration_token AND q.registration_token<shipment.anchor_entry_id
          AND al.receipt_line_id=wms_line AND al.source_movement_id=incoming_movement
          AND al.receipt_line_id=(c#>>'{return_quantity_origin,receipt_line_id}')::integer
          AND al.source_movement_id=(c#>>'{return_quantity_origin,source_movement_id}')::integer
          AND a.id=(c#>>'{return_quantity_origin,admission_id}')::integer
          AND ar.id=(c#>>'{return_quantity_origin,accounting_receipt_id}')::integer
          AND al.quality_line_id=(c#>>'{return_quantity_origin,quality_line_id}')::integer
          AND al.quantity=arl.quantity AND al.internal_lot_id=arl.internal_lot_id
          AND c->'inventory_dimensions'=jsonb_build_object(
            'warehouse',al.warehouse,'sku',al.sku_code,'lot',al.internal_lot_id)
          AND slice.line_source=physical_source AND slice.exact_origin AND slice.quantity>0
          AND (SELECT sum((m->>'quantity')::numeric) FROM jsonb_array_elements(shipment.snapshot::jsonb->'mapping') m
               WHERE m->>'line_source'=physical_source AND m->>'account'=c->>'account'
                 AND m->>'lot'=al.internal_lot_id AND (m->>'cost_byn')::numeric=0)=slice.quantity
    ), candidates AS (
        SELECT accounting.quantity_customer_return_purchase_origin(org,shipment_id,physical_source,wms_line,incoming_movement)
            AS proof
        UNION ALL
        SELECT proof FROM resale
    )
    SELECT proof FROM candidates WHERE proof IS NOT NULL
      AND (SELECT count(*) FROM candidates WHERE proof IS NOT NULL)=1;
$origin$;
