CREATE FUNCTION accounting.weighted_zero_return_events(
    target_org integer, target_account text, target_warehouse text, target_sku text,
    cutoff date, before_entry integer
) RETURNS TABLE (
    posting_date date, registration_token integer, source_id integer,
    dimensions jsonb, side text, quantity numeric
) LANGUAGE plpgsql STABLE AS $events$
DECLARE admission record; source_proof jsonb; resale record; resale_receipt record;
    events jsonb := '[]'::jsonb; admission_before integer;
BEGIN
    IF target_org<=0 OR nullif(target_account,'') IS NULL OR nullif(target_warehouse,'') IS NULL
       OR nullif(target_sku,'') IS NULL OR cutoff IS NULL THEN
        RETURN;
    END IF;

    IF EXISTS (
        SELECT 1
        FROM wms.shipment_return_stock_admission_line al
        JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id
          AND a.organization_id=al.organization_id AND a.status='admitted'
        JOIN accounting.shipment_return_accounting_receipt ar
          ON ar.id=a.accounting_receipt_id AND ar.organization_id=a.organization_id
        JOIN accounting.shipment_return_accounting_line arl ON arl.receipt_id=ar.id
          AND arl.quality_line_id=al.quality_line_id
        CROSS JOIN LATERAL jsonb_array_elements(ar.snapshot::jsonb->'quantity_origins') claim(value)
        LEFT JOIN accounting.quantity_return_fifo_source q ON q.admission_line_id=al.id
        WHERE a.organization_id=target_org AND a.admitted_on<=cutoff
          AND q.registration_token IS NULL
          AND al.accounting_line_id IS NULL AND arl.accounting_line_id IS NULL
          AND claim.value->'quality_line_id'=to_jsonb(al.quality_line_id)
          AND claim.value#>'{origin,weighted_receipt_slice}'='true'::jsonb
          AND claim.value#>>'{origin,account}'=target_account
          AND claim.value#>>'{origin,inventory_dimensions,warehouse}'=target_warehouse
          AND claim.value#>>'{origin,inventory_dimensions,sku}'=target_sku
          AND al.warehouse=target_warehouse AND al.sku_code=target_sku
    ) THEN
        RAISE EXCEPTION 'Weighted zero return admission is missing its FIFO registration token';
    END IF;

    FOR admission IN
        SELECT a.admitted_on,q.registration_token,al.id AS admission_line_id,al.quality_line_id,
               al.quantity,al.warehouse,al.sku_code,al.internal_lot_id,al.receipt_line_id,
               al.source_movement_id,ar.id AS accounting_receipt_id,
               ar.shipment_receipt_id,ar.anchor_entry_id AS return_anchor_entry_id,
               arl.line_source,claim.value->'origin' AS origin
        FROM accounting.quantity_return_fifo_source q
        JOIN wms.shipment_return_stock_admission_line al ON al.id=q.admission_line_id
        JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id
          AND a.organization_id=al.organization_id AND a.status='admitted'
        JOIN accounting.shipment_return_accounting_receipt ar
          ON ar.id=a.accounting_receipt_id AND ar.organization_id=a.organization_id
        JOIN accounting.shipment_return_accounting_line arl ON arl.receipt_id=ar.id
          AND arl.quality_line_id=al.quality_line_id
        CROSS JOIN LATERAL jsonb_array_elements(ar.snapshot::jsonb->'quantity_origins') claim(value)
        WHERE a.organization_id=target_org AND a.admitted_on<=cutoff
          AND (before_entry IS NULL OR q.registration_token<before_entry)
          AND q.registration_token>ar.anchor_entry_id
          AND al.accounting_line_id IS NULL AND arl.accounting_line_id IS NULL
          AND arl.quantity=al.quantity AND arl.original_cogs_byn=0
          AND arl.late_cogs_byn=0 AND arl.restored_cost_byn=0
          AND arl.internal_lot_id=al.internal_lot_id
          AND al.internal_lot_id='return:'||al.quality_line_id::text
          AND claim.value->'quality_line_id'=to_jsonb(al.quality_line_id)
          AND claim.value#>'{origin,weighted_receipt_slice}'='true'::jsonb
          AND claim.value#>>'{origin,account}'=target_account
          AND claim.value#>>'{origin,inventory_dimensions,warehouse}'=target_warehouse
          AND claim.value#>>'{origin,inventory_dimensions,sku}'=target_sku
          AND al.warehouse=target_warehouse AND al.sku_code=target_sku
        ORDER BY a.admitted_on,q.registration_token,al.id
    LOOP
        PERFORM accounting.verify_quantity_return_package(admission.accounting_receipt_id);
        IF admission.registration_token=2147483647 THEN
            RAISE EXCEPTION 'Weighted return admission token cannot be bounded';
        END IF;
        admission_before := admission.registration_token+1;
        source_proof := accounting.read_quantity_return_fifo_source(
            target_org,admission.admission_line_id,admission.admitted_on,admission_before);
        IF source_proof IS NULL
           OR source_proof->>'admission_line_id' IS DISTINCT FROM admission.admission_line_id::text
           OR source_proof->>'registration_token' IS DISTINCT FROM admission.registration_token::text
           OR source_proof->>'account' IS DISTINCT FROM target_account
           OR (source_proof->>'quantity')::numeric IS DISTINCT FROM admission.quantity
           OR source_proof#>>'{inventory_dimensions,warehouse}' IS DISTINCT FROM target_warehouse
           OR source_proof#>>'{inventory_dimensions,sku}' IS DISTINCT FROM target_sku
           OR source_proof#>>'{inventory_dimensions,lot}' IS DISTINCT FROM admission.internal_lot_id THEN
            RAISE EXCEPTION 'Weighted return admission has no exact bounded quantity proof';
        END IF;

        -- Recheck only history available at the physical admission boundary. Any
        -- correction before admission must leave this exact receipt slice unvalued.
        IF accounting.weighted_freight_return_sources(target_org,admission.shipment_receipt_id,
              admission.line_source,target_account,admission.origin->'inventory_dimensions',
              admission.admitted_on,admission_before,admission.receipt_line_id,admission.source_movement_id)
                 IS DISTINCT FROM '[]'::jsonb
           OR accounting.weighted_reversal_return_sources(target_org,admission.shipment_receipt_id,
              admission.line_source,target_account,admission.origin->'inventory_dimensions',
              admission.admitted_on,admission_before,admission.receipt_line_id,admission.source_movement_id)
                 IS DISTINCT FROM '[]'::jsonb THEN
            RAISE EXCEPTION 'Weighted return slice received cost before its physical admission';
        END IF;

        events := events||jsonb_build_array(jsonb_build_object(
            'posting_date',admission.admitted_on,'registration_token',admission.registration_token,
            'source_id',admission.admission_line_id,
            'dimensions',jsonb_build_object('warehouse',target_warehouse,'sku',target_sku,
                                            'lot',admission.internal_lot_id),
            'side','debit','quantity',admission.quantity));

        FOR resale IN
            SELECT h.entry_id,h.posting_date,h.quantity,h.act_id,h.act_digest
            FROM accounting.quantity_return_shipment_credit_history(
                target_org,admission.admission_line_id,before_entry) h
            WHERE h.entry_id>admission.registration_token
              AND h.posting_date>=admission.admitted_on AND h.posting_date<=cutoff
            ORDER BY h.posting_date,h.entry_id
        LOOP
            SELECT sale.id AS receipt_id,cost.value AS cost,
                coalesce((
                    SELECT sum((mapping.value->>'cost_byn')::numeric)
                    FROM jsonb_array_elements(sale.snapshot::jsonb->'mapping') mapping(value)
                    JOIN wms.physical_shipment_line physical ON physical.act_id=resale.act_id
                      AND physical.source=mapping.value->>'line_source'
                    WHERE mapping.value->>'account'=target_account
                      AND mapping.value->>'lot'=admission.internal_lot_id
                      AND physical.warehouse=target_warehouse AND physical.sku_code=target_sku
                ),0) AS mapped_cost
            INTO STRICT resale_receipt
            FROM accounting.shipment_accounting_receipt sale
            JOIN accounting.entry anchor ON anchor.id=sale.anchor_entry_id
              AND anchor.organization_id=sale.organization_id AND anchor.source=sale.source
              AND anchor.operation='inventory_sale' AND anchor.posting_date=resale.posting_date
            JOIN accounting.source_control control ON control.organization_id=sale.organization_id
              AND control.source=sale.source AND control.version=1 AND control.entry_id=anchor.id
            CROSS JOIN LATERAL jsonb_array_elements(sale.snapshot::jsonb->'costs') cost(value)
            WHERE sale.organization_id=target_org AND sale.anchor_entry_id=resale.entry_id
              AND sale.act_digest=resale.act_digest
              AND cost.value#>>'{return_quantity_origin,kind}'='quantity_customer_return'
              AND (cost.value#>>'{return_quantity_origin,admission_line_id}')::integer=admission.admission_line_id
              AND (cost.value#>>'{return_quantity_origin,registration_token}')::integer=admission.registration_token
              AND cost.value->>'method'='fifo' AND (cost.value->>'issue_cost_byn')::numeric=0
              AND (cost.value->>'issue_quantity')::numeric=resale.quantity
              AND cost.value->'inventory_dimensions'=source_proof->'inventory_dimensions';

            PERFORM accounting.validate_quantity_return_shipment_bucket(
                resale_receipt.receipt_id,resale_receipt.cost,resale.quantity,resale_receipt.mapped_cost,'fifo');
            IF EXISTS (
                SELECT 1 FROM accounting.line l
                JOIN accounting.entry e ON e.id=l.entry_id
                JOIN accounting.shipment_accounting_receipt sale ON sale.organization_id=e.organization_id
                  AND (e.source=sale.source OR starts_with(e.source,sale.source||':part:'))
                WHERE e.organization_id=target_org AND sale.anchor_entry_id=resale.entry_id
                  AND l.account_code=target_account AND l.dimensions->>'warehouse'=target_warehouse
                  AND l.dimensions->>'sku'=target_sku
                  AND l.dimensions->>'lot'=admission.internal_lot_id
            ) THEN
                RAISE EXCEPTION 'Zero-cost return resale unexpectedly has an inventory ledger line';
            END IF;
            events := events||jsonb_build_array(jsonb_build_object(
                'posting_date',resale.posting_date,'registration_token',resale.entry_id,
                'source_id',admission.admission_line_id,
                'dimensions',jsonb_build_object('warehouse',target_warehouse,'sku',target_sku,
                                                'lot',admission.internal_lot_id),
                'side','credit','quantity',resale.quantity));
        END LOOP;
    END LOOP;

    RETURN QUERY
    SELECT (item.value->>'posting_date')::date,(item.value->>'registration_token')::integer,
           (item.value->>'source_id')::integer,item.value->'dimensions',item.value->>'side',
           (item.value->>'quantity')::numeric
    FROM jsonb_array_elements(events) item(value)
    ORDER BY (item.value->>'posting_date')::date,(item.value->>'registration_token')::integer,
             (item.value->>'source_id')::integer,item.value->>'side';
END
$events$;
