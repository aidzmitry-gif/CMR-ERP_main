CREATE FUNCTION accounting.verify_first_foreign_service_value(
    org integer, invoice_key integer, performed_on date, requested jsonb, review jsonb
) RETURNS void LANGUAGE plpgsql STABLE AS $$
DECLARE
    inv sales.deal_document;
    issued sales.invoice_issuance_receipt;
    package sales.document_package;
    contract sales.deal_document;
    policy accounting.policy;
    bank accounting.bank_import_receipt;
    quote public.audit_log;
    pair jsonb;
    fx jsonb;
    currency_code text;
    sources jsonb := '[]';
    bank_ids integer[] := '{}';
    proof jsonb;
    native_in numeric := 0;
    book_in numeric := 0;
    frozen jsonb;
    request jsonb;
    calculated jsonb := '[]';
    expected jsonb;
    lines jsonb := '[]';
    line jsonb;
    n integer;
    last_n integer := 0;
    qty numeric;
    gross numeric;
    net numeric;
    gross_total numeric := 0;
    net_total numeric := 0;
    advance_total numeric;
    book_total numeric;
    gross_prefix numeric := 0;
    advance_prefix numeric := 0;
    book_prefix numeric := 0;
    applied numeric;
    carried numeric;
    debt numeric;
    debt_book numeric;
    gross_book numeric;
    net_book numeric;
    net_book_total numeric := 0;
    debt_book_total numeric := 0;
    rate numeric;
    scale integer;
    rate_fact jsonb;
