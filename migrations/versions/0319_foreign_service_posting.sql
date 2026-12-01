CREATE FUNCTION sales.foreign_service_ledger_line(
    account text, side text, cents numeric, dims jsonb, iso text DEFAULT 'BYN',
    nominal_cents numeric DEFAULT NULL, rate numeric DEFAULT NULL, scale integer DEFAULT NULL,
    rate_day date DEFAULT NULL, rate_origin text DEFAULT NULL
) RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
    SELECT jsonb_build_array(jsonb_build_array(account,side,cents/100,dims,iso,
        nominal_cents/100,rate,scale,rate_day,rate_origin))
$$;

CREATE FUNCTION sales.expected_first_foreign_service_ledger(value jsonb, settings jsonb, advance_account text)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    ledger jsonb := '[]';
    customer jsonb := value->'transaction_basis';
    buyer jsonb;
    advance_dims jsonb;
    debt_dims jsonb;
    detail jsonb;
    row jsonb;
    rate_fact jsonb;
    currency_code text := value->>'currency';
    revenue text := settings->>'revenue_account';
    ids integer[];
    nominal numeric[];
    books numeric[];
    next_claim integer := 1;
    share numeric;
    carried numeric;
    needed numeric;
    converted numeric;
    delta numeric;
    credited numeric;
    rate numeric;
    scale integer;
    debt numeric;
    vat numeric;
BEGIN
    buyer := jsonb_build_object('counterparty',customer->>'buyer_name',
        'counterparty_id',customer->>'buyer_id','contract',customer->>'contract_number',
        'contract_id',customer->>'contract_id','contract_version',customer->>'contract_version',
        'contract_source','sales','contract_title','Договор продажи');
    IF nullif(customer->>'buyer_unp','') IS NOT NULL THEN
        buyer := buyer || jsonb_build_object('counterparty_unp',customer->>'buyer_unp');
    END IF;
    advance_dims := buyer || jsonb_build_object('settlement_document','customer-advance:fx:'||(value->>'invoice_id'));
    debt_dims := buyer || jsonb_build_object('settlement_document','sales:document:'||(value->>'invoice_id'));
    SELECT array_agg(c.entry_id ORDER BY b.ordinality),array_agg(c.nominal ORDER BY b.ordinality),
           array_agg(c.book ORDER BY b.ordinality)
       INTO ids,nominal,books
       FROM accounting.fx_shipment_advance_claims(value) c
       JOIN jsonb_array_elements(value->'advance_sources') WITH ORDINALITY b
         ON b.value->'entry_id'=to_jsonb(c.entry_id)
       WHERE c.nominal>0;
    FOR row IN SELECT r.value FROM jsonb_array_elements(value->'lines') WITH ORDINALITY r ORDER BY r.ordinality
    LOOP
        detail := jsonb_build_object('line_no',row->>'line_no','service_id',row->>'service_id',
            'service_code',row->>'service_code','vat_rate',row->>'vat_rate','vat_basis',row->>'vat_basis');
        needed := (row->>'advance_applied')::numeric*100;
        credited := 0;
        WHILE needed>0 LOOP
            IF ids[next_claim] IS NULL THEN
                RAISE check_violation USING MESSAGE = 'Foreign service journal exhausts its bank receipts';
            END IF;
            SELECT src->'rate' INTO STRICT rate_fact FROM jsonb_array_elements(value->'advance_sources') src
               WHERE (src->>'entry_id')::integer=ids[next_claim];
            share := least(needed,nominal[next_claim]);
            carried := accounting.fx_shipment_share(books[next_claim],share,nominal[next_claim]);
            rate := (rate_fact->>'rate')::numeric;
            scale := (rate_fact->>'rate_scale')::integer;
            converted := accounting.fx_shipment_share(rate,share,scale);
            ledger := ledger || sales.foreign_service_ledger_line(advance_account,'debit',converted,advance_dims,
                currency_code,share,rate,scale,(rate_fact->>'rate_date')::date,rate_fact->>'rate_source');
            delta := carried-converted;
            IF delta<>0 THEN
                ledger := ledger || sales.foreign_service_ledger_line(advance_account,
                    CASE WHEN delta>0 THEN 'debit' ELSE 'credit' END,abs(delta),advance_dims);
            END IF;
            IF carried>0 THEN
                ledger := ledger || sales.foreign_service_ledger_line(revenue,'credit',carried,detail);
            END IF;
            credited := credited+carried;
            needed := needed-share;
            nominal[next_claim] := nominal[next_claim]-share;
            books[next_claim] := books[next_claim]-carried;
            IF nominal[next_claim]=0 THEN next_claim := next_claim+1; END IF;
        END LOOP;
        delta := (row->>'advance_applied_byn')::numeric*100-credited;
        IF delta<>0 THEN
            ledger := ledger || sales.foreign_service_ledger_line(advance_account,
                CASE WHEN delta>0 THEN 'debit' ELSE 'credit' END,abs(delta),advance_dims)
                || sales.foreign_service_ledger_line(revenue,
                CASE WHEN delta>0 THEN 'credit' ELSE 'debit' END,abs(delta),detail);
        END IF;
        debt := (row->>'debt')::numeric*100;
        IF debt>0 THEN
            rate_fact := value->'shipment_rate';
            rate := (rate_fact->>'official_rate')::numeric;
            scale := (rate_fact->>'scale')::integer;
            converted := accounting.fx_shipment_share(rate,debt,scale);
            ledger := ledger || sales.foreign_service_ledger_line(settings->>'buyer_account','debit',converted,debt_dims,
                currency_code,debt,rate,scale,(rate_fact->>'date')::date,'NBRB:'||(rate_fact->>'audit_id'));
            IF converted>0 THEN
                ledger := ledger || sales.foreign_service_ledger_line(revenue,'credit',converted,detail);
            END IF;
        END IF;
        vat := (row->>'vat_byn')::numeric*100;
        IF vat>0 THEN
            ledger := ledger || sales.foreign_service_ledger_line(settings->>'vat_revenue_account','debit',vat,detail)
                || sales.foreign_service_ledger_line(settings->>'vat_payable_account','credit',vat,detail);
        END IF;
    END LOOP;
    IF ids[next_claim] IS NOT NULL THEN
        RAISE check_violation USING MESSAGE = 'Foreign service journal does not consume the declared advance';
    END IF;
    RETURN ledger;
