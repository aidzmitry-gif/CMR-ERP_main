-- Each verified settlement leg is assigned from the independent commercial
-- valuation, in the original receipt and invoice row order.
CREATE FUNCTION accounting.fx_shipment_expected_legs(valuation jsonb)
RETURNS TABLE(proof jsonb, currency text, original numeric, book numeric, revenue numeric)
LANGUAGE plpgsql AS $$
DECLARE
  row_fact jsonb;
  source_fact jsonb;
  claims jsonb;
  nominal numeric;
  historical numeric;
  quote jsonb := valuation->'shipment_rate';
  source_quote jsonb;
  fx text := valuation->>'currency';
  unpaid numeric;
  needed numeric;
  units numeric;
  conversion numeric;
  assigned numeric;
  projected numeric;
  identity jsonb;
  base jsonb;
  i integer := 1;
BEGIN
  SELECT coalesce(jsonb_agg(jsonb_build_object('source',s.value,'original',c.nominal,'book',c.book)
             ORDER BY s.ord),'[]'::jsonb)
    INTO claims
    FROM accounting.fx_shipment_advance_claims(valuation) c
    JOIN jsonb_array_elements(valuation->'advance_sources') WITH ORDINALITY s(value,ord)
      ON (s.value->>'entry_id')::int=c.entry_id
    WHERE c.nominal>0;
  IF jsonb_array_length(claims)>0 THEN
    source_fact := claims->0->'source';
    nominal := (claims->0->>'original')::numeric;
    historical := (claims->0->>'book')::numeric;
  END IF;
  FOR row_fact IN SELECT value FROM jsonb_array_elements(valuation->'lines') LOOP
    unpaid := (row_fact->>'debt')::numeric*100;
    IF unpaid>0 THEN
      identity := jsonb_build_object('role','receivable','invoice_line',row_fact->'line_no','rate_audit_id',quote->'audit_id');
      conversion := accounting.fx_shipment_share((quote->>'official_rate')::numeric,unpaid,(quote->>'scale')::numeric);
      projected := (row_fact->>'debt_byn')::numeric*100;
      proof := identity; currency := fx; original := unpaid; book := conversion; revenue := projected;
      RETURN NEXT;
      IF projected<>conversion THEN
        original := NULL; currency := 'BYN'; book := projected-conversion; revenue := 0;
        proof := identity||jsonb_build_object('carrying_currency',fx,'carry_kind','shipment_conversion',
                                     'carry_byn',round(book/100,2)::text);
        RETURN NEXT;
      END IF;
    END IF;

    needed := (row_fact->>'advance_applied')::numeric*100;
    IF needed=0 THEN
      CONTINUE;
    END IF;
    assigned := 0;
    base := jsonb_build_object('role','customer_advance','invoice_line',row_fact->'line_no');
    WHILE needed>0 LOOP
      IF nominal IS NULL OR nominal<=0 THEN
        RAISE EXCEPTION 'Foreign shipment expected legs exceed confirmed advances';
      END IF;
      units := least(needed,nominal);
      projected := accounting.fx_shipment_share(historical,units,nominal);
      assigned := assigned+projected;
      source_quote := source_fact->'rate';
      conversion := accounting.fx_shipment_share((source_quote->>'rate')::numeric,units,(source_quote->>'rate_scale')::numeric);
      identity := base||jsonb_build_object('bank_entry_id',source_fact->'entry_id','bank_receipt_digest',source_fact->'digest');
      proof := identity; currency := fx; original := units; book := conversion; revenue := projected;
      RETURN NEXT;
      IF projected<>conversion THEN
        original := NULL; currency := 'BYN'; book := projected-conversion; revenue := 0;
        proof := identity||jsonb_build_object('carrying_currency',fx,'carry_kind','receipt_conversion',
                                    'carry_byn',round(book/100,2)::text);
        RETURN NEXT;
      END IF;
      needed := needed-units;
      nominal := nominal-units;
      historical := historical-projected;
      IF nominal=0 THEN
        source_fact := claims->i->'source';
        nominal := (claims->i->>'original')::numeric;
        historical := (claims->i->>'book')::numeric;
        i := i+1;
      END IF;
    END LOOP;
    projected := (row_fact->>'advance_applied_byn')::numeric*100-assigned;
    IF projected<>0 THEN
      original := NULL; currency := 'BYN'; book := projected; revenue := projected;
      proof := base||jsonb_build_object('carrying_currency',fx,'carry_kind','advance_pool_allocation',
                               'carry_byn',round(book/100,2)::text);
      RETURN NEXT;
    END IF;
  END LOOP;
END
$$;

