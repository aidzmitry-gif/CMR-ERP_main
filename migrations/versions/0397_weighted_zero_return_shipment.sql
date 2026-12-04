CREATE FUNCTION accounting.verified_weighted_zero_return_credit_lines(
    target_org integer, target_admission_line integer, cutoff date, before_entry integer
) RETURNS TABLE (
    entry_id integer, line_id integer, admission_line_id integer, anchor_entry_id integer,
    posting_date date, account text, dimensions jsonb, side text, quantity numeric, signed_quantity numeric
) LANGUAGE plpgsql STABLE AS $credits$
DECLARE basis record; sale record; credit record; physical_origin jsonb; matching integer;
        source_quantity numeric; source_cost numeric;
BEGIN
    IF target_org<=0 OR target_admission_line<=0 OR cutoff IS NULL
       OR (before_entry IS NOT NULL AND before_entry<=0) THEN
        RETURN;
    END IF;

    SELECT a.admitted_on,q.registration_token,al.id AS admission_line_id,al.quality_line_id,
           al.quantity,al.warehouse,al.sku_code,al.internal_lot_id,al.receipt_line_id,
           al.source_movement_id,ar.id AS accounting_receipt_id,ar.anchor_entry_id AS return_anchor_entry_id,
           ar.shipment_receipt_id,arl.line_source,arl.original_lot,
           arl.receipt_line_id AS origin_receipt_line_id,
           arl.source_movement_id AS origin_source_movement_id,
           claim.value->'origin' AS origin,claim.value#>>'{origin,account}' AS account
      INTO basis
    FROM accounting.quantity_return_fifo_source q
    JOIN wms.shipment_return_stock_admission_line al ON al.id=q.admission_line_id
    JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id
      AND a.organization_id=al.organization_id AND a.status='admitted'
    JOIN accounting.shipment_return_accounting_receipt ar
      ON ar.id=a.accounting_receipt_id AND ar.organization_id=a.organization_id
    JOIN accounting.shipment_return_accounting_line arl ON arl.receipt_id=ar.id
      AND arl.quality_line_id=al.quality_line_id
    CROSS JOIN LATERAL jsonb_array_elements(ar.snapshot::jsonb->'quantity_origins') claim(value)
    WHERE a.organization_id=target_org AND al.id=target_admission_line
      AND a.admitted_on<=cutoff AND (before_entry IS NULL OR q.registration_token<before_entry)
      AND q.registration_token>ar.anchor_entry_id AND ar.posting_date<=a.admitted_on
      AND al.accounting_line_id IS NULL AND arl.accounting_line_id IS NULL
      AND arl.accounting_entry_id=ar.anchor_entry_id
      AND arl.quantity=al.quantity AND arl.original_cogs_byn=0 AND arl.late_cogs_byn=0
      AND arl.restored_cost_byn=0 AND arl.internal_lot_id=al.internal_lot_id
      AND arl.warehouse=al.warehouse AND arl.sku_code=al.sku_code
      AND al.internal_lot_id='return:'||al.quality_line_id::text
      AND claim.value->'quality_line_id'=to_jsonb(al.quality_line_id)
      AND claim.value#>>'{origin,kind}'='rounded_purchase_return'
      AND claim.value#>'{origin,weighted_receipt_slice}'='true'::jsonb
      AND claim.value#>>'{origin,source_cost_byn}'='0.00'
      AND claim.value#>>'{origin,account}' ~ '^41([.]|$)'
      AND claim.value#>>'{origin,inventory_dimensions,warehouse}'=al.warehouse
      AND claim.value#>>'{origin,inventory_dimensions,sku}'=al.sku_code
      AND claim.value#>>'{origin,inventory_dimensions,lot}'=arl.original_lot
      AND (SELECT count(*) FROM jsonb_array_elements(ar.snapshot::jsonb->'quantity_origins') unique_claim(value)
           WHERE unique_claim.value->'quality_line_id'=to_jsonb(al.quality_line_id))=1;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    IF basis.registration_token=2147483647 THEN
        RAISE EXCEPTION 'Weighted zero-return report token cannot be bounded';
    END IF;
    PERFORM accounting.verify_quantity_return_package(basis.accounting_receipt_id);
    physical_origin := accounting.read_quantity_return_fifo_source(
        target_org,basis.admission_line_id,basis.admitted_on,basis.registration_token+1);
    IF physical_origin IS NULL
       OR physical_origin->>'admission_line_id' IS DISTINCT FROM basis.admission_line_id::text
       OR physical_origin->>'registration_token' IS DISTINCT FROM basis.registration_token::text
       OR physical_origin->>'account' IS DISTINCT FROM basis.account
       OR (physical_origin->>'quantity')::numeric IS DISTINCT FROM basis.quantity
       OR physical_origin->'inventory_dimensions' IS DISTINCT FROM jsonb_build_object(
          'warehouse',basis.warehouse,'sku',basis.sku_code,'lot',basis.internal_lot_id) THEN
        RAISE EXCEPTION 'Weighted zero-return report has no exact bounded admission proof';
    END IF;

    FOR sale IN
        SELECT DISTINCT receipt.id AS receipt_id,receipt.anchor_entry_id,e.posting_date,
               (receipt.snapshot#>>'{act,act_id}')::integer AS act_id,
               cost.value AS cost,layer.value AS layer
        FROM accounting.shipment_accounting_receipt receipt
        JOIN accounting.entry e ON e.id=receipt.anchor_entry_id AND e.organization_id=receipt.organization_id
          AND e.source=receipt.source AND e.operation='inventory_sale'
        JOIN accounting.source_control control ON control.organization_id=receipt.organization_id
          AND control.source=receipt.source AND control.version=e.source_version AND control.entry_id=e.id
        JOIN wms.physical_shipment_act act ON act.id=(receipt.snapshot#>>'{act,act_id}')::integer
          AND act.organization_id=target_org AND act.digest=receipt.act_digest
          AND receipt.source='wms:physical-shipment:'||target_org||':'||act.source_key
        CROSS JOIN LATERAL jsonb_array_elements(receipt.snapshot::jsonb->'costs') cost(value)
        CROSS JOIN LATERAL jsonb_array_elements(cost.value->'inventory_layers') layer(value)
        WHERE receipt.organization_id=target_org AND receipt.anchor_entry_id>basis.registration_token
          AND e.posting_date>=basis.admitted_on AND e.posting_date<=cutoff
          AND act.operation_date>=basis.admitted_on
          AND (receipt.command->>'posting_date')::date=e.posting_date
          AND (before_entry IS NULL OR receipt.anchor_entry_id<before_entry)
          AND cost.value->>'method'='weighted_average' AND cost.value->>'account'=basis.account
          AND cost.value->'inventory_dimensions'=physical_origin->'inventory_dimensions'
          AND layer.value->>'origin_kind'='weighted_zero_return'
          AND layer.value->>'return_admission_line_id'=basis.admission_line_id::text
          AND layer.value->>'registration_token'=basis.registration_token::text
          AND layer.value->>'posting_date'=basis.admitted_on::text
    LOOP
        SELECT count(*) INTO matching
        FROM accounting.shipment_accounting_receipt receipt
        CROSS JOIN LATERAL jsonb_array_elements(receipt.snapshot::jsonb->'costs') cost(value)
        CROSS JOIN LATERAL jsonb_array_elements(cost.value->'inventory_layers') layer(value)
        WHERE receipt.id=sale.receipt_id AND cost.value->>'method'='weighted_average'
          AND cost.value->>'account'=basis.account
          AND cost.value->'inventory_dimensions'=physical_origin->'inventory_dimensions'
          AND layer.value->>'origin_kind'='weighted_zero_return'
          AND layer.value->>'return_admission_line_id'=basis.admission_line_id::text;
        IF matching<>1 THEN
            RAISE EXCEPTION 'Weighted zero-return report receipt has an ambiguous tagged source';
        END IF;
        SELECT l.id AS line_id,l.entry_id,l.account_code,l.dimensions::jsonb AS dimensions,
               l.side,l.quantity,l.amount,l.category,l.cash,l.currency
          INTO credit
        FROM accounting.line l
        WHERE l.entry_id=sale.anchor_entry_id AND l.account_code=basis.account
          AND l.dimensions::jsonb=physical_origin->'inventory_dimensions'
          AND l.side='credit' AND l.quantity>0 AND l.amount>0
          AND l.category='asset' AND NOT l.cash AND l.currency='BYN';
        IF NOT FOUND OR (SELECT count(*) FROM accounting.line l
              WHERE l.entry_id=sale.anchor_entry_id AND l.account_code=basis.account
                AND l.dimensions::jsonb=physical_origin->'inventory_dimensions' AND l.quantity IS NOT NULL)<>1 THEN
            RAISE EXCEPTION 'Weighted zero-return report is missing its exact positive 41 credit line';
        END IF;
        IF (sale.cost->>'issue_quantity')::numeric IS DISTINCT FROM credit.quantity
           OR (sale.cost->>'issue_cost_byn')::numeric IS DISTINCT FROM credit.amount
           OR (sale.layer->>'quantity')::numeric IS DISTINCT FROM credit.quantity
           OR (sale.layer->>'amount_byn')::numeric IS DISTINCT FROM credit.amount
           OR sale.layer->>'registration_token' IS DISTINCT FROM basis.registration_token::text
           OR sale.layer->>'posting_date' IS DISTINCT FROM basis.admitted_on::text
           OR sale.layer->'source_entry_id' IS DISTINCT FROM 'null'::jsonb
           OR sale.layer->'source_line_id' IS DISTINCT FROM 'null'::jsonb
           OR sale.cost#>>'{acquisition,kind}' IS DISTINCT FROM 'customer_return'
           OR sale.cost#>>'{acquisition,admission_id}'<>(SELECT a.id::text FROM wms.shipment_return_stock_admission a
               WHERE a.accounting_receipt_id=basis.accounting_receipt_id)
           OR sale.cost#>>'{acquisition,admission_line_id}' IS DISTINCT FROM basis.admission_line_id::text
           OR sale.cost#>>'{acquisition,quality_line_id}' IS DISTINCT FROM basis.quality_line_id::text
           OR sale.cost#>>'{acquisition,accounting_receipt_id}' IS DISTINCT FROM basis.accounting_receipt_id::text
           OR sale.cost#>'{acquisition,accounting_line_id}' IS DISTINCT FROM 'null'::jsonb
           OR (SELECT count(*) FROM jsonb_array_elements(sale.cost->'warehouse_sources') source
               WHERE source->>'receipt_line_id' IS DISTINCT FROM basis.receipt_line_id::text
                  OR source->>'source_movement_id' IS DISTINCT FROM basis.source_movement_id::text)>0
           OR (SELECT coalesce(sum((source->>'qty')::numeric),0)
               FROM jsonb_array_elements(sale.cost->'warehouse_sources') source) IS DISTINCT FROM credit.quantity
           OR NOT EXISTS (
             SELECT 1 FROM accounting.quantity_return_act_slices(target_org,sale.act_id,physical_origin) s
             HAVING bool_and(s.exact_origin IS TRUE) AND sum(s.quantity)=credit.quantity
                AND count(*)=count(DISTINCT s.line_source)
           ) THEN
            RAISE EXCEPTION 'Weighted zero-return report credit differs from its tagged shipment layer';
        END IF;
        SELECT coalesce(sum((m.value->>'quantity')::numeric),0),
               coalesce(sum((m.value->>'cost_byn')::numeric),0)
          INTO source_quantity,source_cost
        FROM jsonb_array_elements((SELECT snapshot::jsonb->'mapping' FROM accounting.shipment_accounting_receipt
                                  WHERE id=sale.receipt_id)) m(value)
        JOIN wms.physical_shipment_line p ON p.act_id=sale.act_id AND p.source=m.value->>'line_source'
          AND p.warehouse=physical_origin#>>'{inventory_dimensions,warehouse}'
          AND p.sku_code=physical_origin#>>'{inventory_dimensions,sku}'
        WHERE m.value->>'account'=basis.account
          AND m.value->>'lot'=physical_origin#>>'{inventory_dimensions,lot}';
        IF source_quantity IS DISTINCT FROM credit.quantity OR source_cost IS DISTINCT FROM credit.amount THEN
            RAISE EXCEPTION 'Weighted zero-return report credit differs from its tagged shipment layer';
        END IF;
        entry_id := credit.entry_id;
        line_id := credit.line_id;
        admission_line_id := basis.admission_line_id;
        anchor_entry_id := sale.anchor_entry_id;
        posting_date := sale.posting_date;
        account := credit.account_code;
        dimensions := credit.dimensions;
        side := credit.side;
        quantity := credit.quantity;
        signed_quantity := -credit.quantity;
        RETURN NEXT;
    END LOOP;
END
$credits$;

CREATE FUNCTION accounting.weighted_zero_return_shipment_source(
    target_org integer, target_admission_line integer, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $source$
DECLARE admission record; physical_origin jsonb; event_stats record; credit_quantity numeric;
        available_quantity numeric; origin_dimensions jsonb;
BEGIN
    IF target_org<=0 OR target_admission_line<=0 OR cutoff IS NULL
       OR (before_entry IS NOT NULL AND before_entry<=0) THEN
        RETURN NULL;
    END IF;

    SELECT a.id AS admission_id,a.admitted_on,q.registration_token,al.id AS admission_line_id,
           al.quality_line_id,al.quantity,al.warehouse,al.sku_code,al.internal_lot_id,
           al.receipt_line_id,al.source_movement_id,ar.id AS accounting_receipt_id,
           ar.anchor_entry_id AS return_anchor_entry_id,ar.shipment_receipt_id,
           arl.line_source,arl.original_lot,arl.receipt_line_id AS origin_receipt_line_id,
           arl.source_movement_id AS origin_source_movement_id,
           arl.quantity AS return_quantity,arl.original_cogs_byn,arl.late_cogs_byn,arl.restored_cost_byn,
           claim.value->'origin' AS origin,claim.value#>>'{origin,account}' AS account
      INTO admission
    FROM accounting.quantity_return_fifo_source q
    JOIN wms.shipment_return_stock_admission_line al ON al.id=q.admission_line_id
    JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id
      AND a.organization_id=al.organization_id AND a.status='admitted'
    JOIN accounting.shipment_return_accounting_receipt ar
      ON ar.id=a.accounting_receipt_id AND ar.organization_id=a.organization_id
    JOIN accounting.shipment_return_accounting_line arl ON arl.receipt_id=ar.id
      AND arl.quality_line_id=al.quality_line_id
    CROSS JOIN LATERAL jsonb_array_elements(ar.snapshot::jsonb->'quantity_origins') claim(value)
    WHERE a.organization_id=target_org AND al.id=target_admission_line
      AND a.admitted_on<=cutoff AND (before_entry IS NULL OR q.registration_token<before_entry)
      AND q.registration_token>ar.anchor_entry_id AND ar.posting_date<=a.admitted_on
      AND al.accounting_line_id IS NULL AND arl.accounting_line_id IS NULL
      AND arl.accounting_entry_id=ar.anchor_entry_id
      AND arl.quantity=al.quantity AND arl.original_cogs_byn=0 AND arl.late_cogs_byn=0
      AND arl.restored_cost_byn=0 AND arl.internal_lot_id=al.internal_lot_id
      AND arl.warehouse=al.warehouse AND arl.sku_code=al.sku_code
      AND al.internal_lot_id='return:'||al.quality_line_id::text
      AND claim.value->'quality_line_id'=to_jsonb(al.quality_line_id)
      AND claim.value#>>'{origin,kind}'='rounded_purchase_return'
      AND claim.value#>'{origin,weighted_receipt_slice}'='true'::jsonb
      AND claim.value#>>'{origin,source_cost_byn}'='0.00'
      AND claim.value#>>'{origin,account}' ~ '^41([.]|$)'
      AND claim.value#>>'{origin,inventory_dimensions,warehouse}'=al.warehouse
      AND claim.value#>>'{origin,inventory_dimensions,sku}'=al.sku_code
      AND claim.value#>>'{origin,inventory_dimensions,lot}'=arl.original_lot
      AND (SELECT count(*) FROM jsonb_array_elements(ar.snapshot::jsonb->'quantity_origins') unique_claim(value)
           WHERE unique_claim.value->'quality_line_id'=to_jsonb(al.quality_line_id))=1;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    IF admission.registration_token=2147483647 THEN
        RAISE EXCEPTION 'Weighted zero-return admission token cannot be bounded';
    END IF;
    PERFORM accounting.verify_quantity_return_package(admission.accounting_receipt_id);
    physical_origin := accounting.read_quantity_return_fifo_source(
        target_org,admission.admission_line_id,admission.admitted_on,admission.registration_token+1);
    IF physical_origin IS NULL
       OR physical_origin->>'admission_line_id' IS DISTINCT FROM admission.admission_line_id::text
       OR physical_origin->>'registration_token' IS DISTINCT FROM admission.registration_token::text
       OR physical_origin->>'account' IS DISTINCT FROM admission.account
       OR (physical_origin->>'quantity')::numeric IS DISTINCT FROM admission.quantity
       OR physical_origin#>>'{inventory_dimensions,warehouse}' IS DISTINCT FROM admission.warehouse
       OR physical_origin#>>'{inventory_dimensions,sku}' IS DISTINCT FROM admission.sku_code
       OR physical_origin#>>'{inventory_dimensions,lot}' IS DISTINCT FROM admission.internal_lot_id
       OR physical_origin->>'receipt_line_id' IS DISTINCT FROM admission.receipt_line_id::text
       OR physical_origin->>'source_movement_id' IS DISTINCT FROM admission.source_movement_id::text THEN
        RAISE EXCEPTION 'Weighted zero-return admission has no exact bounded WMS source';
    END IF;

    origin_dimensions := admission.origin->'inventory_dimensions';
    IF accounting.weighted_freight_return_sources(target_org,admission.shipment_receipt_id,
          admission.line_source,admission.account,origin_dimensions,cutoff,before_entry,
          admission.origin_receipt_line_id,admission.origin_source_movement_id) IS DISTINCT FROM '[]'::jsonb
       OR accounting.weighted_reversal_return_sources(target_org,admission.shipment_receipt_id,
          admission.line_source,admission.account,origin_dimensions,cutoff,before_entry,
          admission.origin_receipt_line_id,admission.origin_source_movement_id) IS DISTINCT FROM '[]'::jsonb THEN
        RAISE EXCEPTION 'Weighted zero-return source received a later repricing';
    END IF;

    SELECT count(*) FILTER (WHERE event.side='debit' AND event.registration_token=admission.registration_token
                              AND event.posting_date=admission.admitted_on) AS debit_count,
           coalesce(sum(event.quantity) FILTER (WHERE event.side='debit'),0) AS debit_quantity,
           coalesce(sum(event.quantity) FILTER (WHERE event.side='credit'),0) AS fifo_credit_quantity,
           coalesce(bool_and(event.dimensions=jsonb_build_object(
               'warehouse',admission.warehouse,'sku',admission.sku_code,'lot',admission.internal_lot_id)),false) AS dimensions_match
      INTO event_stats
    FROM accounting.weighted_zero_return_events(target_org,admission.account,
         admission.warehouse,admission.sku_code,cutoff,before_entry) event
    WHERE event.source_id=admission.admission_line_id;
    IF event_stats.debit_count<>1 OR event_stats.debit_quantity IS DISTINCT FROM admission.quantity
       OR NOT event_stats.dimensions_match THEN
        RAISE EXCEPTION 'Weighted zero-return source lacks exact admitted and FIFO quantity history';
    END IF;

    SELECT coalesce(sum(line.signed_quantity),0) INTO credit_quantity
    FROM accounting.verified_weighted_zero_return_credit_lines(
        target_org,admission.admission_line_id,cutoff,before_entry) line;
    credit_quantity := -credit_quantity;
    IF EXISTS (
        WITH verified AS MATERIALIZED (
            SELECT line.entry_id,line.line_id,line.side,line.quantity
            FROM accounting.verified_weighted_zero_return_credit_lines(
                target_org,admission.admission_line_id,cutoff,before_entry) line
        ), actual AS MATERIALIZED (
            SELECT e.id AS entry_id,l.id AS line_id,l.side,l.quantity
            FROM accounting.line l
            JOIN accounting.entry e ON e.id=l.entry_id
            WHERE e.organization_id=target_org AND e.id>admission.registration_token
              AND e.posting_date<=cutoff AND (before_entry IS NULL OR e.id<before_entry)
              AND l.account_code=admission.account
              AND l.dimensions::jsonb=physical_origin->'inventory_dimensions'
              AND l.quantity IS NOT NULL
        ), mismatch AS (
            (SELECT entry_id,line_id,side,quantity FROM actual
             EXCEPT ALL SELECT entry_id,line_id,side,quantity FROM verified)
            UNION ALL
            (SELECT entry_id,line_id,side,quantity FROM verified
             EXCEPT ALL SELECT entry_id,line_id,side,quantity FROM actual)
        )
        SELECT 1 FROM mismatch
    ) THEN
        RAISE EXCEPTION 'Weighted zero-return source has an unverified quantity movement';
    END IF;
    available_quantity := admission.quantity-event_stats.fifo_credit_quantity-credit_quantity;
    IF available_quantity<0 THEN
        RAISE EXCEPTION 'Weighted zero-return source has a negative verified quantity balance';
    END IF;

    RETURN jsonb_build_object(
        'kind','weighted_zero_return','admission_id',admission.admission_id,
        'admission_line_id',admission.admission_line_id,'quality_line_id',admission.quality_line_id,
        'accounting_receipt_id',admission.accounting_receipt_id,
        'return_anchor_entry_id',admission.return_anchor_entry_id,
        'registration_token',admission.registration_token,'posting_date',admission.admitted_on,
        'receipt_line_id',admission.receipt_line_id,'source_movement_id',admission.source_movement_id,
        'origin_receipt_line_id',admission.origin_receipt_line_id,
        'origin_source_movement_id',admission.origin_source_movement_id,
        'origin_inventory_dimensions',origin_dimensions,'account',admission.account,
        'inventory_dimensions',physical_origin->'inventory_dimensions',
        'quantity',admission.quantity::text,
        'consumed_quantity',(event_stats.fifo_credit_quantity+credit_quantity)::text,
        'available_quantity',available_quantity::text,
        'source_entry_id',NULL,'source_line_id',NULL,'physical_origin',physical_origin
    );
END
$source$;