END $$;

CREATE FUNCTION sales.verify_first_foreign_service_posting(act sales.service_performance)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    inv sales.deal_document;
    entry accounting.entry;
    policy accounting.policy;
    company integer := act.organization_id;
    input jsonb := act.snapshot::jsonb->'command';
    result jsonb := act.snapshot::jsonb->'result';
    value jsonb := act.snapshot::jsonb->'foreign_valuation';
    posting jsonb := act.snapshot::jsonb->'posting_document';
    performed date := (input->>'performed_on')::date;
    currency_code text;
    customer jsonb;
    buyer jsonb;
    commercial jsonb;
    actual jsonb;
    settlement_accounts text[];
    settings jsonb;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE check_violation USING MESSAGE = 'Foreign service requires READ COMMITTED';
    END IF;
    PERFORM 1 FROM accounting.organization WHERE id=company FOR UPDATE;
    SELECT * INTO inv FROM sales.deal_document WHERE id=act.document_id FOR UPDATE;
    SELECT * INTO entry FROM accounting.entry WHERE id=act.entry_id FOR UPDATE;
    currency_code := inv.snapshot_json->>'currency';
    IF (currency_code IN ('USD','EUR')) IS NOT TRUE
       OR inv.version IS DISTINCT FROM act.document_version OR inv.content_sha256 IS DISTINCT FROM act.content_sha256
       OR EXISTS (SELECT 1 FROM jsonb_array_elements(inv.snapshot_json::jsonb->'lines') l
           WHERE l->>'line_kind' IS DISTINCT FROM 'service' OR l ? 'sku_code')
       OR jsonb_typeof(value) IS DISTINCT FROM 'object' OR (act.id ~ '^[a-f0-9-]{36}$') IS NOT TRUE
       OR (act.request_key ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$') IS NOT TRUE
       OR length(btrim(act.act_number)) NOT BETWEEN 1 AND 80
       OR (input->>'performed_on' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$') IS NOT TRUE
       OR coalesce(length(btrim(input->>'evidence')),0) NOT BETWEEN 3 AND 500
       OR input IS DISTINCT FROM jsonb_build_object('expected_version',act.document_version,
           'expected_content_sha256',act.content_sha256,'act_number',act.act_number,'request_key',act.request_key,
           'lines',input->'lines','performed_on',performed,'evidence',input->>'evidence')
       OR encode(sha256(convert_to(sales.invoice_original_json(input::json),'UTF8')),'hex') IS DISTINCT FROM act.request_digest
       OR entry.organization_id IS DISTINCT FROM company OR entry.operation IS DISTINCT FROM 'customer_service_sale'
       OR entry.rule_version IS DISTINCT FROM 'customer-service-sale-fx-v1'
       OR entry.source IS DISTINCT FROM 'sales:service-performance:'||act.id OR entry.source_version<>1
       OR entry.opening OR entry.correction_of IS NOT NULL OR entry.document_date<>performed
       OR entry.operation_date<>performed OR entry.posting_date<>performed
       OR entry.explanation IS DISTINCT FROM 'Акт '||act.act_number||'. '||(input->>'evidence')
       OR NOT EXISTS (SELECT 1 FROM accounting.entry_transaction t WHERE t.entry_id=act.entry_id
                      AND t.root_transaction=txid_current())
       OR EXISTS (SELECT 1 FROM accounting.period WHERE organization_id=company AND closed
                   AND month>=to_char(performed,'YYYY-MM')) THEN
        RAISE check_violation USING MESSAGE = 'Foreign service receipt requires its exact act and open ledger transaction';
    END IF;
    PERFORM accounting.verify_first_foreign_service_value_for_post(company,inv.id,performed,input->'lines',value,entry.id);
    SELECT * INTO policy FROM accounting.policy WHERE id=(value->>'policy_id')::integer;
    settings := policy.document_posting::jsonb->'sales';
    settlement_accounts := ARRAY[settings->>'buyer_account',policy.currency_revaluation->>'customer_advance_account'];
    customer := value->'transaction_basis';
    buyer := jsonb_build_object('counterparty',customer->>'buyer_name','counterparty_id',customer->>'buyer_id',
        'contract',customer->>'contract_number','contract_id',customer->>'contract_id',
        'contract_version',customer->>'contract_version','contract_source','sales','contract_title','Договор продажи');
    IF nullif(customer->>'buyer_unp','') IS NOT NULL THEN
        buyer := buyer || jsonb_build_object('counterparty_unp',customer->>'buyer_unp');
    END IF;
    SELECT jsonb_agg(r.value-ARRAY['advance_applied','advance_applied_byn','debt','debt_byn','gross_byn','net_byn','vat_byn']
                    ORDER BY r.ordinality)
        INTO commercial FROM jsonb_array_elements(value->'lines') WITH ORDINALITY r;
    IF act.snapshot::jsonb->'buyer_dimensions' IS DISTINCT FROM buyer
       OR entry.policy_id IS DISTINCT FROM policy.id
       OR result IS DISTINCT FROM jsonb_build_object('id',act.id,'document_id',inv.id,'entry_id',entry.id,
           'act_number',act.act_number,'performed_on',performed,'currency',currency_code,'lines',commercial,
           'totals',jsonb_build_object('net',value->'totals'->'net','tax',value->'totals'->'tax','gross',value->'totals'->'gross'),
           'valuation_totals',value->'totals') THEN
        RAISE check_violation USING MESSAGE = 'Foreign service act totals and analytics must match the calculated basis';
    END IF;
    IF EXISTS (
        SELECT 1 FROM accounting.line l WHERE l.entry_id=entry.id AND (l.cash OR l.quantity IS NOT NULL
            OR l.cash_activity IS NOT NULL OR (l.amount<=0 AND (l.currency='BYN' OR l.original_amount<=0))
            OR NOT EXISTS (
                SELECT 1 FROM accounting.account a WHERE a.id=l.account_id AND a.organization_id=company
                AND a.code=l.account_code AND l.account_title=a.title AND l.category=a.category
                AND a.id=(SELECT p.id FROM accounting.account p WHERE p.organization_id=company AND p.code=l.account_code
                          AND p.valid_from<=performed ORDER BY p.valid_from DESC,p.id DESC LIMIT 1)
                AND NOT a.cash AND NOT a.quantity_tracking
                AND a.category=CASE l.account_code
                  WHEN settlement_accounts[1] THEN 'asset' WHEN settlement_accounts[2] THEN 'liability'
                  WHEN settings->>'vat_payable_account' THEN 'liability' ELSE 'income' END
                AND (l.currency='BYN' OR a.currency_tracking)
                AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements_text(a.required_dimensions::jsonb) dim
                                WHERE NOT (l.dimensions::jsonb ? dim))
            )
        )
    ) THEN
        RAISE check_violation USING MESSAGE = 'Foreign service journal requires the effective accounts and analytics';
    END IF;
    SELECT jsonb_agg(jsonb_build_array(account_code,side,amount,dimensions,currency,original_amount,
          rate,rate_scale,rate_date,rate_source) ORDER BY id) INTO actual FROM accounting.line WHERE entry_id=entry.id;
    IF actual IS NULL OR jsonb_array_length(actual) NOT BETWEEN 1 AND 1000 OR actual IS DISTINCT FROM
          sales.expected_first_foreign_service_ledger(value,settings,settlement_accounts[2]) THEN
        RAISE check_violation USING MESSAGE = 'Foreign service journal must exactly match its approved valuation';
    END IF;
    IF jsonb_typeof(posting) IS DISTINCT FROM 'object'
       OR entry.digest IS DISTINCT FROM accounting.financial_sha(posting)
       OR accounting.posting_body_projection(accounting.financial_posting_body(entry.id),false)
          IS DISTINCT FROM accounting.posting_body_projection(posting,false) THEN
        RAISE check_violation USING MESSAGE = 'Foreign service journal digest does not match its recorded posting document';
    END IF;
END $$;

CREATE CONSTRAINT TRIGGER require_foreign_service_performance AFTER INSERT ON accounting.entry
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.rule_version='customer-service-sale-fx-v1')
EXECUTE FUNCTION sales.require_service_performance();