-- Read attribution only from the accepted page and the exact ledger ordinal.
-- The insert guard independently checks the page's evidence and immutability.
CREATE FUNCTION accounting.fx_shipment_carry_currency(e accounting.entry,l accounting.line)
RETURNS text LANGUAGE sql STABLE AS $$
  SELECT f->>'carrying_currency'
  FROM accounting.shipment_accounting_receipt r
  JOIN accounting.source_control c ON (c.organization_id,c.source,c.version,c.entry_id)
                                  =(r.organization_id,r.source,1,r.anchor_entry_id)
  CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'pages') p
  CROSS JOIN LATERAL jsonb_array_elements(p->'foreign_line_basis') f
  WHERE l.currency='BYN' AND e.id=l.entry_id AND starts_with(e.rule_version,'fx-shipment-v1:')
    AND r.organization_id=e.organization_id AND r.command->>'format'='fx-shipment-v1'
    AND (r.source=e.source OR starts_with(e.source,r.source||':part:'))
    AND p->'entry_id'=to_jsonb(e.id) AND p->>'digest'=e.digest
    AND f ? 'carry_kind'
    AND f->'line_number'=to_jsonb((SELECT count(*) FROM accounting.line WHERE entry_id=e.id AND id<=l.id))
$$;

DO $install$
DECLARE
  orig text := pg_get_functiondef('accounting.validate_foreign_shipment_receipt(integer)'::regprocedure);
  validator text := orig;
  bank text := pg_get_functiondef('accounting.foreign_bank_position_at_entry(accounting.entry,accounting.line,text)'::regprocedure);
  vat_predecessor constant text := 'AND l.account_code IN (revenue_code,vat_revenue_code,vat_code)';
  start_at integer;
  end_at integer;
  benefit constant text := 'IF page_line.cash OR page_line.cash_activity IS NOT NULL OR page_line.amount<=0';
  byn_branch constant text := 'ELSIF page_line.currency=''BYN'' AND page_line.original_amount IS NULL';
  exact_settle constant text := E'  IF EXISTS (\n    WITH expected AS (\n      SELECT (v->>''line_no'')::int AS invoice_line';
  draft_cte constant text := E'  IF EXISTS (\n    WITH expected AS (\n      SELECT jsonb_build_object(''role'',x.role';
  old_pair constant text := E'  IF EXISTS (\n\n    WITH source_claim AS (';
  prior_cost constant text := '  PERFORM accounting.validate_shipment_costs(r.id);';
  old_official constant text := $official$jsonb_build_object('original_amount',v->'debt','official_conversion_byn',v->'debt_byn',
                             'conversion_carry_byn','0.00')$official$;
  old_bank constant text := $bank$          line.currency=currency_code$bank$;
