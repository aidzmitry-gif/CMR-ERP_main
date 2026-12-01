-- Use immutable registered pages without recomputing already consumed stock costs.
CREATE FUNCTION accounting.verify_fx_shipment_history(
    org integer, act_key integer, review jsonb, current_source text
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
  act wms.physical_shipment_act;
  step wms.physical_shipment_act;
  saved accounting.shipment_accounting_receipt;
  posted accounting.entry;
  checked jsonb;
  previous_fact jsonb;
  reviewed_prefix jsonb := '[]'::jsonb;
  page jsonb;
  page_count integer;
  allowed_entries integer[] := ARRAY[]::integer[];
  source_ref text;
  rule text;
  first_pending integer;
  is_current_write boolean;
BEGIN
  SELECT * INTO STRICT act FROM wms.physical_shipment_act WHERE organization_id=org AND id=act_key;
  IF current_source IS NOT NULL AND current_source<>
      'wms:physical-shipment:'||org||':'||act.source_key THEN
    RAISE EXCEPTION 'Unexpected current foreign shipment source';
  END IF;

  FOR step IN SELECT * FROM wms.physical_shipment_act
              WHERE organization_id=org AND document_id=act.document_id ORDER BY id LOOP
    source_ref := 'wms:physical-shipment:'||org||':'||step.source_key;
    SELECT * INTO saved FROM accounting.shipment_accounting_receipt
     WHERE organization_id=org AND source=source_ref;
    IF step.id<act.id AND NOT FOUND THEN
      first_pending := coalesce(first_pending,step.id);
      CONTINUE;
    END IF;
    IF NOT FOUND THEN
      CONTINUE;
    END IF;
    is_current_write := step.id=act.id AND current_source IS NOT NULL;
    IF step.id>act.id OR (step.id=act.id AND NOT is_current_write) OR first_pending IS NOT NULL THEN
      RAISE EXCEPTION 'Foreign shipment has existing settlement or shipment history outside its ordered prefix';
    END IF;

    checked := saved.snapshot::jsonb->'fx_basis';
    IF step.document_version IS DISTINCT FROM act.document_version
       OR step.content_sha256 IS DISTINCT FROM act.content_sha256
       OR saved.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
       OR saved.act_digest IS DISTINCT FROM step.digest
       OR saved.command->>'expected_act_digest' IS DISTINCT FROM step.digest
       OR saved.snapshot::jsonb->'act' IS DISTINCT FROM jsonb_build_object(
            'act_id',step.id,'source_key',step.source_key,'request_hash',step.request_hash,
            'digest',step.digest,'snapshot',step.snapshot)
       OR saved.basis_digest IS DISTINCT FROM accounting.financial_sha(checked)
       OR checked->'valuation'->'advance_sources' IS DISTINCT FROM review->'advance_sources'
       OR checked->'valuation'->'transaction_basis' IS DISTINCT FROM review->'transaction_basis'
       OR checked->'valuation'->'issuance_receipt' IS DISTINCT FROM review->'issuance_receipt'
       OR jsonb_typeof(saved.snapshot::jsonb->'pages') IS DISTINCT FROM 'array'
       OR jsonb_typeof(checked->'journal_pages') IS DISTINCT FROM 'array'
       OR jsonb_array_length(saved.snapshot::jsonb->'pages')=0
       OR jsonb_array_length(saved.snapshot::jsonb->'pages')<>jsonb_array_length(checked->'journal_pages')
       OR (NOT is_current_write AND NOT EXISTS (
          SELECT 1 FROM accounting.source_control c WHERE c.organization_id=org AND c.source=source_ref
            AND c.version=1 AND c.entry_id=saved.anchor_entry_id
       )) THEN
      RAISE EXCEPTION 'Foreign shipment earlier receipt or advance pool differs';
    END IF;

    IF NOT is_current_write THEN
      previous_fact := jsonb_build_object(
        'act_id',step.id,'digest',step.digest,'date',to_char(step.operation_date,'YYYY-MM-DD'),
        'shipment_rate',checked->'valuation'->'shipment_rate',
        'advance_applied',checked->'valuation'->'totals'->'advance_applied',
        'advance_applied_byn',checked->'valuation'->'totals'->'advance_applied_byn');
      IF previous_fact IS DISTINCT FROM review->'earlier_acts'->jsonb_array_length(reviewed_prefix)
         OR checked->'valuation'->'earlier_acts' IS DISTINCT FROM reviewed_prefix THEN
        RAISE EXCEPTION 'Foreign shipment history differs from the posted rate or advance consumption';
      END IF;
      reviewed_prefix := reviewed_prefix||jsonb_build_array(previous_fact);
    END IF;

    rule := 'fx-shipment-v1:'||accounting.financial_sha(
        (checked-'journal_pages')||jsonb_build_object('totals',(checked->'totals')-ARRAY['debit_byn','credit_byn']));
    page_count := 0;
    FOR page IN SELECT value FROM jsonb_array_elements(saved.snapshot::jsonb->'pages') LOOP
      SELECT * INTO posted FROM accounting.entry WHERE id=(page->>'entry_id')::int;
      IF NOT FOUND OR posted.organization_id<>org OR posted.source_version<>1
         OR posted.source<>(source_ref||CASE WHEN page_count=0 THEN '' ELSE ':part:'||(page_count+1) END)
         OR posted.operation<>'inventory_sale' OR posted.operation_date<>step.operation_date
         OR posted.rule_version IS DISTINCT FROM rule OR posted.digest IS DISTINCT FROM page->>'digest'
         OR (page_count=0 AND posted.id<>saved.anchor_entry_id)
         OR page-'entry_id' IS DISTINCT FROM checked->'journal_pages'->page_count
         OR posted.digest IS DISTINCT FROM accounting.financial_sha(page->'posting')
         OR accounting.posting_body_projection(accounting.financial_posting_body(posted.id),false)
             IS DISTINCT FROM accounting.posting_body_projection(page->'posting',false) THEN
        RAISE EXCEPTION 'Foreign shipment earlier journal pages differ';
      END IF;
      allowed_entries := array_append(allowed_entries,posted.id);
      page_count := page_count+1;
    END LOOP;
    IF (SELECT count(*) FROM accounting.entry e WHERE e.organization_id=org AND
        (e.source=source_ref OR starts_with(e.source,source_ref||':part:')))<>page_count THEN
      RAISE EXCEPTION 'Foreign shipment earlier journal has extra entries';
    END IF;
  END LOOP;

  IF current_source IS NOT NULL AND first_pending IS NOT NULL THEN
    RAISE EXCEPTION 'Foreign shipment earlier act % is pending',first_pending;
  END IF;
  IF EXISTS (
    SELECT 1 FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
    WHERE e.organization_id=org AND NOT e.id=ANY(allowed_entries)
      AND l.dimensions->>'settlement_document' IN
        ('sales:document:'||act.document_id,'customer-advance:'||act.document_id,'customer-advance:fx:'||act.document_id)
      AND NOT (e.rule_version='bank-fx-v1'
           AND l.dimensions->>'settlement_document'='customer-advance:fx:'||act.document_id
           AND EXISTS (SELECT 1 FROM accounting.bank_import_receipt b WHERE b.entry_id=e.id
               AND b.organization_id=org AND b.command->>'advance_invoice_id'=act.document_id::text))
  ) THEN
    RAISE EXCEPTION 'Foreign shipment has existing settlement or shipment history outside its ordered prefix';
  END IF;
END
$$;

-- Allocate the current act from each receipt's *remaining* amounts after all
-- verified earlier acts. The valuation independently proves each act's use.
CREATE FUNCTION accounting.fx_shipment_advance_claims(review jsonb)
RETURNS TABLE(entry_id integer, nominal numeric, book numeric) LANGUAGE plpgsql AS $$
DECLARE
  source jsonb;
  original numeric[] := ARRAY[]::numeric[];
  carrying numeric[] := ARRAY[]::numeric[];
  ids integer[] := ARRAY[]::integer[];
  volume numeric;
  total_pending numeric;
  prefix numeric;
  lower_bound numeric;
  upper_bound numeric;
  i integer;
  step_number integer;
  last_step integer := jsonb_array_length(review->'earlier_acts');
BEGIN
  FOR source IN SELECT value FROM jsonb_array_elements(review->'advance_sources') LOOP
    ids := array_append(ids,(source->>'entry_id')::int);
    original := array_append(original,(source->>'amount')::numeric*100);
    carrying := array_append(carrying,(source->>'book_byn')::numeric*100);
  END LOOP;
  FOR step_number IN 0..last_step LOOP
    volume := (CASE WHEN step_number=last_step THEN review->'totals'->>'advance_applied'
        ELSE review->'earlier_acts'->step_number->>'advance_applied' END)::numeric*100;
    SELECT coalesce(sum(x),0) INTO total_pending FROM unnest(original) a(x);
    IF volume IS NULL OR volume<0 OR volume>total_pending THEN
      RAISE EXCEPTION 'Foreign shipment advance consumption exceeds remaining receipts';
    END IF;
    prefix := 0;
    lower_bound := 0;
    FOR i IN 1..cardinality(ids) LOOP
      prefix := prefix+original[i];
      upper_bound := accounting.fx_shipment_share(volume,prefix,total_pending);
      entry_id := ids[i];
      nominal := upper_bound-lower_bound;
      book := accounting.fx_shipment_share(carrying[i],nominal,original[i]);
      original[i] := original[i]-nominal;
      carrying[i] := carrying[i]-book;
      lower_bound := upper_bound;
      IF step_number=last_step THEN
        RETURN NEXT;
      END IF;
    END LOOP;
  END LOOP;
END
$$;

DO $install$
DECLARE
  original text;
  validator text := pg_get_functiondef('accounting.validate_foreign_shipment_receipt(integer)'::regprocedure);
  entry_gate constant text := E'  IF EXISTS (\n    SELECT 1 FROM accounting.shipment_accounting_receipt r JOIN wms.physical_shipment_act a';
  after_gate constant text := E'  SELECT operation_date INTO first_day FROM wms.physical_shipment_act';
  no_earlier constant text := E'\n     OR jsonb_array_length(valuation->''earlier_acts'')<>0';
  source_claim constant text := E'    WITH source_ranges AS (';
  invoice_ranges constant text := E'    ), invoice_ranges AS (';
  original_caps constant text := E'    WITH sources AS (';
  actual_caps constant text := E'    ), actual AS (';
  start_at integer;
  stop_at integer;
  is_write boolean;
BEGIN
  FOREACH is_write IN ARRAY ARRAY[false,true] LOOP
    IF is_write THEN
      original := pg_get_functiondef('accounting.verify_fx_shipment_value_for_write(integer,integer,jsonb,text)'::regprocedure);
    ELSE
      original := pg_get_functiondef('accounting.verify_fx_shipment_value(integer,integer,jsonb)'::regprocedure);
    END IF;
    start_at := strpos(original,entry_gate);
    stop_at := strpos(original,after_gate);
    IF start_at=0 OR stop_at<=start_at THEN
      RAISE EXCEPTION 'Unexpected foreign shipment current history baseline';
    END IF;
    EXECUTE left(original,start_at-1)||'  PERFORM accounting.verify_fx_shipment_history(org,act.id,review,'
        ||CASE WHEN is_write THEN 'current_source' ELSE 'NULL' END||E');\n\n'||substr(original,stop_at);
  END LOOP;

  IF cardinality(string_to_array(validator,no_earlier))<>2 THEN
    RAISE EXCEPTION 'Unexpected earlier act baseline';
  END IF;
  validator := replace(validator,no_earlier,'');
  start_at := strpos(validator,source_claim);
  stop_at := strpos(validator,invoice_ranges);
  IF start_at=0 OR stop_at<=start_at THEN
    RAISE EXCEPTION 'Unexpected foreign shipment pair assertion';
  END IF;
  validator := left(validator,start_at-1)||$claims$
    WITH source_claim AS (
      SELECT c.entry_id::text AS entry_id,
             coalesce(sum(c.nominal) OVER (ORDER BY saved.ord ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING),0) AS lower_bound,
             sum(c.nominal) OVER (ORDER BY saved.ord) AS upper_bound
      FROM accounting.fx_shipment_advance_claims(valuation) c
      JOIN jsonb_array_elements(valuation->'advance_sources') WITH ORDINALITY saved(value,ord)
        ON (saved.value->>'entry_id')::int=c.entry_id
$claims$||substr(validator,stop_at);

  start_at := strpos(validator,original_caps);
  stop_at := start_at-1+strpos(substr(validator,start_at),actual_caps);
  IF start_at=0 OR stop_at<=start_at THEN
    RAISE EXCEPTION 'Unexpected foreign shipment source cap assertion';
  END IF;
  validator := left(validator,start_at-1)||$caps$
    WITH allocation AS (
      SELECT * FROM accounting.fx_shipment_advance_claims(valuation)
$caps$||substr(validator,stop_at);
  IF cardinality(string_to_array(validator,$before$coalesce(accounting.fx_shipment_share((m.source->>'book_byn')::numeric*100,
                  m.nominal,(m.source->>'amount')::numeric*100),0)$before$))<>2 THEN
    RAISE EXCEPTION 'Unexpected foreign shipment historical amount baseline';
  END IF;
  EXECUTE replace(validator,$before$coalesce(accounting.fx_shipment_share((m.source->>'book_byn')::numeric*100,
                  m.nominal,(m.source->>'amount')::numeric*100),0)$before$,'coalesce(m.book,0)');
END
$install$;
