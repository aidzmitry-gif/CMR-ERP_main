CREATE FUNCTION accounting.foreign_service_advance_sources(
    org integer, inv sales.deal_document, agreement sales.deal_document, package sales.document_package,
    on_date date, advance_account text, ignore_entry integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
    bank accounting.bank_import_receipt;
    result jsonb := '[]';
    proof jsonb;
    basis jsonb;
    account text;
    nominal numeric;
    carrying numeric;
BEGIN
    FOR bank IN SELECT b.* FROM accounting.bank_import_receipt b JOIN accounting.entry e ON e.id=b.entry_id
        WHERE b.organization_id=org AND e.organization_id=org AND e.rule_version='bank-fx-v1'
          AND b.entry_id IS DISTINCT FROM ignore_entry AND inv.id::text IN (
              b.command->>'advance_invoice_id', b.command->>'excess_advance_invoice_id')
        ORDER BY b.posting_date,b.entry_id
    LOOP
        proof := bank.snapshot::jsonb->'foreign_settlement';
        IF bank.command->>'advance_invoice_id' IS NOT NULL THEN
            basis := proof->'customer_advance';
            account := bank.settlement_account;
            nominal := bank.amount;
            carrying := (proof->>'allocated_book_amount')::numeric;
        ELSE
            basis := (proof->'excess_advance'->'contract') || (proof->'excess_advance');
            account := basis->>'advance_account';
            nominal := (basis->>'advance_original')::numeric;
            carrying := (basis->>'advance_byn')::numeric;
        END IF;
        IF bank.posting_date>on_date OR account IS DISTINCT FROM advance_account
           OR proof->'source'->>'currency' IS DISTINCT FROM inv.snapshot_json->>'currency'
           OR proof->'source'->>'direction' IS DISTINCT FROM 'receipt'
           OR basis->>'invoice_id' IS DISTINCT FROM inv.id::text
           OR basis->>'invoice_version' IS DISTINCT FROM inv.version::text
           OR basis->>'invoice_sha256' IS DISTINCT FROM inv.content_sha256
           OR basis->>'package_id' IS DISTINCT FROM package.id::text
           OR basis->>'package_sha256' IS DISTINCT FROM package.content_sha256
           OR basis->>'contract_id' IS DISTINCT FROM agreement.id::text
           OR basis->>'contract_version' IS DISTINCT FROM agreement.version::text
           OR (nominal>0 AND carrying>=0) IS NOT TRUE THEN
            RAISE check_violation USING MESSAGE = 'Foreign service advance does not match its bank receipt';
        END IF;
        result := result || jsonb_build_array(jsonb_build_object(
            'entry_id',bank.entry_id,'digest',bank.digest,'date',bank.posting_date,
            'amount',round(nominal,2)::text,'book_byn',round(carrying,2)::text,'rate',bank.command::jsonb->'rate'));
    END LOOP;
    RETURN result;
END $$;

CREATE FUNCTION accounting.foreign_service_advance_state(
    org integer, invoice_key integer, on_date date, ignore_entry integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
    inv sales.deal_document;
    agreement sales.deal_document;
    package sales.document_package;
    policy accounting.policy;
    sources jsonb;
    history jsonb;
    fulfilled numeric;
    advance numeric;
    capacity numeric;
    debt numeric;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM sales.service_performance
        WHERE organization_id=org AND document_id=invoice_key AND snapshot->'result'->>'currency' IN ('USD','EUR')) THEN
        RETURN NULL;
    END IF;
    SELECT * INTO STRICT inv FROM sales.deal_document WHERE id=invoice_key;
    SELECT * INTO STRICT package FROM sales.document_package WHERE invoice_id=invoice_key;
    SELECT * INTO STRICT agreement FROM sales.deal_document WHERE id=package.contract_id;
    SELECT * INTO STRICT policy FROM accounting.policy WHERE organization_id=org AND effective_from<=on_date
        ORDER BY effective_from DESC,id DESC LIMIT 1;
    IF EXISTS (SELECT 1 FROM jsonb_array_elements(inv.snapshot_json::jsonb->'lines') line
              WHERE line->>'line_kind' IS DISTINCT FROM 'service')
       OR EXISTS (SELECT 1 FROM wms.physical_shipment_act WHERE organization_id=org AND document_id=invoice_key)
       OR NOT policy.normative_verified THEN
        RAISE check_violation USING MESSAGE = 'Foreign service advance requires an exact service-only invoice and approved policy';
    END IF;
    sources := accounting.foreign_service_advance_sources(org,inv,agreement,package,on_date,
        policy.currency_revaluation->>'customer_advance_account',ignore_entry);
    history := accounting.foreign_service_history(org,inv,agreement,on_date,sources,ARRAY(
        SELECT (row->>'entry_id')::integer FROM jsonb_array_elements(sources) row
    ),ignore_entry,policy.document_posting->'sales'->>'buyer_account');
    SELECT coalesce(sum((row->>'amount')::numeric),0)-(history->>'advance_used')::numeric/100 INTO advance
        FROM jsonb_array_elements(sources) row;
    SELECT coalesce(sum((a.snapshot->'result'->'totals'->>'gross')::numeric),0) INTO fulfilled
        FROM sales.service_performance a LEFT JOIN sales.service_performance_reversal r ON r.performance_id=a.id
        WHERE a.organization_id=org AND a.document_id=invoice_key AND r.entry_id IS NULL;
    SELECT coalesce(sum(CASE l.side WHEN 'debit' THEN l.original_amount ELSE -l.original_amount END),0) INTO debt
        FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
        WHERE e.organization_id=org AND e.posting_date<=on_date AND e.id IS DISTINCT FROM ignore_entry
          AND l.account_code=policy.document_posting->'sales'->>'buyer_account'
          AND l.currency=inv.snapshot_json->>'currency'
          AND l.dimensions->>'settlement_document'='sales:document:'||invoice_key;
    capacity := inv.amount-fulfilled-advance;
    IF advance<0 OR capacity<0 OR debt<0 THEN
        RAISE check_violation USING MESSAGE = 'Foreign service advance requires reconciled debt and advance';
    END IF;
    RETURN jsonb_build_object('unapplied_advance',round(advance,2)::text,
        'remaining',round(capacity,2)::text,'debt',round(debt,2)::text);
END $$;
