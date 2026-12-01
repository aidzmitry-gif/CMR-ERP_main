CREATE FUNCTION accounting.foreign_service_history(
    org integer, inv sales.deal_document, agreement sales.deal_document, performed date,
    sources jsonb, advance_ids integer[], current_entry integer, buyer_account text
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
    previous record;
    historic jsonb;
    row jsonb;
    entry accounting.entry;
    bank accounting.bank_import_receipt;
    source jsonb;
    currency_code text := inv.snapshot_json->>'currency';
    scope text := 'sales:document:'||inv.id;
    expected_dims jsonb;
    advance_scope text := 'customer-advance:fx:'||inv.id;
    advance_used numeric := 0;
    advance_book_used numeric := 0;
    daily_total numeric := 0;
    qty jsonb := '{}';
    gross jsonb := '{}';
    debt jsonb := '{}';
    key text;
    acts jsonb := '[]';
    payments jsonb := '[]';
    admitted integer[] := advance_ids;
BEGIN
    FOR previous IN SELECT a.id,a.snapshot,e.id AS entry_id,e.digest,e.posting_date,e.rule_version,
            r.performance_id AS reversed
        FROM sales.service_performance a JOIN accounting.entry e ON a.entry_id=e.id
        LEFT JOIN sales.service_performance_reversal r ON r.performance_id=a.id
        WHERE a.organization_id=org AND a.document_id=inv.id ORDER BY e.id
    LOOP
        historic := previous.snapshot::jsonb->'foreign_valuation';
        IF previous.posting_date>performed OR previous.reversed IS NOT NULL
           OR previous.rule_version IS DISTINCT FROM 'customer-service-sale-fx-v1'
           OR historic->>'invoice_sha256' IS DISTINCT FROM inv.content_sha256
           OR historic->'advance_sources' IS DISTINCT FROM sources
           OR historic->'transaction_basis'->>'contract_id' IS DISTINCT FROM agreement.id::text
           OR historic->'transaction_basis'->>'contract_sha256' IS DISTINCT FROM agreement.content_sha256 THEN
            RAISE check_violation USING MESSAGE = 'Foreign service history has an incompatible act or date';
        END IF;
        acts := acts || jsonb_build_array(jsonb_build_object('act_id',previous.id,'entry_id',previous.entry_id,
            'digest',previous.digest,'date',previous.posting_date,
            'advance_applied',historic->'totals'->'advance_applied',
            'advance_applied_byn',historic->'totals'->'advance_applied_byn'));
        admitted := array_append(admitted,previous.entry_id);
        advance_used := advance_used+(historic->'totals'->>'advance_applied')::numeric*100;
        advance_book_used := advance_book_used+(historic->'totals'->>'advance_applied_byn')::numeric*100;
        FOR row IN SELECT value FROM jsonb_array_elements(historic->'lines') LOOP
            key := row->>'line_no';
            qty := jsonb_set(qty,ARRAY[key],to_jsonb(coalesce((qty->>key)::numeric,0)+(row->>'quantity')::numeric*100));
            gross := jsonb_set(gross,ARRAY[key],to_jsonb(coalesce((gross->>key)::numeric,0)+(row->>'gross_byn')::numeric*100));
            IF previous.posting_date=performed THEN
                debt := jsonb_set(debt,ARRAY[key],to_jsonb(coalesce((debt->>key)::numeric,0)+(row->>'debt')::numeric*100));
                daily_total := daily_total+(row->>'debt')::numeric*100;
            END IF;
        END LOOP;
    END LOOP;

    expected_dims := jsonb_build_object('counterparty',inv.snapshot_json->'buyer'->>'name',
        'counterparty_id',inv.snapshot_json->'buyer'->>'counterparty_id','contract',agreement.number,
        'contract_id',agreement.id::text,'contract_version',agreement.version::text,
        'contract_source','sales','contract_title','Договор продажи','settlement_document',scope);
    IF nullif(inv.snapshot_json->'buyer'->>'unp','') IS NOT NULL THEN
        expected_dims := expected_dims || jsonb_build_object('counterparty_unp',inv.snapshot_json->'buyer'->>'unp');
    END IF;
    FOR entry IN SELECT e.* FROM accounting.entry e
        WHERE e.organization_id=org AND e.id IS DISTINCT FROM current_entry AND NOT(e.id=ANY(admitted))
        AND EXISTS (SELECT 1 FROM accounting.line l WHERE l.entry_id=e.id
            AND l.dimensions->>'settlement_document' IN (scope,advance_scope))
        ORDER BY e.id
    LOOP
        SELECT * INTO bank FROM accounting.bank_import_receipt WHERE entry_id=entry.id AND organization_id=org;
        source := bank.snapshot::jsonb->'foreign_settlement'->'source';
        IF jsonb_array_length(acts)=0 OR entry.posting_date>performed OR entry.correction_of IS NOT NULL
           OR entry.rule_version IS DISTINCT FROM 'bank-fx-v1' OR bank.digest IS DISTINCT FROM entry.digest
           OR bank.settlement_account IS DISTINCT FROM buyer_account
           OR bank.command::jsonb->'settlement_dimensions' IS DISTINCT FROM expected_dims
           OR bank.command->>'cash_activity' IS DISTINCT FROM 'operating'
           OR nullif(btrim(source->>'payer_unp'),'') IS NULL
           OR source->>'payer_unp' IS DISTINCT FROM inv.snapshot_json->'buyer'->>'unp'
           OR bank.command->>'advance_invoice_id' IS NOT NULL OR bank.command->>'excess_advance_invoice_id' IS NOT NULL
           OR source->>'currency' IS DISTINCT FROM currency_code OR source->>'direction' IS DISTINCT FROM 'receipt' THEN
            RAISE check_violation USING MESSAGE = 'Foreign service history requires a verified customer payment';
        END IF;
        payments := payments || jsonb_build_array(jsonb_build_object(
            'entry_id',entry.id,'digest',entry.digest,'date',entry.posting_date));
    END LOOP;
    RETURN jsonb_build_object('acts',acts,'payments',payments,'advance_used',advance_used,
        'advance_book_used',advance_book_used,'prior_qty',qty,'prior_gross',gross,'daily_debt',debt,'daily_total',daily_total);
END $$;

CREATE FUNCTION accounting.fx_service_carry_currency(e accounting.entry,l accounting.line)
RETURNS text LANGUAGE sql STABLE AS $$
    SELECT a.snapshot->'result'->>'currency' FROM sales.service_performance a
    WHERE e.rule_version='customer-service-sale-fx-v1' AND a.entry_id=e.id
      AND a.organization_id=e.organization_id AND l.entry_id=e.id AND l.currency='BYN'
      AND l.original_amount IS NULL AND l.dimensions->>'settlement_document'
          IN ('sales:document:'||a.document_id,'customer-advance:fx:'||a.document_id)
$$;
