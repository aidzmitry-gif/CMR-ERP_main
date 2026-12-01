-- Only an owned and confirmed bank receipt can reduce the existing monetary
-- position. Earlier shipping pages and their original valuation stay sealed.
CREATE FUNCTION accounting.fx_shipment_interim_payments(org integer,act_key integer,review jsonb)
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
  act wms.physical_shipment_act;
  bank accounting.bank_import_receipt;
  statement_row finance.bank_transaction;
  booked accounting.entry;
  current_anchor integer;
  buyer jsonb := review->'transaction_basis';
  dims jsonb;
  reference text;
  currency_code text := review->>'currency';
  settlement jsonb;
  outstanding numeric;
  previous_amount numeric;
  previous_date date;
  already_consumed jsonb := '{}'::jsonb;
  result jsonb := '[]'::jsonb;
BEGIN
  SELECT * INTO STRICT act FROM wms.physical_shipment_act WHERE organization_id=org AND id=act_key;
  reference := 'sales:document:'||act.document_id;
  dims := jsonb_strip_nulls(jsonb_build_object(
    'counterparty',buyer->>'buyer_name','counterparty_id',buyer->>'buyer_id',
    'counterparty_unp',nullif(buyer->>'buyer_unp',''),'contract',buyer->>'contract_number',
    'contract_id',buyer->>'contract_id','contract_version',buyer->>'contract_version',
    'contract_source','sales','contract_title','Договор продажи','settlement_document',reference));
  SELECT anchor_entry_id INTO current_anchor FROM accounting.shipment_accounting_receipt
   WHERE organization_id=org AND source='wms:physical-shipment:'||org||':'||act.source_key;

  FOR booked IN
    SELECT e.* FROM accounting.entry e
    WHERE e.organization_id=org AND e.rule_version='bank-fx-v1' AND EXISTS (
      SELECT 1 FROM accounting.line l WHERE l.entry_id=e.id AND l.dimensions->>'settlement_document'=reference
    ) ORDER BY e.id
  LOOP
    SELECT * INTO STRICT bank FROM accounting.bank_import_receipt WHERE entry_id=booked.id AND organization_id=org;
    SELECT * INTO STRICT statement_row FROM finance.bank_transaction WHERE id=bank.source_transaction_id;
    settlement := bank.posting::jsonb->'lines'->1;
    IF booked.posting_date>act.operation_date
       OR booked.posting_date<previous_date
       OR (current_anchor IS NOT NULL AND booked.id>=current_anchor)
       OR statement_row.direction IS DISTINCT FROM 'receipt'
       OR statement_row.currency IS DISTINCT FROM currency_code
       OR nullif(buyer->>'buyer_unp','') IS NULL
       OR statement_row.payer_unp IS DISTINCT FROM buyer->>'buyer_unp'
       OR bank.amount IS DISTINCT FROM statement_row.amount
       OR bank.source_ext_id IS DISTINCT FROM statement_row.ext_id
       OR bank.command->>'advance_invoice_id' IS NOT NULL
       OR bank.snapshot->>'return_payout' IS NOT NULL
       OR NOT EXISTS (
         SELECT 1 FROM accounting.source_binding b WHERE b.organization_id=org
           AND b.source_type='finance_bank_transaction' AND b.source_id=statement_row.id AND b.ownership='own'
       )
       OR (bank.settlement_account ~ '^62([.]|$)') IS NOT TRUE
       OR bank.posting::jsonb->'lines'->0->>'cash_activity' IS DISTINCT FROM 'operating'
       OR settlement->>'account' IS DISTINCT FROM bank.settlement_account
       OR settlement->>'side' IS DISTINCT FROM 'credit'
       OR settlement->>'currency' IS DISTINCT FROM currency_code
       OR (settlement->>'original_amount')::numeric IS DISTINCT FROM statement_row.amount
       OR settlement->'dimensions' IS DISTINCT FROM dims
       OR EXISTS (SELECT 1 FROM accounting.entry corrected
                  WHERE corrected.organization_id=org AND corrected.correction_of=booked.id)
       OR EXISTS (SELECT 1 FROM sales.invoice_settlement legacy
         WHERE legacy.organization_id=org AND legacy.document_id=act.document_id
           AND (legacy.direction='refund' OR legacy.refund_of IS NOT NULL))
       OR EXISTS (SELECT 1 FROM wms.shipment_return_intake intake
         JOIN wms.physical_shipment_act earlier ON earlier.id=intake.act_id
         WHERE earlier.organization_id=org AND intake.organization_id=org AND earlier.document_id=act.document_id)
    THEN
      RAISE EXCEPTION 'Foreign shipment needs reconciliation of interim customer payment';
    END IF;

    -- This repeats the protected receipt's independent booked-rate and
    -- carrying-value verification over the actual immutable ledger.
    PERFORM accounting.verify_foreign_bank_receipt(bank,booked,statement_row);
    SELECT coalesce(sum(line.original_amount),0) INTO outstanding
    FROM wms.physical_shipment_act earlier
    JOIN accounting.shipment_accounting_receipt saved
      ON saved.organization_id=org
      AND saved.source='wms:physical-shipment:'||org||':'||earlier.source_key
      AND saved.act_digest=earlier.digest AND saved.command->>'format'='fx-shipment-v1'
    JOIN accounting.source_control control ON control.organization_id=org AND control.source=saved.source
      AND control.version=1 AND control.entry_id=saved.anchor_entry_id
    CROSS JOIN LATERAL jsonb_array_elements(saved.snapshot::jsonb->'pages') p
    JOIN accounting.entry entry ON entry.id=(p->>'entry_id')::int AND entry.organization_id=org
       AND entry.digest=p->>'digest' AND entry.id<booked.id AND entry.posting_date<=booked.posting_date
    JOIN accounting.line line ON line.entry_id=entry.id
    WHERE earlier.organization_id=org AND earlier.document_id=act.document_id AND earlier.id<act.id
       AND earlier.document_version=act.document_version AND earlier.content_sha256=act.content_sha256
       AND line.account_code=bank.settlement_account AND line.category='asset' AND line.side='debit'
       AND line.currency=currency_code AND line.dimensions::jsonb=dims;
    previous_amount := coalesce((already_consumed->>bank.settlement_account)::numeric,0);
    IF statement_row.amount IS NULL OR statement_row.amount<=0 OR statement_row.amount>outstanding-previous_amount THEN
      RAISE EXCEPTION 'Foreign shipment payment exceeds verified debt from preceding acts';
    END IF;
    previous_date := booked.posting_date;
    already_consumed := already_consumed||jsonb_build_object(bank.settlement_account,previous_amount+statement_row.amount);
    result := result||jsonb_build_array(jsonb_build_object(
      'entry_id',booked.id,'digest',booked.digest,'transaction_id',statement_row.id,'source_digest',bank.source_digest,
      'date',booked.posting_date,'account',bank.settlement_account,'currency',currency_code,
      'amount',round(statement_row.amount,2)::text,
      'book_byn',round((bank.snapshot->'foreign_settlement'->>'allocated_book_amount')::numeric,2)::text));
  END LOOP;
  RETURN result;
