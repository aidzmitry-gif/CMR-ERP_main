DO $install$
DECLARE
  original text := pg_get_functiondef('accounting.fx_shipment_interim_payments(integer,integer,jsonb)'::regprocedure);
  signature constant text := 'accounting.fx_shipment_interim_payments(org integer, act_key integer, review jsonb)';
  legacy_intake_guard constant text := $old$       OR EXISTS (SELECT 1 FROM wms.shipment_return_intake intake
         JOIN wms.physical_shipment_act earlier ON earlier.id=intake.act_id
         WHERE earlier.organization_id=org AND intake.organization_id=org AND earlier.document_id=act.document_id)
$old$;
  first_line constant text := '    SELECT coalesce(sum(line.original_amount),0) INTO outstanding';
  following_line constant text := '    previous_date := booked.posting_date;';
  counter_declaration constant text := E'  previous_amount numeric;\n';
  totals_declaration constant text := E'  already_consumed jsonb := ''{}''::jsonb;\n';
  update_totals constant text := E'    already_consumed := already_consumed||jsonb_build_object(bank.settlement_account,previous_amount+statement_row.amount);\n';
  first_at integer := strpos(original,first_line);
  next_at integer := strpos(original,following_line);
  position_reader text := pg_get_functiondef('accounting.fx_return_invoice_position(accounting.entry,text,jsonb,text)'::regprocedure);
  position_signature constant text := 'accounting.fx_return_invoice_position(anchor accounting.entry, buyer_code text, buyer_dimensions jsonb, fx_currency text)';
  account_predicate constant text := $predicate$l.account_code ~ '^62([.]|$)'$predicate$;
BEGIN
  IF cardinality(string_to_array(original,signature))<>2
     OR cardinality(string_to_array(original,legacy_intake_guard))<>2
     OR cardinality(string_to_array(original,first_line))<>2
     OR cardinality(string_to_array(original,following_line))<>2 OR next_at<=first_at
     OR cardinality(string_to_array(original,counter_declaration))<>2
     OR cardinality(string_to_array(original,totals_declaration))<>2
     OR cardinality(string_to_array(original,update_totals))<>2
     OR cardinality(string_to_array(position_reader,position_signature))<>2
     OR cardinality(string_to_array(position_reader,account_predicate))<>3 THEN
    RAISE EXCEPTION 'Unexpected interim foreign payment baseline';
  END IF;
  EXECUTE replace(original,signature,
    'accounting.fx_shipment_interim_payments_before_returns(org integer, act_key integer, review jsonb)');
  EXECUTE replace(position_reader,position_signature,
    'accounting.fx_return_invoice_position_before_payments(anchor accounting.entry, buyer_code text, buyer_dimensions jsonb, fx_currency text)');
  EXECUTE replace(replace(position_reader,position_signature,
    'accounting.fx_return_invoice_position(anchor accounting.entry, buyer_code text, buyer_dimensions jsonb, fx_currency text, exact_account_only boolean)'),
    account_predicate, '(CASE WHEN exact_account_only THEN l.account_code=buyer_code ELSE '||account_predicate||' END)');
  EXECUTE $wrapper$CREATE OR REPLACE FUNCTION accounting.fx_return_invoice_position(
    anchor accounting.entry, buyer_code text, buyer_dimensions jsonb, fx_currency text
  ) RETURNS TABLE(original numeric,book numeric) LANGUAGE sql STABLE AS $$
    SELECT * FROM accounting.fx_return_invoice_position(anchor,buyer_code,buyer_dimensions,fx_currency,false)
  $$;$wrapper$;

  -- Use the same verified ledger position used by the return validator.
  -- It includes earlier credits by posting date and immutable journal ID.
  original := left(original,first_at-1)||$position$    SELECT p.original INTO STRICT outstanding
    FROM accounting.fx_return_invoice_position(booked,bank.settlement_account,dims,currency_code,true) p;
    IF (statement_row.amount>0 AND statement_row.amount<=outstanding) IS NOT TRUE THEN
      RAISE EXCEPTION 'Foreign shipment payment exceeds verified debt from preceding acts';
    END IF;
$position$||substr(original,next_at);
  EXECUTE replace(replace(replace(replace(original,legacy_intake_guard,''),counter_declaration,''),totals_declaration,''),update_totals,'');
END
$install$;
