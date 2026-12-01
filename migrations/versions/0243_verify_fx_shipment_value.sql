-- Reuse the installed immutable-quantity and frozen-price calculation.
-- The old BYN entry point and its callers retain their original definition.
DO $install$
DECLARE
  definition text := pg_get_functiondef('accounting.frozen_shipment_commercial(integer,integer)'::regprocedure);
  signature constant text := 'accounting.frozen_shipment_commercial(org integer, act_key integer)';
BEGIN
  IF strpos(definition, signature)=0
     OR strpos(definition, 'requires its exact issued BYN invoice')=0
     OR cardinality(string_to_array(definition, 'IS DISTINCT FROM ''BYN'''))<>3 THEN
    RAISE EXCEPTION 'Unexpected frozen invoice calculation baseline';
  END IF;
  EXECUTE replace(replace(replace(definition, signature,
      'accounting.frozen_shipment_commercial_for_currency(org integer, act_key integer, expected_currency text)'),
      'IS DISTINCT FROM ''BYN''', 'IS DISTINCT FROM expected_currency'),
      'requires its exact issued BYN invoice', 'requires its exact issued invoice in the selected currency');
END
$install$;

CREATE FUNCTION accounting.fx_shipment_share(amount numeric, share numeric, total numeric)
RETURNS numeric LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
AS $$ SELECT CASE WHEN total=0 THEN 0 ELSE div(2*amount*share+total, 2*total) END $$;

-- The quote cache stores Decimal's 28 significant digits (nearest, ties to even).
-- Check the distance to the exact ratio without rounding it to a BYN amount.
CREATE FUNCTION accounting.fx_shipment_normalized_rate(official numeric, scale int, shown numeric)
RETURNS boolean LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE AS $$
DECLARE
  exponent int;
  magnitude numeric;
  quantum numeric;
  distance numeric;
BEGIN
  IF official<=0 OR official>='Infinity'::numeric OR scale<=0 OR shown<=0 OR shown>='Infinity'::numeric THEN
    RETURN false;
  END IF;
  exponent := floor(log(10::numeric,official/scale))::int;
  magnitude := ('1e'||exponent)::numeric;
  IF official<magnitude*scale THEN
    exponent := exponent-1;
  ELSIF official>=magnitude*scale*10 THEN
    exponent := exponent+1;
  END IF;
  quantum := ('1e'||(exponent-27))::numeric;
  distance := 2*abs(official-shown*scale);
  RETURN mod(shown,quantum)=0 AND
     (distance<scale*quantum OR (distance=scale*quantum AND mod(div(shown,quantum),2)=0));
END
$$;

CREATE FUNCTION accounting.verify_fx_shipment_value(org int, act_key int, review jsonb)
RETURNS void LANGUAGE plpgsql STABLE AS $$
DECLARE
  act wms.physical_shipment_act;
  invoice sales.deal_document;
  signed sales.invoice_issuance_receipt;
  package sales.document_package;
  contract sales.deal_document;
  policy accounting.policy;
  currency_code text;
  fx jsonb;
  frozen record;
  step wms.physical_shipment_act;
  source accounting.bank_import_receipt;
  proof jsonb;
  seen jsonb;
  quote public.audit_log;
  first_day date;
  last_day date;
  rate numeric;
  scale int;
  original numeric := 0;
  book numeric := 0;
  gross numeric;
  applied numeric;
  carried numeric;
  gross_prefix numeric;
  advance_prefix numeric;
  book_prefix numeric;
  line_advance numeric;
  line_book numeric;
  line_debt numeric;
  line_debt_byn numeric;
  line_gross_byn numeric;
  line_net_byn numeric;
  line_count int;
  review_line_index int := 0;
  issued_line jsonb;
  issued_quantity numeric;
  prior_quantity numeric;
  debt_before numeric;
  debt_byn_total numeric;
  net_byn_total numeric;
  net_total numeric;
  source_count int := 0;
  act_count int := 0;
  before_amount numeric;
  before_debt numeric;
  debt_key text;
  gross_key text;
  previous_gross jsonb := '{}';
  daily_debt jsonb := '{}';
