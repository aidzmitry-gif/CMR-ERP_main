CREATE FUNCTION accounting.quantity_shipment_disposition(
    org integer, shipment_id integer, purchase_entry integer, purchase_line integer,
    through_date date, before_token integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $disposition$
DECLARE result jsonb; valid boolean; root_count bigint;
BEGIN
    WITH RECURSIVE root AS MATERIALIZED (
        SELECT s.id, s.anchor_entry_id AS token, e.posting_date AS on_date,
               (c->>'issue_quantity')::numeric AS quantity, c->'inventory_dimensions' AS dimensions,
               c->'quantity_origin' AS origin
        FROM accounting.shipment_accounting_receipt s
        JOIN accounting.entry e ON e.id=s.anchor_entry_id AND e.organization_id=s.organization_id
            AND e.operation='inventory_sale' AND e.source=s.source
        CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c
        WHERE s.organization_id=org AND s.id=shipment_id
            AND s.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
            AND s.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
            AND c->>'method'='fifo' AND (c->>'issue_cost_byn')::numeric=0
            AND (c#>>'{quantity_origin,entry_id}')::integer=purchase_entry
            AND (c#>>'{quantity_origin,line_id}')::integer=purchase_line
            AND purchase_entry<e.id AND e.posting_date<=through_date
            AND (before_token IS NULL OR e.id<before_token)
            AND c->'quantity_origin'=accounting.wms_shipment_quantity_origin(org,
                (s.snapshot#>>'{act,act_id}')::integer,purchase_entry,purchase_line,(c->>'issue_quantity')::numeric)
    ), stock AS MATERIALIZED (
        SELECT al.id, l.id AS return_line, q.registration_token AS token, a.admitted_on AS on_date,
               al.quantity, al.receipt_line_id, al.source_movement_id,
               jsonb_build_object('warehouse',al.warehouse,'sku',al.sku_code,'lot',al.internal_lot_id) AS dimensions
        FROM accounting.quantity_return_fifo_source q
        JOIN wms.shipment_return_stock_admission_line al ON al.id=q.admission_line_id
            AND al.organization_id=org AND al.accounting_line_id IS NULL
        JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id
            AND a.organization_id=al.organization_id AND a.status='admitted'
        JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=a.accounting_receipt_id
            AND l.quality_line_id=al.quality_line_id AND l.accounting_line_id IS NULL
        WHERE a.admitted_on<=through_date AND (before_token IS NULL OR q.registration_token<before_token)
            AND EXISTS (SELECT 1 FROM root r WHERE r.dimensions->>'warehouse'=al.warehouse
                                             AND r.dimensions->>'sku'=al.sku_code)
    ), resale AS MATERIALIZED (
        SELECT s.id, a.id AS stock_id, e.id AS token, e.posting_date AS on_date,
               (c->>'issue_quantity')::numeric AS quantity,
               c->'return_quantity_origin' AS origin, c->'inventory_dimensions' AS dimensions,
               (c#>>'{return_quantity_origin,registration_token}')::integer=a.token
                 AND (c#>>'{return_quantity_origin,receipt_line_id}')::integer=a.receipt_line_id
                 AND (c#>>'{return_quantity_origin,source_movement_id}')::integer=a.source_movement_id
                 AND c->'inventory_dimensions'=a.dimensions AND (c->>'issue_cost_byn')::numeric=0
                 AND c->>'method'='fifo' AS verified
        FROM accounting.shipment_accounting_receipt s
        JOIN accounting.entry e ON e.id=s.anchor_entry_id AND e.organization_id=s.organization_id
            AND e.source=s.source AND e.operation='inventory_sale'
        CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c
        JOIN stock a ON a.id=(c#>>'{return_quantity_origin,admission_line_id}')::integer
        WHERE s.organization_id=org AND e.posting_date<=through_date AND (before_token IS NULL OR e.id<before_token)
            AND c#>>'{return_quantity_origin,kind}'='quantity_customer_return'
            AND s.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
            AND s.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
    ), sales AS (
        SELECT id, 0 AS stock_id, origin, token, on_date, dimensions FROM root
        UNION ALL
        SELECT id, stock_id, origin, token, on_date, dimensions FROM resale
    ), returned AS MATERIALIZED (
        SELECT l.id, s.id AS sale_id, s.stock_id, r.anchor_entry_id AS token, r.posting_date AS on_date,
               l.quantity, jsonb_build_object('warehouse',l.warehouse,'sku',l.sku_code,'lot',l.internal_lot_id) AS dimensions,
               l.accounting_entry_id=r.anchor_entry_id AND l.accounting_line_id IS NULL AND l.restored_cost_byn=0
                   AND claim->'origin'=accounting.quantity_customer_return_origin(
                       org,s.id,l.line_source,l.receipt_line_id,l.source_movement_id) AS verified
        FROM sales s
        JOIN accounting.shipment_return_accounting_receipt r ON r.organization_id=org AND r.shipment_receipt_id=s.id
        JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=r.id
        CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'quantity_origins') claim
        WHERE r.posting_date<=through_date AND (before_token IS NULL OR r.anchor_entry_id<before_token)
            AND claim->'quality_line_id'=to_jsonb(l.quality_line_id)
            AND (claim->'origin') - ARRAY['shipped_quantity','act_digest','resale_entry_id']
                = s.origin - ARRAY['act_digest']
            AND l.warehouse=s.dimensions->>'warehouse' AND l.sku_code=s.dimensions->>'sku'
            AND l.original_lot=s.dimensions->>'lot'
    ), edges AS MATERIALIZED (
        SELECT 'sale' AS parent_kind, sale_id AS parent_id, stock_id AS parent_bucket, 'return' AS kind,
               id, 0 AS bucket, token, on_date, quantity, dimensions, verified FROM returned
        UNION ALL
        SELECT 'return', a.return_line, 0, 'stock', a.id, 0, a.token, a.on_date, a.quantity,
               a.dimensions, a.quantity=r.quantity AND a.dimensions=r.dimensions
        FROM stock a
        JOIN returned r ON r.id=a.return_line
        UNION ALL
        SELECT 'stock', stock_id, 0, 'sale', id, stock_id, token, on_date, quantity, dimensions, verified FROM resale
    ), walk(kind,id,bucket,parent_kind,parent_id,parent_bucket,token,on_date,quantity,dimensions,verified) AS (
        SELECT 'sale'::text, id, 0, NULL::text, NULL::integer, NULL::integer, token, on_date, quantity, dimensions, true
        FROM root
        UNION ALL
        SELECT e.kind,e.id,e.bucket,e.parent_kind,e.parent_id,e.parent_bucket,e.token,e.on_date,e.quantity,e.dimensions,
               (e.verified IS TRUE AND e.token>w.token AND e.on_date>=w.on_date AND e.quantity>0 AND e.quantity<=w.quantity
                    AND CASE WHEN e.kind='stock' THEN
                        accounting.read_quantity_return_fifo_source(org,e.id,through_date,before_token) IS NOT NULL
                    ELSE true END)
        FROM walk w
        JOIN edges e ON (e.parent_kind,e.parent_id,e.parent_bucket)=(w.kind,w.id,w.bucket)
        WHERE w.verified
    ), remaining AS (
        SELECT w.*, w.quantity-coalesce(c.quantity,0) AS remaining_quantity
        FROM walk w
        LEFT JOIN (
            SELECT parent_kind,parent_id,parent_bucket,sum(quantity) AS quantity
            FROM walk GROUP BY parent_kind,parent_id,parent_bucket
        ) c ON (c.parent_kind,c.parent_id,c.parent_bucket)=(w.kind,w.id,w.bucket)
    )
    SELECT jsonb_build_object('quantity',(SELECT quantity FROM root LIMIT 1),
               'sold_quantity',coalesce(sum(remaining_quantity) FILTER (WHERE kind='sale'),0),
               'stock_quantity',coalesce(sum(remaining_quantity) FILTER (WHERE kind='stock'),0),
               'pending_quantity',coalesce(sum(remaining_quantity) FILTER (WHERE kind='return'),0),
               'destinations',coalesce(jsonb_agg(jsonb_build_object(
                   'kind',kind,'id',id,'parent_id',parent_id,'stock_source',nullif(bucket,0),'quantity',remaining_quantity,
                   'token',token,'date',on_date,'dimensions',dimensions
               ) ORDER BY token,kind,id,bucket) FILTER (WHERE remaining_quantity>0),'[]'::jsonb)),
           bool_and(verified AND remaining_quantity>=0) AND count(*)=count(DISTINCT (kind,id,bucket))
                AND sum(remaining_quantity)=(SELECT quantity FROM root LIMIT 1),
           (SELECT count(*) FROM root)
    INTO result,valid,root_count
    FROM remaining;
    IF root_count=0 THEN RETURN NULL; END IF;
    IF root_count<>1 OR valid IS NOT TRUE THEN
        RAISE EXCEPTION 'Quantity shipment disposition does not conserve the registered FIFO source';
    END IF;
    RETURN result;
END $disposition$;