BEGIN
    SELECT d.* INTO inv FROM sales.deal_document d JOIN sales.deal_ownership o ON o.deal_id=d.deal_id
        WHERE d.id=invoice_key AND o.organization_id=org;
    SELECT * INTO issued FROM sales.invoice_issuance_receipt WHERE document_id=inv.id;
    SELECT * INTO package FROM sales.document_package WHERE invoice_id=inv.id AND deal_id=inv.deal_id;
    SELECT * INTO contract FROM sales.deal_document WHERE id=package.contract_id AND deal_id=inv.deal_id;
    pair := jsonb_build_object('document_id',inv.id,'version',inv.version);
    currency_code := inv.snapshot_json->>'currency';
    IF (currency_code IN ('USD','EUR') AND inv.kind='invoice' AND inv.status IN ('issued','posted')) IS NOT TRUE
       OR inv.superseded_by_id IS NOT NULL OR inv.issued_at IS NULL
       OR inv.snapshot_json->>'issuance_mode' IS DISTINCT FROM 'erp_issuance_v1'
       OR inv.amount IS DISTINCT FROM (inv.snapshot_json->>'amount')::numeric
       OR issued.organization_id IS DISTINCT FROM org OR issued.deal_id IS DISTINCT FROM inv.deal_id
       OR issued.document_version IS DISTINCT FROM inv.version OR issued.actor IS DISTINCT FROM inv.issued_by
       OR issued.content_sha256 IS DISTINCT FROM inv.content_sha256
       OR issued.content_sha256 IS DISTINCT FROM encode(sha256(convert_to(inv.original_html,'UTF8')),'hex')
       OR issued.snapshot_digest IS DISTINCT FROM
           encode(sha256(convert_to(sales.invoice_original_json(inv.snapshot_json),'UTF8')),'hex')
       OR (SELECT count(*) FROM sales.document_package WHERE invoice_id=inv.id)<>1
       OR (contract.kind='contract' AND contract.status IN ('issued','posted','paid')) IS NOT TRUE
       OR contract.superseded_by_id IS NOT NULL OR contract.issued_at IS NULL
       OR contract.amount IS DISTINCT FROM inv.amount OR contract.snapshot_json->>'currency' IS DISTINCT FROM currency_code
       OR NOT (contract.snapshot_json::jsonb ?| array['invoice_reference','invoice_basis'])
       OR (contract.snapshot_json::jsonb ? 'invoice_reference'
           AND contract.snapshot_json::jsonb->'invoice_reference' IS DISTINCT FROM pair)
       OR (contract.snapshot_json::jsonb ? 'invoice_basis'
           AND contract.snapshot_json::jsonb->'invoice_basis' IS DISTINCT FROM pair)
       OR inv.snapshot_json->'seller'->>'unp' IS DISTINCT FROM contract.snapshot_json->'seller'->>'unp'
       OR inv.snapshot_json->'seller'->>'name' IS DISTINCT FROM contract.snapshot_json->'seller'->>'name'
       OR inv.snapshot_json->'party'->>'legal_entity_id' IS DISTINCT FROM contract.snapshot_json->'party'->>'legal_entity_id'
       OR inv.snapshot_json->'party'->>'branch_id' IS DISTINCT FROM contract.snapshot_json->'party'->>'branch_id'
       OR nullif(inv.snapshot_json->'party'->>'legal_entity_unp','')
           IS DISTINCT FROM nullif(contract.snapshot_json->'party'->>'legal_entity_unp','')
       OR contract.content_sha256 IS DISTINCT FROM encode(sha256(convert_to(contract.original_html,'UTF8')),'hex')
       OR package.original_html IS DISTINCT FROM inv.original_html
           || '<div style="page-break-before:always"></div>' || contract.original_html
       OR package.content_sha256 IS DISTINCT FROM encode(sha256(convert_to(package.original_html,'UTF8')),'hex')
       OR performed_on IS NULL OR performed_on < (inv.snapshot_json->>'document_date')::date
       OR performed_on > (now() AT TIME ZONE 'Europe/Minsk')::date THEN
        RAISE check_violation USING MESSAGE = 'Foreign service valuation requires its exact invoice, date and contract';
    END IF;
    IF EXISTS (SELECT 1 FROM wms.physical_shipment_act WHERE organization_id=org AND document_id=invoice_key)
       OR EXISTS (SELECT 1 FROM sales.service_performance WHERE organization_id=org AND document_id=invoice_key) THEN
        RAISE check_violation USING MESSAGE = 'First foreign service valuation cannot reuse earlier fulfillment';
    END IF;
    SELECT * INTO policy FROM accounting.policy WHERE organization_id=org AND effective_from<=performed_on
        ORDER BY effective_from DESC,id DESC LIMIT 1;
    fx := policy.currency_revaluation::jsonb;
    IF policy.normative_verified IS NOT TRUE OR jsonb_typeof(fx) IS DISTINCT FROM 'object'
       OR (fx->'monetary_accounts' ? (policy.document_posting->'sales'->>'buyer_account')) IS NOT TRUE
       OR nullif(fx->>'customer_advance_account','') IS NULL THEN
        RAISE check_violation USING MESSAGE = 'Foreign service valuation requires an effective policy';
    END IF;
    FOR bank IN SELECT b.* FROM accounting.bank_import_receipt b JOIN accounting.entry e ON e.id=b.entry_id
        WHERE b.organization_id=org AND e.organization_id=org AND e.rule_version='bank-fx-v1'
            AND b.command->>'advance_invoice_id'=invoice_key::text ORDER BY b.posting_date,b.entry_id
    LOOP
        proof := bank.snapshot::jsonb->'foreign_settlement';
        IF bank.posting_date>performed_on OR bank.settlement_account IS DISTINCT FROM fx->>'customer_advance_account'
           OR proof->'source'->>'currency' IS DISTINCT FROM currency_code
           OR proof->'customer_advance'->>'invoice_version' IS DISTINCT FROM inv.version::text
           OR proof->'customer_advance'->>'invoice_sha256' IS DISTINCT FROM inv.content_sha256
           OR proof->'customer_advance'->>'package_id' IS DISTINCT FROM package.id::text
           OR proof->'customer_advance'->>'package_sha256' IS DISTINCT FROM package.content_sha256
           OR proof->'customer_advance'->>'contract_id' IS DISTINCT FROM contract.id::text
           OR proof->'customer_advance'->>'contract_version' IS DISTINCT FROM contract.version::text THEN
            RAISE check_violation USING MESSAGE = 'Foreign service advance does not match its bank receipt';
        END IF;
        native_in := native_in + bank.amount*100;
        book_in := book_in + (proof->>'allocated_book_amount')::numeric*100;
        bank_ids := array_append(bank_ids,bank.entry_id);
        sources := sources || jsonb_build_array(jsonb_build_object(
            'entry_id',bank.entry_id,'digest',bank.digest,'date',bank.posting_date,
            'amount',round(bank.amount,2)::text,'book_byn',round((proof->>'allocated_book_amount')::numeric,2)::text,
            'rate',bank.command::jsonb->'rate'));
    END LOOP;
    IF native_in>inv.amount*100 OR EXISTS (
        SELECT 1 FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
        WHERE e.organization_id=org AND l.dimensions->>'settlement_document' IN
            ('sales:document:'||invoice_key,'customer-advance:fx:'||invoice_key)
        AND NOT(e.id=ANY(bank_ids))
    ) THEN
        RAISE check_violation USING MESSAGE = 'Foreign service requires reconciliation of advances and settlements';
    END IF;
    IF jsonb_typeof(requested) IS DISTINCT FROM 'array' OR jsonb_array_length(requested) NOT BETWEEN 1 AND 250 THEN
        RAISE check_violation USING MESSAGE = 'Foreign service requires invoice service quantities';
    END IF;
    FOR request IN SELECT value FROM jsonb_array_elements(requested) WITH ORDINALITY ORDER BY ordinality
    LOOP
        IF jsonb_typeof(request->'line_no') IS DISTINCT FROM 'number'
           OR (request->>'line_no' ~ '^[1-9][0-9]{0,3}$') IS NOT TRUE
           OR (request->>'quantity' ~ '^(0|[1-9][0-9]{0,11})[.][0-9]{2}$') IS NOT TRUE THEN
            RAISE check_violation USING MESSAGE = 'Foreign service has an invalid line or quantity';
        END IF;
        n := (request->>'line_no')::integer;
        qty := (request->>'quantity')::numeric*100;
        frozen := inv.snapshot_json::jsonb->'lines'->(n-1);
        IF n<=last_n OR (qty>0 AND qty<=(frozen->>'qty')::numeric*100) IS NOT TRUE
           OR frozen->'line_no' IS DISTINCT FROM to_jsonb(n)
           OR frozen->>'line_kind' IS DISTINCT FROM 'service' OR frozen ? 'sku_code' THEN
            RAISE check_violation USING MESSAGE = 'Foreign service must use distinct service lines within invoice quantity';
        END IF;
        last_n := n;
        gross := accounting.fx_shipment_share((frozen->>'total')::numeric*100,qty,(frozen->>'qty')::numeric*100);
        net := accounting.fx_shipment_share((frozen->>'net')::numeric*100,gross,(frozen->>'total')::numeric*100);
        gross_total := gross_total+gross;
        net_total := net_total+net;
        calculated := calculated || jsonb_build_array(jsonb_build_object(
            'line_no',n,'quantity',request->'quantity','service_id',frozen->'service_id',
            'service_code',frozen->'service_code','vat_rate',frozen->'vat_rate','vat_basis',frozen->'vat_basis',
            'net',round(net/100,2)::text,'tax',round((gross-net)/100,2)::text,'gross',round(gross/100,2)::text));
    END LOOP;
    IF gross_total<=0 THEN
        RAISE check_violation USING MESSAGE = 'Foreign service act gross must be positive';
    END IF;
    advance_total := least(native_in,gross_total);
    book_total := accounting.fx_shipment_share(book_in,advance_total,native_in);
    IF gross_total>advance_total THEN
        SELECT * INTO quote FROM public.audit_log WHERE action='currency.nbrb.quote'
            AND entity_ref='nbrb:'||currency_code||':'||performed_on::text ORDER BY id LIMIT 1;
        rate := (quote.detail->>'official_rate')::numeric;
        scale := (quote.detail->>'scale')::int;
        IF quote.actor IS DISTINCT FROM 'nbrb' OR quote.detail->>'source' IS DISTINCT FROM 'NBRB'
           OR quote.detail->>'currency' IS DISTINCT FROM currency_code
           OR quote.detail->>'date' IS DISTINCT FROM performed_on::text
           OR accounting.fx_shipment_normalized_rate(rate,scale,(quote.detail->>'rate')::numeric) IS NOT TRUE THEN
            RAISE check_violation USING MESSAGE = 'Foreign service requires the stored act-day rate';
        END IF;
        rate_fact := quote.detail::jsonb || jsonb_build_object('audit_id',quote.id);
    END IF;
    FOR line IN SELECT value FROM jsonb_array_elements(calculated) WITH ORDINALITY ORDER BY ordinality
    LOOP
        gross := (line->>'gross')::numeric*100;
        gross_prefix := gross_prefix+gross;
        applied := accounting.fx_shipment_share(advance_total,gross_prefix,gross_total)-advance_prefix;
        advance_prefix := advance_prefix+applied;
        carried := accounting.fx_shipment_share(book_total,advance_prefix,advance_total)-book_prefix;
        book_prefix := book_prefix+carried;
        debt := gross-applied;
        debt_book := CASE WHEN debt=0 THEN 0 ELSE accounting.fx_shipment_share(rate,debt,scale) END;
        gross_book := carried+debt_book;
        net_book := accounting.fx_shipment_share(100,gross_book,100+(line->>'vat_rate')::numeric);
        net_book_total := net_book_total+net_book;
        debt_book_total := debt_book_total+debt_book;
        lines := lines || jsonb_build_array(line || jsonb_build_object(
            'advance_applied',round(applied/100,2)::text,'advance_applied_byn',round(carried/100,2)::text,
            'debt',round(debt/100,2)::text,'debt_byn',round(debt_book/100,2)::text,
            'gross_byn',round(gross_book/100,2)::text,'net_byn',round(net_book/100,2)::text,
            'vat_byn',round((gross_book-net_book)/100,2)::text));
    END LOOP;
    expected := jsonb_build_object(
        'organization_id',org,'invoice_id',invoice_key,'invoice_version',inv.version,'invoice_sha256',inv.content_sha256,
        'issuance_receipt',jsonb_build_object('document_id',issued.document_id,'request_key',issued.request_key,
            'request_hash',issued.request_hash,'snapshot_digest',issued.snapshot_digest),
        'transaction_basis',jsonb_build_object('status','verified','package_id',package.id,
            'package_sha256',package.content_sha256,'contract_id',contract.id,'contract_version',contract.version,
            'contract_number',contract.number,'contract_sha256',contract.content_sha256,
            'buyer_id',(inv.snapshot_json->'buyer'->>'counterparty_id')::int,
            'buyer_name',inv.snapshot_json->'buyer'->>'name','buyer_unp',inv.snapshot_json->'buyer'->>'unp'),
        'operation_date',performed_on,'policy_id',policy.id,'currency',currency_code,
        'advance_sources',sources,'earlier_acts','[]'::jsonb,'shipment_rate',rate_fact,
        'advance_before',round(native_in/100,2)::text,'advance_before_byn',round(book_in/100,2)::text,
        'advance_remaining',round((native_in-advance_total)/100,2)::text,
        'advance_remaining_byn',round((book_in-book_total)/100,2)::text,'lines',lines,
        'daily_debt_before','0.00','daily_debt_after',round((gross_total-advance_total)/100,2)::text,
        'totals',jsonb_build_object('net',round(net_total/100,2)::text,'tax',round((gross_total-net_total)/100,2)::text,
            'gross',round(gross_total/100,2)::text,'advance_applied',round(advance_total/100,2)::text,
            'advance_applied_byn',round(book_total/100,2)::text,'debt',round((gross_total-advance_total)/100,2)::text,
            'debt_byn',round(debt_book_total/100,2)::text,'net_byn',round(net_book_total/100,2)::text,
            'gross_byn',round((book_total+debt_book_total)/100,2)::text,
            'vat_byn',round((book_total+debt_book_total-net_book_total)/100,2)::text));
    IF review IS DISTINCT FROM expected THEN
        RAISE check_violation USING MESSAGE = 'Foreign service valuation differs from frozen invoice and ledger';
    END IF;
END $$;