BEGIN
  SELECT * INTO STRICT act FROM wms.physical_shipment_act WHERE id=act_key AND organization_id=org;
  SELECT d.* INTO STRICT invoice FROM sales.deal_document d
    JOIN sales.deal_ownership o ON o.deal_id=d.deal_id AND o.organization_id=org
   WHERE d.id=act.document_id AND d.kind='invoice';
  SELECT * INTO STRICT signed FROM sales.invoice_issuance_receipt WHERE document_id=invoice.id;
  SELECT * INTO STRICT package FROM sales.document_package WHERE invoice_id=invoice.id AND deal_id=invoice.deal_id;
  SELECT * INTO STRICT contract FROM sales.deal_document WHERE id=package.contract_id AND deal_id=invoice.deal_id;
  SELECT * INTO STRICT policy FROM (
    SELECT * FROM accounting.policy WHERE organization_id=org AND effective_from<=act.operation_date
    ORDER BY effective_from DESC,id DESC LIMIT 1
  ) effective;

  currency_code := invoice.snapshot_json->>'currency';
  fx := policy.currency_revaluation::jsonb;
  IF (currency_code IN ('USD','EUR')) IS NOT TRUE
     OR (invoice.status IN ('issued','posted')) IS NOT TRUE OR invoice.superseded_by_id IS NOT NULL
     OR invoice.snapshot_json->>'issuance_mode' IS DISTINCT FROM 'erp_issuance_v1'
     OR invoice.snapshot_json->>'document_id' IS DISTINCT FROM invoice.id::text
     OR invoice.snapshot_json->>'version' IS DISTINCT FROM invoice.version::text
     OR invoice.amount IS DISTINCT FROM (invoice.snapshot_json->>'amount')::numeric
     OR signed.organization_id IS DISTINCT FROM org OR signed.deal_id IS DISTINCT FROM invoice.deal_id
     OR signed.actor IS DISTINCT FROM invoice.issued_by
     OR signed.document_version IS DISTINCT FROM act.document_version
     OR signed.content_sha256 IS DISTINCT FROM act.content_sha256
     OR signed.content_sha256 IS DISTINCT FROM encode(sha256(convert_to(invoice.original_html,'UTF8')),'hex')
     OR signed.snapshot_digest IS DISTINCT FROM
         encode(sha256(convert_to(sales.invoice_original_json(invoice.snapshot_json),'UTF8')),'hex')
     OR (SELECT count(*) FROM sales.document_package WHERE invoice_id=invoice.id)<>1
     OR contract.kind IS DISTINCT FROM 'contract' OR contract.superseded_by_id IS NOT NULL
     OR (contract.status IN ('issued','posted','paid')) IS NOT TRUE OR contract.issued_at IS NULL
     OR contract.content_sha256 IS DISTINCT FROM encode(sha256(convert_to(contract.original_html,'UTF8')),'hex')
     OR package.original_html IS DISTINCT FROM invoice.original_html
          || '<div style="page-break-before:always"></div>' || contract.original_html
     OR package.content_sha256 IS DISTINCT FROM encode(sha256(convert_to(package.original_html,'UTF8')),'hex')
     OR invoice.snapshot_json->'seller'->>'unp' IS DISTINCT FROM contract.snapshot_json->'seller'->>'unp'
     OR invoice.snapshot_json->'seller'->>'name' IS DISTINCT FROM contract.snapshot_json->'seller'->>'name'
     OR invoice.snapshot_json->'party'->>'legal_entity_id'
          IS DISTINCT FROM contract.snapshot_json->'party'->>'legal_entity_id'
     OR invoice.snapshot_json->'party'->>'branch_id' IS DISTINCT FROM contract.snapshot_json->'party'->>'branch_id'
     OR invoice.snapshot_json->'party'->>'legal_entity_id' IS DISTINCT FROM invoice.snapshot_json->'buyer'->>'counterparty_id'
     OR NOT policy.normative_verified OR jsonb_typeof(fx) IS DISTINCT FROM 'object'
     OR review->>'currency' IS DISTINCT FROM currency_code
     OR review->>'organization_id' IS DISTINCT FROM org::text
     OR review->>'act_id' IS DISTINCT FROM act.id::text
     OR review->>'act_digest' IS DISTINCT FROM act.digest
     OR review->>'operation_date' IS DISTINCT FROM to_char(act.operation_date,'YYYY-MM-DD')
     OR review->>'policy_id' IS DISTINCT FROM policy.id::text
     OR review->>'invoice_id' IS DISTINCT FROM invoice.id::text
     OR review->>'invoice_version' IS DISTINCT FROM invoice.version::text
     OR review->>'invoice_sha256' IS DISTINCT FROM invoice.content_sha256
     OR review->'issuance_receipt' IS DISTINCT FROM jsonb_build_object(
        'document_id',signed.document_id,'request_key',signed.request_key,'request_hash',signed.request_hash,
        'snapshot_digest',signed.snapshot_digest)
     OR review->'transaction_basis' IS DISTINCT FROM jsonb_build_object(
        'status','verified','package_id',package.id,'package_sha256',package.content_sha256,
        'contract_id',contract.id,'contract_version',contract.version,'contract_number',contract.number,
        'contract_sha256',contract.content_sha256,
        'buyer_id',(invoice.snapshot_json->'buyer'->>'counterparty_id')::int,
        'buyer_name',invoice.snapshot_json->'buyer'->>'name','buyer_unp',invoice.snapshot_json->'buyer'->>'unp')
     OR jsonb_typeof(review->'advance_sources') IS DISTINCT FROM 'array'
     OR jsonb_typeof(review->'earlier_acts') IS DISTINCT FROM 'array'
     OR jsonb_typeof(review->'lines') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'Foreign shipment valuation requires its exact commercial originals';
  END IF;

  IF EXISTS (
    SELECT 1 FROM accounting.shipment_accounting_receipt r JOIN wms.physical_shipment_act a
      ON r.source='wms:physical-shipment:'||a.organization_id||':'||a.source_key
    WHERE a.organization_id=org AND a.document_id=invoice.id AND a.id<=act.id AND r.organization_id=org
  ) OR EXISTS (
    SELECT 1 FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
    WHERE e.organization_id=org AND l.dimensions->>'settlement_document' IN
      ('sales:document:'||invoice.id,'customer-advance:'||invoice.id)
  ) THEN
    RAISE EXCEPTION 'Foreign shipment has existing settlement or shipment history';
  END IF;

  SELECT operation_date INTO first_day FROM wms.physical_shipment_act
   WHERE organization_id=org AND document_id=invoice.id AND id<=act.id ORDER BY id LIMIT 1;
  IF first_day < (invoice.snapshot_json->>'document_date')::date THEN
    RAISE EXCEPTION 'Foreign shipment cannot precede its issued invoice';
  END IF;
  FOR source IN SELECT b.* FROM accounting.bank_import_receipt b
    JOIN accounting.entry e ON e.id=b.entry_id AND e.organization_id=org AND e.rule_version='bank-fx-v1'
   WHERE b.organization_id=org AND b.command->>'advance_invoice_id'=invoice.id::text
   ORDER BY b.posting_date,b.entry_id
  LOOP
    proof := source.snapshot::jsonb->'foreign_settlement';
    seen := review->'advance_sources'->source_count;
    IF source.posting_date>first_day OR source.settlement_account IS DISTINCT FROM fx->>'customer_advance_account'
       OR proof->'source'->>'currency' IS DISTINCT FROM currency_code
       OR proof->'customer_advance'->>'invoice_version' IS DISTINCT FROM invoice.version::text
       OR proof->'customer_advance'->>'invoice_sha256' IS DISTINCT FROM invoice.content_sha256
       OR proof->'customer_advance'->>'package_id' IS DISTINCT FROM package.id::text
       OR proof->'customer_advance'->>'package_sha256' IS DISTINCT FROM package.content_sha256
       OR proof->'customer_advance'->>'contract_version' IS DISTINCT FROM contract.version::text
       OR proof->'customer_advance'->>'contract_id' IS DISTINCT FROM contract.id::text
       OR seen->'entry_id' IS DISTINCT FROM to_jsonb(source.entry_id)
       OR jsonb_typeof(seen->'amount') IS DISTINCT FROM 'string'
       OR jsonb_typeof(seen->'book_byn') IS DISTINCT FROM 'string'
       OR seen->>'digest' IS DISTINCT FROM source.digest
       OR seen->>'date' IS DISTINCT FROM to_char(source.posting_date,'YYYY-MM-DD')
       OR (seen->>'amount')::numeric IS DISTINCT FROM source.amount
       OR (seen->>'book_byn')::numeric IS DISTINCT FROM (proof->>'allocated_book_amount')::numeric
       OR seen->'rate' IS DISTINCT FROM source.command::jsonb->'rate' THEN
      RAISE EXCEPTION 'Foreign shipment advance differs from its recorded bank origin';
    END IF;
    original := original + source.amount*100;
    book := book + (proof->>'allocated_book_amount')::numeric*100;
    source_count := source_count+1;
  END LOOP;
  IF source_count<>jsonb_array_length(review->'advance_sources') OR original>invoice.amount*100 THEN
    RAISE EXCEPTION 'Foreign shipment advance coverage differs';
  END IF;

  FOR step IN SELECT * FROM wms.physical_shipment_act
    WHERE organization_id=org AND document_id=invoice.id AND id<=act.id ORDER BY id
  LOOP
    IF step.operation_date < last_day THEN
      RAISE EXCEPTION 'Foreign shipment chronology is inconsistent';
    END IF;
    last_day := step.operation_date;
    SELECT sum(gross_byn)*100,count(*) INTO gross,line_count
      FROM accounting.frozen_shipment_commercial_for_currency(org,step.id,currency_code);
    applied := least(gross,original);
    carried := accounting.fx_shipment_share(book,applied,original);
    rate := NULL;
    quote := NULL;
    IF gross>applied THEN
      SELECT * INTO quote FROM public.audit_log
       WHERE action='currency.nbrb.quote'
         AND entity_ref='nbrb:'||currency_code||':'||to_char(step.operation_date,'YYYY-MM-DD')
       ORDER BY id LIMIT 1;
      rate := (quote.detail->>'official_rate')::numeric;
      scale := (quote.detail->>'scale')::int;
      IF quote.actor IS DISTINCT FROM 'nbrb' OR quote.detail->>'currency' IS DISTINCT FROM currency_code
         OR quote.detail->>'date' IS DISTINCT FROM to_char(step.operation_date,'YYYY-MM-DD')
         OR quote.detail->>'source' IS DISTINCT FROM 'NBRB'
         OR (rate>0 AND rate<'Infinity'::numeric AND scale>0) IS NOT TRUE
         OR accounting.fx_shipment_normalized_rate(rate,scale,(quote.detail->>'rate')::numeric) IS NOT TRUE THEN
        RAISE EXCEPTION 'Foreign shipment requires a saved shipment-day rate';
      END IF;
    END IF;
    seen := CASE WHEN step.id=act.id THEN review ELSE review->'earlier_acts'->act_count END;
    IF seen->'act_id' IS DISTINCT FROM to_jsonb(step.id)
       OR seen->'shipment_rate' IS DISTINCT FROM coalesce(quote.detail::jsonb
            || jsonb_build_object('audit_id',quote.id),'null'::jsonb) THEN
      RAISE EXCEPTION 'Foreign shipment rate or act chain differs';
    END IF;
    IF step.id=act.id THEN
      IF act_count<>jsonb_array_length(review->'earlier_acts')
         OR line_count<>jsonb_array_length(review->'lines')
         OR ROW((review->>'advance_before')::numeric*100,(review->>'advance_before_byn')::numeric*100,
                (review->>'advance_remaining')::numeric*100,(review->>'advance_remaining_byn')::numeric*100)
             IS DISTINCT FROM ROW(original,book,original-applied,book-carried) THEN
        RAISE EXCEPTION 'Foreign shipment review is missing rates, lines or balances';
      END IF;
    ELSE
      IF seen->>'date' IS DISTINCT FROM to_char(step.operation_date,'YYYY-MM-DD')
         OR seen->>'digest' IS DISTINCT FROM step.digest
         OR jsonb_typeof(seen->'advance_applied') IS DISTINCT FROM 'string'
         OR jsonb_typeof(seen->'advance_applied_byn') IS DISTINCT FROM 'string'
         OR (seen->>'advance_applied')::numeric*100 IS DISTINCT FROM applied
         OR (seen->>'advance_applied_byn')::numeric*100 IS DISTINCT FROM carried THEN
        RAISE EXCEPTION 'Foreign shipment earlier advance consumption differs';
      END IF;
      act_count := act_count+1;
    END IF;

    gross_prefix := 0;
    advance_prefix := 0;
    book_prefix := 0;
    debt_byn_total := 0;
    net_byn_total := 0;
    net_total := 0;
    SELECT coalesce(sum(value::numeric),0) INTO debt_before FROM jsonb_each_text(daily_debt)
      WHERE starts_with(key,to_char(step.operation_date,'YYYY-MM-DD')||':');
    FOR frozen IN SELECT * FROM accounting.frozen_shipment_commercial_for_currency(org,step.id,currency_code)
        ORDER BY line_no
    LOOP
      gross_key := frozen.line_no::text;
      debt_key := to_char(step.operation_date,'YYYY-MM-DD')||':'||gross_key;
      gross_prefix := gross_prefix+frozen.gross_byn*100;
      line_advance := accounting.fx_shipment_share(applied,gross_prefix,gross)-advance_prefix;
      advance_prefix := advance_prefix+line_advance;
      line_book := accounting.fx_shipment_share(carried,advance_prefix,applied)-book_prefix;
      book_prefix := book_prefix+line_book;
      line_debt := frozen.gross_byn*100-line_advance;
      before_debt := coalesce((daily_debt->>debt_key)::numeric,0);
      line_debt_byn := CASE WHEN line_debt=0 THEN 0 ELSE
        accounting.fx_shipment_share(rate,before_debt+line_debt,scale)
        - accounting.fx_shipment_share(rate,before_debt,scale) END;
      line_gross_byn := line_book+line_debt_byn;
      before_amount := coalesce((previous_gross->>gross_key)::numeric,0);
      line_net_byn := accounting.fx_shipment_share(100,before_amount+line_gross_byn,100+frozen.vat_rate)
        - accounting.fx_shipment_share(100,before_amount,100+frozen.vat_rate);
      previous_gross := jsonb_set(previous_gross, ARRAY[gross_key], to_jsonb(before_amount+line_gross_byn));
      daily_debt := jsonb_set(daily_debt, ARRAY[debt_key],to_jsonb(before_debt+line_debt));
      IF step.id=act.id THEN
        seen := review->'lines'->review_line_index;
        review_line_index := review_line_index+1;
        IF seen->'line_no' IS DISTINCT FROM to_jsonb(frozen.line_no::integer) OR EXISTS (
          SELECT 1 FROM unnest(ARRAY[
            'quantity','previous_quantity','invoice_quantity','net','tax','gross','advance_applied',
            'advance_applied_byn','debt','debt_byn','gross_byn','net_byn','vat_byn','vat_rate'
          ]) f(name)
          WHERE jsonb_typeof(seen->f.name) IS DISTINCT FROM 'string'
             OR (seen->>f.name ~ CASE WHEN f.name='vat_rate' THEN '^[0-9]{1,3}([.][0-9]{1,4})?$'
                                      ELSE '^[0-9]{1,18}([.][0-9]{1,2})?$' END) IS NOT TRUE
        ) THEN
          RAISE EXCEPTION 'Foreign shipment line review order or types differ';
        END IF;
        SELECT row INTO STRICT issued_line FROM jsonb_array_elements(invoice.snapshot_json::jsonb->'lines') row
          WHERE row->>'line_no'=gross_key;
        SELECT sum(p.qty) FILTER (WHERE a.id=act.id),
               coalesce(sum(p.qty) FILTER (WHERE a.id<act.id),0)
          INTO issued_quantity,prior_quantity
          FROM wms.physical_shipment_line p JOIN wms.physical_shipment_act a ON a.id=p.act_id
         WHERE a.organization_id=org AND a.document_id=invoice.id AND a.id<=act.id AND p.line_no=frozen.line_no;
        IF seen->>'sku_code' IS DISTINCT FROM issued_line->>'sku_code'
           OR (seen->>'quantity')::numeric IS DISTINCT FROM issued_quantity
           OR (seen->>'previous_quantity')::numeric IS DISTINCT FROM prior_quantity
           OR (seen->>'invoice_quantity')::numeric IS DISTINCT FROM (issued_line->>'qty')::numeric
           OR ROW((seen->>'net')::numeric,(seen->>'tax')::numeric,(seen->>'gross')::numeric,
               (seen->>'advance_applied')::numeric*100,(seen->>'advance_applied_byn')::numeric*100,
               (seen->>'debt')::numeric*100,(seen->>'debt_byn')::numeric*100,
               (seen->>'gross_byn')::numeric*100,(seen->>'net_byn')::numeric*100,
               (seen->>'vat_byn')::numeric*100,(seen->>'vat_rate')::numeric)
           IS DISTINCT FROM
           ROW(frozen.net_byn,frozen.vat_byn,frozen.gross_byn,line_advance,line_book,line_debt,line_debt_byn,
               line_gross_byn,line_net_byn,line_gross_byn-line_net_byn,frozen.vat_rate) THEN
          RAISE EXCEPTION 'Foreign shipment line basis differs from books and originals';
        END IF;
      END IF;
      debt_byn_total := debt_byn_total + line_debt_byn;
      net_byn_total := net_byn_total + line_net_byn;
      net_total := net_total + frozen.net_byn*100;
    END LOOP;
    IF step.id=act.id THEN
      seen := review->'totals';
      IF EXISTS (
        SELECT 1 FROM unnest(ARRAY[
          'net','tax','gross','advance_applied','advance_applied_byn','debt','debt_byn','gross_byn','net_byn','vat_byn'
        ]) f(name)
        WHERE jsonb_typeof(seen->f.name) IS DISTINCT FROM 'string'
           OR (seen->>f.name ~ '^[0-9]{1,18}([.][0-9]{1,2})?$') IS NOT TRUE
      ) THEN
        RAISE EXCEPTION 'Foreign shipment totals have invalid types';
      END IF;
      IF ROW((seen->>'net')::numeric*100,(seen->>'tax')::numeric*100,(seen->>'gross')::numeric*100,
             (seen->>'advance_applied')::numeric*100,(seen->>'advance_applied_byn')::numeric*100,
             (seen->>'debt')::numeric*100,(seen->>'debt_byn')::numeric*100,
             (seen->>'gross_byn')::numeric*100,(seen->>'net_byn')::numeric*100,(seen->>'vat_byn')::numeric*100,
             (review->>'daily_debt_before')::numeric*100,(review->>'daily_debt_after')::numeric*100)
         IS DISTINCT FROM ROW(net_total,gross-net_total,gross,applied,carried,gross-applied,debt_byn_total,
                              carried+debt_byn_total,net_byn_total,carried+debt_byn_total-net_byn_total,
                              debt_before,debt_before+gross-applied) THEN
        RAISE EXCEPTION 'Foreign shipment totals differ from the recorded line basis';
      END IF;
    END IF;
    original := original-applied;
    book := book-carried;
  END LOOP;
END
$$;
