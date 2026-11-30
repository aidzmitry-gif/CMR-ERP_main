CREATE FUNCTION accounting.quantity_inventory_report_events(
    org integer, through_date date, scope_account text, scope_warehouse text, scope_sku text
) RETURNS TABLE (
    posting_date date, registration_token integer, source_id integer, kind text,
    account text, title text, dimensions jsonb, side text, quantity numeric
) LANGUAGE sql STABLE AS $events$
    WITH codes AS (
        SELECT DISTINCT c.code
        FROM accounting.account c
        WHERE c.organization_id=org AND c.code ~ '^41([.]|$)' AND c.valid_from<=through_date
          AND (scope_account IS NULL OR c.code=scope_account)
    ), admissions AS MATERIALIZED (
        SELECT a.admitted_on, q.registration_token, al.id,
               claim.origin->>'account' AS account,
               jsonb_build_object('warehouse',al.warehouse,'sku',al.sku_code,'lot',al.internal_lot_id) AS dimensions,
               accounting.read_quantity_return_fifo_source(org,al.id,through_date,NULL) AS verified
        FROM accounting.quantity_return_fifo_source q
        JOIN wms.shipment_return_stock_admission_line al ON al.id=q.admission_line_id
        JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id AND a.organization_id=al.organization_id
        JOIN accounting.shipment_return_accounting_receipt ar
          ON ar.id=a.accounting_receipt_id AND ar.organization_id=a.organization_id
        CROSS JOIN LATERAL (
            SELECT item->'origin' AS origin
            FROM jsonb_array_elements(ar.snapshot::jsonb->'quantity_origins') item
            WHERE item->'quality_line_id'=to_jsonb(al.quality_line_id)
        ) claim
        WHERE a.organization_id=org AND a.admitted_on<=through_date
          AND (scope_account IS NULL OR claim.origin->>'account'=scope_account)
          AND (scope_warehouse IS NULL OR al.warehouse=scope_warehouse)
          AND (scope_sku IS NULL OR al.sku_code=scope_sku)
    ), events AS (
        SELECT q.posting_date, q.entry_id AS registration_token, q.origin_line_id AS source_id,
               'purchase_shipment'::text AS kind, code.code::text AS account, q.dimensions,
               'credit'::text AS side, q.quantity
        FROM codes code
        CROSS JOIN LATERAL accounting.wms_shipment_quantity_history(org,code.code) q
        WHERE q.posting_date<=through_date
          AND (scope_warehouse IS NULL OR q.dimensions->>'warehouse'=scope_warehouse)
          AND (scope_sku IS NULL OR q.dimensions->>'sku'=scope_sku)
        UNION ALL
        SELECT a.admitted_on, a.registration_token, a.id, 'return_admission', a.account, a.dimensions, 'debit',
               (a.verified->>'quantity')::numeric
        FROM admissions a
        UNION ALL
        SELECT h.posting_date, h.entry_id, a.id, 'return_shipment', a.account, a.dimensions, 'credit', h.quantity
        FROM admissions a
        CROSS JOIN LATERAL accounting.quantity_return_shipment_credit_history(org,a.id,NULL) h
        WHERE h.posting_date<=through_date
    )
    SELECT e.posting_date,e.registration_token,e.source_id,e.kind,e.account,c.title::text,e.dimensions,e.side,e.quantity
    FROM events e
    LEFT JOIN LATERAL (
        SELECT a.title FROM accounting.account a
        WHERE a.organization_id=org AND a.code=e.account AND a.valid_from<=e.posting_date
        ORDER BY a.valid_from DESC LIMIT 1
    ) c ON true
    ORDER BY e.posting_date,e.registration_token,e.source_id;
$events$;