BEGIN
  IF cardinality(string_to_array(validator,benefit))<>2
     OR cardinality(string_to_array(validator,byn_branch))<>2
     OR cardinality(string_to_array(validator,old_official))<>2
     OR cardinality(string_to_array(validator,vat_predecessor))<>2
     OR cardinality(string_to_array(bank,old_bank))<>2 THEN
    RAISE EXCEPTION 'Unexpected foreign shipment rounding baseline';
  END IF;
  EXECUTE replace(orig,'accounting.validate_foreign_shipment_receipt(receipt_id integer)',
      'accounting.validate_foreign_shipment_without_rounding(receipt_id integer)');
  EXECUTE replace(bank,old_bank,old_bank||E'\n          OR accounting.fx_shipment_carry_currency(history,line)=currency_code');
  validator := replace(validator,benefit,$zero$IF page_line.cash OR page_line.cash_activity IS NOT NULL OR page_line.amount<0
         OR (page_line.amount=0 AND (page_line.currency=currency_code AND page_line.original_amount>0) IS NOT TRUE)$zero$);
  validator := replace(validator,byn_branch,$carry$ELSIF page_line.currency='BYN' AND proof_line ? 'carry_kind' THEN
        IF page_line.original_amount IS NOT NULL OR page_line.rate IS NOT NULL OR page_line.rate_scale IS NOT NULL
           OR page_line.rate_date IS NOT NULL OR page_line.rate_source IS NOT NULL OR page_line.quantity IS NOT NULL
           OR proof_line->>'carrying_currency' IS DISTINCT FROM currency_code
           OR (SELECT count(*) FROM jsonb_array_elements(page->'foreign_line_basis') f
                 WHERE f->'line_number'=to_jsonb(k))<>1 THEN
          RAISE EXCEPTION 'Foreign shipment carrying line has invalid currency evidence';
        END IF;
        IF proof_line->>'role'='customer_advance' AND page_line.account_code=advance_code
           AND page_line.dimensions::jsonb=dims||jsonb_build_object('settlement_document','customer-advance:fx:'||act.document_id) THEN
          account_category := 'liability';
        ELSIF proof_line->>'role'='receivable' AND page_line.account_code=buyer_code
           AND page_line.dimensions::jsonb=dims||jsonb_build_object('settlement_document','sales:document:'||act.document_id) THEN
          account_category := 'asset';
        ELSE
          RAISE EXCEPTION 'Foreign shipment carrying line has no matching settlement position';
        END IF;
      $carry$||byn_branch);
  validator := replace(validator,
      $old$AND page_line.side=(CASE WHEN page_line.account_code=vat_revenue_code THEN 'debit' ELSE 'credit' END)$old$,
      $new$AND (page_line.account_code=revenue_code OR page_line.side=
                  CASE WHEN page_line.account_code=vat_revenue_code THEN 'debit' ELSE 'credit' END)$new$);
  validator := replace(validator,$old$AND currency=currency_code) THEN$old$,
      $new$AND currency=currency_code)
            +(SELECT count(*) FROM jsonb_array_elements(page->'foreign_line_basis') f WHERE f ? 'carry_kind') THEN$new$);
  validator := replace(validator,$old$SELECT account_code,sum(amount) AS amount,sum(original_amount) AS nominal FROM lines$old$,
      $new$SELECT account_code,sum(CASE WHEN side='debit' THEN amount ELSE -amount END) AS amount,
          sum(original_amount) AS nominal FROM lines$new$);
  validator := replace(validator,$old$sum(l.amount) FILTER (WHERE l.account_code=revenue_code)$old$,
      $new$sum(CASE WHEN l.side='credit' THEN l.amount ELSE -l.amount END) FILTER (WHERE l.account_code=revenue_code)$new$);

  start_at := strpos(validator,exact_settle);
  end_at := strpos(validator,draft_cte);
  IF start_at=0 OR end_at<=start_at THEN
    RAISE EXCEPTION 'Unexpected foreign settlement line baseline';
  END IF;
  validator := left(validator,start_at-1)||$legs$
  IF EXISTS (
    WITH expected AS (
      SELECT proof,currency,original,book FROM accounting.fx_shipment_expected_legs(valuation)
    ), actual AS (
      SELECT f-'line_number' AS proof,l->>'currency' AS currency,
        (l->>'original_amount')::numeric*100 AS original,
        (CASE WHEN l->>'side'='debit' THEN 1 ELSE -1 END)*(l->>'amount')::numeric*100 AS book
      FROM jsonb_array_elements(snapshot->'pages') p
      CROSS JOIN LATERAL jsonb_array_elements(p->'foreign_line_basis') f
      CROSS JOIN LATERAL (SELECT p->'posting'->'lines'->((f->>'line_number')::int-1) AS l) payload
    )
    (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
    UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
  ) THEN
    RAISE EXCEPTION 'Foreign shipment settlement attribution differs by invoice line, advance or carrying value';
  END IF;

  IF EXISTS (
    WITH expected AS (
      SELECT revenue_code AS account,
         jsonb_build_object('vat_rate',v->'vat_rate','vat_basis','Выпущенный счёт') AS dimensions,
         leg.revenue AS signed_credit
      FROM accounting.fx_shipment_expected_legs(valuation) leg
      JOIN LATERAL jsonb_array_elements(valuation->'lines') v ON v->'line_no'=leg.proof->'invoice_line'
      WHERE leg.revenue<>0
      UNION ALL
      SELECT tax.account,jsonb_build_object('vat_rate',v->'vat_rate','vat_basis','Выпущенный счёт'),
         tax.sign*(v->>'vat_byn')::numeric*100
      FROM jsonb_array_elements(valuation->'lines') v
      CROSS JOIN LATERAL (VALUES (vat_revenue_code,-1),(vat_code,1)) tax(account,sign)
      WHERE (v->>'vat_byn')::numeric>0
    ), actual AS (
      SELECT l.account_code,l.dimensions::jsonb,
         (CASE WHEN l.side='credit' THEN 1 ELSE -1 END)*l.amount*100 AS signed_credit
      FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
      WHERE e.organization_id=r.organization_id AND (e.source=r.source OR starts_with(e.source,r.source||':part:'))
        AND l.account_code IN (revenue_code,vat_revenue_code,vat_code)
    )
    (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
    UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
  ) THEN
    RAISE EXCEPTION 'Foreign shipment revenue differs from exact valuations and rounding offsets';
  END IF;

$legs$||substr(validator,end_at);
  validator := replace(validator,old_official,$official$jsonb_build_object(
          'original_amount',v->'debt','official_conversion_byn',round(conv.amount,2)::text,
          'conversion_carry_byn',round((v->>'debt_byn')::numeric-conv.amount,2)::text)$official$);
  validator := replace(validator,
      $tax$AS taxes) tax
      CROSS JOIN LATERAL (VALUES$tax$,
      $conv$AS taxes) tax
      CROSS JOIN LATERAL (SELECT accounting.fx_shipment_share(
          (valuation->'shipment_rate'->>'official_rate')::numeric,
          (v->>'debt')::numeric*100,(valuation->'shipment_rate'->>'scale')::numeric)/100 AS amount) conv
      CROSS JOIN LATERAL (VALUES$conv$);
  start_at := strpos(validator,old_pair);
  end_at := strpos(validator,prior_cost);
  IF start_at=0 OR end_at<=start_at THEN
    RAISE EXCEPTION 'Unexpected foreign advance allocation baseline';
  END IF;
  EXECUTE left(validator,start_at-1)||substr(validator,end_at);
END
$install$;