END
$$;

DO $install$
DECLARE
  original text := pg_get_functiondef('accounting.verify_fx_shipment_history(integer,integer,jsonb,text)'::regprocedure);
  bank_position text := pg_get_functiondef('accounting.foreign_bank_position_at_entry(accounting.entry,accounting.line,text)'::regprocedure);
  anonymous_ordinal constant text := 'FROM accounting[.]line[[:space:]]+WHERE entry_id=history[.]id AND id<=line[.]id';
  signature constant text := 'accounting.verify_fx_shipment_history(org integer, act_key integer, review jsonb, current_source text)';
  declaration constant text := '  is_current_write boolean;';
  guard constant text := E'  IF EXISTS (\n    SELECT 1 FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id';
BEGIN
  IF (SELECT count(*) FROM regexp_matches(bank_position,anonymous_ordinal,'g'))<>2 THEN
    RAISE EXCEPTION 'Unexpected bank carrying position ordinal baseline';
  END IF;
  EXECUTE replace(bank_position,'accounting.foreign_bank_position_at_entry(',
    'accounting.foreign_bank_position_before_ordinal(');
  -- Qualify the inner row separately from the outer ledger line. Otherwise
  -- the old predicate counts every line and silently drops ordinal 3.
  EXECUTE regexp_replace(bank_position,anonymous_ordinal,
    'FROM accounting.line ordinal_line WHERE ordinal_line.entry_id=history.id AND ordinal_line.id<=line.id','g');
  IF cardinality(string_to_array(original,signature))<>2
     OR cardinality(string_to_array(original,declaration))<>2
     OR cardinality(string_to_array(original,guard))<>2 THEN
    RAISE EXCEPTION 'Unexpected shipment history verification baseline';
  END IF;
  EXECUTE replace(original,signature,
    'accounting.verify_fx_shipment_history_before_payments(org integer, act_key integer, review jsonb, current_source text)');
  original := replace(original,declaration,declaration||E'\n  bank_payments jsonb;');
  EXECUTE replace(original,guard,$payments$
  bank_payments := accounting.fx_shipment_interim_payments(org,act.id,review);
  IF review->'interim_payments' IS DISTINCT FROM nullif(bank_payments,'[]'::jsonb) THEN
    RAISE EXCEPTION 'Foreign shipment interim payment evidence differs';
  END IF;
  IF EXISTS (
    SELECT 1 FROM wms.physical_shipment_act earlier
    JOIN accounting.shipment_accounting_receipt seal ON seal.organization_id=org
      AND seal.source='wms:physical-shipment:'||org||':'||earlier.source_key
    WHERE earlier.organization_id=org AND earlier.document_id=act.document_id AND earlier.id<act.id
      AND seal.snapshot::jsonb->'fx_basis'->'valuation'->'interim_payments' IS DISTINCT FROM (
        SELECT jsonb_agg(p.value ORDER BY p.ord)
        FROM jsonb_array_elements(bank_payments) WITH ORDINALITY p(value,ord)
        WHERE (p.value->>'entry_id')::int<seal.anchor_entry_id
          AND (p.value->>'date')::date<=earlier.operation_date
      )
  ) THEN
    RAISE EXCEPTION 'Foreign shipment historical bank payment evidence differs';
  END IF;
  allowed_entries := allowed_entries||ARRAY(
      SELECT (p->>'entry_id')::int FROM jsonb_array_elements(bank_payments) p);
$payments$||guard);
END
$install$;
