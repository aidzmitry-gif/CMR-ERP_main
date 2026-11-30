CREATE FUNCTION accounting.fx_shipment_prior_services(org integer, act_key integer, review jsonb)
RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
    act wms.physical_shipment_act;
    performed record;
    value jsonb;
    anchor integer;
    following integer;
    following_date date;
    expected_sources jsonb;
    result jsonb := '[]';
BEGIN
    SELECT * INTO STRICT act FROM wms.physical_shipment_act WHERE organization_id=org AND id=act_key;
    SELECT anchor_entry_id INTO anchor FROM accounting.shipment_accounting_receipt
       WHERE organization_id=org AND source='wms:physical-shipment:'||org||':'||act.source_key;
    FOR performed IN SELECT a.id,a.document_version,a.content_sha256,a.snapshot,e.id AS entry_id,
            e.digest,e.organization_id,e.source,e.source_version,e.rule_version,e.operation,
            e.posting_date,e.correction_of,r.entry_id AS reversal
        FROM sales.service_performance a JOIN accounting.entry e ON e.id=a.entry_id
        LEFT JOIN sales.service_performance_reversal r ON r.performance_id=a.id
        WHERE a.organization_id=org AND a.document_id=act.document_id ORDER BY e.id
    LOOP
        value := performed.snapshot::jsonb->'foreign_valuation';
        SELECT coalesce(jsonb_agg(row ORDER BY n),'[]') INTO expected_sources
            FROM jsonb_array_elements(review->'advance_sources') WITH ORDINALITY rows(row,n)
            WHERE (row->>'entry_id')::integer<performed.entry_id AND (row->>'date')::date<=performed.posting_date;
        SELECT w.id,w.operation_date INTO following,following_date
        FROM wms.physical_shipment_act w JOIN accounting.shipment_accounting_receipt s
            ON s.organization_id=org AND s.source='wms:physical-shipment:'||org||':'||w.source_key
        WHERE w.organization_id=org AND w.document_id=act.document_id AND w.id<act.id
            AND s.anchor_entry_id>performed.entry_id ORDER BY w.id LIMIT 1;
        IF performed.organization_id<>org OR performed.source_version<>1
           OR performed.rule_version IS DISTINCT FROM 'customer-service-sale-fx-v1'
           OR performed.operation IS DISTINCT FROM 'customer_service_sale'
           OR performed.source IS DISTINCT FROM 'sales:service-performance:'||performed.id
           OR performed.document_version<>act.document_version
           OR performed.content_sha256 IS DISTINCT FROM act.content_sha256
           OR performed.correction_of IS NOT NULL OR performed.reversal IS NOT NULL
           OR performed.posting_date>coalesce(following_date,act.operation_date)
           OR (anchor IS NOT NULL AND performed.entry_id>=anchor)
           OR value->'transaction_basis' IS DISTINCT FROM review->'transaction_basis'
           OR value->'issuance_receipt' IS DISTINCT FROM review->'issuance_receipt'
           OR value->>'invoice_id' IS DISTINCT FROM act.document_id::text
           OR value->>'currency' IS DISTINCT FROM review->>'currency'
           OR value->'advance_sources' IS DISTINCT FROM expected_sources
           OR jsonb_typeof(value->'totals'->'advance_applied') IS DISTINCT FROM 'string'
           OR jsonb_typeof(value->'totals'->'advance_applied_byn') IS DISTINCT FROM 'string'
           OR accounting.posting_body_projection(accounting.financial_posting_body(performed.entry_id),false)
             IS DISTINCT FROM accounting.posting_body_projection(performed.snapshot::jsonb->'posting_document',false)
        THEN
            RAISE EXCEPTION 'Foreign shipment requires verified preceding service and advance receipts';
        END IF;
        result := result||jsonb_build_array(jsonb_build_object('act_id',performed.id,
            'entry_id',performed.entry_id,'digest',performed.digest,'date',performed.posting_date,
            'before_shipment_id',coalesce(following,act.id),
            'advance_applied',value->'totals'->'advance_applied',
            'advance_applied_byn',value->'totals'->'advance_applied_byn'));
    END LOOP;
    RETURN result;
END $$;

CREATE FUNCTION accounting.fx_fulfillment_claim_history(review jsonb)
RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN review ? 'earlier_services' THEN (
        SELECT coalesce(jsonb_agg(fact ORDER BY shipment_id,kind,ordinal),'[]')
        FROM (
            SELECT value AS fact,(value->>'act_id')::integer AS shipment_id,1 AS kind,ordinality AS ordinal
                FROM jsonb_array_elements(review->'earlier_acts') WITH ORDINALITY
            UNION ALL
            SELECT value,(value->>'before_shipment_id')::integer,0,(value->>'entry_id')::bigint
                FROM jsonb_array_elements(review->'earlier_services')
        ) facts
    ) ELSE review->'earlier_acts' END
$$;
