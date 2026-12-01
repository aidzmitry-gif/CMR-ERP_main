
CREATE UNIQUE INDEX uq_supplier_plan_payment_return ON accounting.bank_import_receipt
  (organization_id, (command #>> '{supplier_payment_return,original_entry_id}'))
  WHERE command::jsonb ? 'supplier_payment_return';

CREATE VIEW accounting.supplier_plan_payment_return AS
  SELECT r.organization_id, r.entry_id, r.source_transaction_id, e.posting_date, e.operation_date,
         r.created_at, r.amount, f.entry_id AS original_entry_id, f.plan_id, f.expense_entry_id
  FROM accounting.bank_import_receipt r
  JOIN accounting.entry e ON e.id=r.entry_id AND e.organization_id=r.organization_id
  JOIN accounting.supplier_plan_fulfillment f ON f.organization_id=r.organization_id
    AND f.entry_id=(r.command #>> '{supplier_payment_return,original_entry_id}')::integer
  WHERE r.command::jsonb ? 'supplier_payment_return';

CREATE FUNCTION accounting.supplier_return_reference(purpose text, reference text)
RETURNS boolean LANGUAGE sql IMMUTABLE STRICT AS $reference$
  SELECT reference<>'' AND strpos(purpose,reference)>0 AND EXISTS (
    SELECT 1 FROM generate_series(1,length(purpose)-length(reference)+1) AS place(n)
    WHERE substring(purpose FROM n FOR length(reference))=reference
      AND (n=1 OR substring(purpose FROM n-1 FOR 1) !~ '[[:alnum:]_./:-]')
      AND substring(purpose FROM n+length(reference) FOR 1) !~ '[[:alnum:]_./:-]'
  )
$reference$;

CREATE FUNCTION accounting.supplier_return_matches(source finance.bank_transaction, original finance.bank_transaction)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $match$
  SELECT coalesce(source.direction='receipt' AND original.direction='payment'
    AND source.id<>original.id AND source.currency='BYN' AND original.currency=source.currency
    AND source.amount=original.amount AND source.occurred_on>=original.occurred_on
    AND source.source_provider=original.source_provider AND source.account_code=original.account_code
    AND source.payer_unp=original.payer_unp AND nullif(btrim(original.payer_unp),'') IS NOT NULL
    AND lower(btrim(source.payer_name))=lower(btrim(original.payer_name))
    AND source.payment_id IS NULL AND source.allocation_id IS NULL
    AND nullif(original.source_external_id,'') IS NOT NULL
    AND accounting.supplier_return_reference(source.purpose,original.source_external_id),false)
$match$;

CREATE FUNCTION accounting.requires_supplier_payment_return(org integer, source_id integer)
RETURNS boolean LANGUAGE sql STABLE AS $requires$
  SELECT EXISTS (SELECT 1 FROM finance.bank_transaction incoming
    JOIN accounting.source_binding binding ON binding.source_id=incoming.id
       AND binding.organization_id=org AND binding.source_type='finance_bank_transaction' AND binding.ownership='own'
    JOIN accounting.supplier_plan_fulfillment f ON f.organization_id=org
    JOIN finance.bank_transaction prior ON prior.id=f.source_transaction_id
    WHERE incoming.id=source_id AND accounting.supplier_return_matches(incoming,prior)
      AND NOT EXISTS (SELECT 1 FROM accounting.period_expense_reversal r
                      WHERE r.original_entry_id=f.expense_entry_id))
$requires$;

CREATE FUNCTION accounting.require_supplier_payment_return_receipt() RETURNS trigger
LANGUAGE plpgsql AS $ledger$
DECLARE source_id integer;
BEGIN
  source_id := substring(NEW.source FROM '^finance:bank-transaction:([0-9]+)$')::integer;
  IF source_id IS NOT NULL AND accounting.requires_supplier_payment_return(NEW.organization_id,source_id)
     AND NOT EXISTS (SELECT 1 FROM accounting.supplier_plan_payment_return r
                     WHERE r.organization_id=NEW.organization_id AND r.entry_id=NEW.id
                       AND r.source_transaction_id=source_id) THEN
    RAISE EXCEPTION 'A matched supplier bank return requires its original payment reference and receipt';
  END IF;
  RETURN NULL;
END $ledger$;
CREATE CONSTRAINT TRIGGER require_supplier_payment_return_receipt
  AFTER INSERT ON accounting.entry DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
  WHEN (NEW.source LIKE 'finance:bank-transaction:%')
  EXECUTE FUNCTION accounting.require_supplier_payment_return_receipt();

CREATE FUNCTION accounting.guard_supplier_plan_payment_return() RETURNS trigger
LANGUAGE plpgsql AS $guard$
DECLARE reference jsonb := NEW.command::jsonb->'supplier_payment_return';
        proof jsonb := NEW.snapshot::jsonb->'supplier_payment_return';
        command jsonb := NEW.command::jsonb;
        fact jsonb := NEW.snapshot::jsonb->'source_snapshot';
        posting jsonb := NEW.posting::jsonb;
        incoming finance.bank_transaction;
        outgoing finance.bank_transaction;
        original accounting.bank_import_receipt;
        fulfilled accounting.supplier_plan_fulfillment;
        entry accounting.entry;
        origin accounting.line;
        cash_leg accounting.line;
        prior_cash accounting.line;
        supplier_leg accounting.line;
        balance_after numeric;
BEGIN
  SELECT * INTO STRICT incoming FROM finance.bank_transaction WHERE id=NEW.source_transaction_id;
  IF reference IS NULL THEN
    IF proof IS NOT NULL THEN RAISE EXCEPTION 'Supplier return proof requires its original payment reference'; END IF;
    IF incoming.direction='receipt'
       AND accounting.requires_supplier_payment_return(NEW.organization_id,incoming.id) THEN
      RAISE EXCEPTION 'A matched supplier bank return requires its original payment reference';
    END IF;
    IF command ? 'supplier_payment_plan' AND nullif(btrim(incoming.payer_unp),'') IS NOT NULL
       AND EXISTS (
          SELECT 1 FROM accounting.supplier_plan_payment_return previous_return
          JOIN accounting.bank_import_receipt paid ON paid.entry_id=previous_return.original_entry_id
          JOIN finance.bank_transaction supplier ON supplier.id=paid.source_transaction_id
          WHERE previous_return.organization_id=NEW.organization_id
            AND previous_return.expense_entry_id=(NEW.snapshot #>> '{supplier_payment_plan,expense_entry_id}')::integer
            AND nullif(btrim(supplier.payer_unp),'')<>btrim(incoming.payer_unp)) THEN
      RAISE EXCEPTION 'New supplier payment conflicts with the bank tax identifier of a returned payment';
    END IF;
    RETURN NULL;
  END IF;
  IF current_setting('transaction_isolation')<>'read committed' THEN
    RAISE EXCEPTION 'Supplier payment returns require READ COMMITTED';
  END IF;
  PERFORM 1 FROM accounting.organization WHERE id=NEW.organization_id FOR UPDATE;
  IF NOT EXISTS (SELECT 1 FROM accounting.entry_transaction
        WHERE entry_id=NEW.entry_id AND root_transaction=txid_current()) THEN
    RAISE EXCEPTION 'Supplier payment return and its ledger entry must be saved in one transaction';
  END IF;
  IF jsonb_typeof(reference->'original_entry_id') IS DISTINCT FROM 'number'
     OR reference IS DISTINCT FROM jsonb_build_object('original_entry_id',reference->'original_entry_id') THEN
    RAISE EXCEPTION 'Supplier payment return requires its exact original fulfilled payment';
  END IF;
  SELECT * INTO fulfilled FROM accounting.supplier_plan_fulfillment
    WHERE organization_id=NEW.organization_id AND entry_id=(reference->>'original_entry_id')::integer;
  IF NOT FOUND OR NOT accounting.period_expense_bank_ground(NEW.organization_id,fulfilled.entry_id,'payment')
     OR NOT accounting.period_expense_bank_ground(NEW.organization_id,NEW.entry_id,'receipt')
     OR EXISTS (SELECT 1 FROM accounting.period_expense_reversal r
                WHERE r.original_entry_id=fulfilled.expense_entry_id)
  THEN RAISE EXCEPTION 'Supplier payment return requires an active expense and exact owned bank evidence'; END IF;
  SELECT * INTO STRICT entry FROM accounting.entry WHERE id=NEW.entry_id AND organization_id=NEW.organization_id;
  SELECT * INTO STRICT original FROM accounting.bank_import_receipt WHERE entry_id=fulfilled.entry_id;
  SELECT * INTO STRICT outgoing FROM finance.bank_transaction WHERE id=original.source_transaction_id;
  IF NOT accounting.supplier_return_matches(incoming,outgoing)
     OR entry.posting_date<fulfilled.posting_date OR entry.posting_date<incoming.occurred_on
     OR entry.operation_date IS DISTINCT FROM incoming.occurred_on
     OR entry.document_date IS DISTINCT FROM incoming.occurred_on
     OR ROW(NEW.posting_date,NEW.operation_date,NEW.document_date) IS DISTINCT FROM
        ROW(entry.posting_date,entry.operation_date,entry.document_date)
     OR ROW(NEW.posting->>'posting_date',NEW.posting->>'operation_date',NEW.posting->>'document_date',
            NEW.posting->>'policy_id',NEW.posting->>'source',NEW.posting->>'operation',NEW.posting->>'rule_version')
        IS DISTINCT FROM ROW(entry.posting_date::text,entry.operation_date::text,entry.document_date::text,
            entry.policy_id::text,entry.source,entry.operation,entry.rule_version)
     OR EXISTS (SELECT 1 FROM accounting.supplier_plan_fulfillment f
        JOIN finance.bank_transaction other ON other.id=f.source_transaction_id
        WHERE f.organization_id=NEW.organization_id AND f.entry_id<>fulfilled.entry_id
          AND accounting.supplier_return_matches(incoming,other))
  THEN RAISE EXCEPTION 'Supplier payment return does not reference exactly one matching bank payment'; END IF;
  IF fact IS DISTINCT FROM jsonb_build_object(
       'transaction_id',incoming.id,'ext_id',incoming.ext_id,'occurred_on',incoming.occurred_on,
       'amount',incoming.amount::text,'currency',incoming.currency,'payer_unp',incoming.payer_unp,
       'payer_name',incoming.payer_name,'purpose',incoming.purpose,'account_code',incoming.account_code,
       'match_status',incoming.match_status,'direction',incoming.direction,'source_provider',incoming.source_provider,
       'source_external_id',incoming.source_external_id,'source_kind',incoming.source_kind,
       'source_reference',incoming.source_reference)
     OR command->>'request_key' IS DISTINCT FROM NEW.request_key
     OR command->>'source_transaction_id' IS DISTINCT FROM incoming.id::text
     OR command->>'source_digest' IS DISTINCT FROM NEW.source_digest
     OR ROW(command->>'posting_date',command->>'policy_id',command->>'bank_account',command->>'settlement_account')
        IS DISTINCT FROM ROW(entry.posting_date::text,entry.policy_id::text,NEW.bank_account,NEW.settlement_account)
     OR NEW.actor IS DISTINCT FROM entry.actor
     OR NEW.source_digest IS DISTINCT FROM accounting.financial_sha(fact)
     OR NEW.command_digest IS DISTINCT FROM accounting.financial_sha(command)
     OR NEW.digest IS DISTINCT FROM accounting.financial_sha(posting)
     OR NEW.snapshot::jsonb->'posting' IS DISTINCT FROM posting
     OR accounting.posting_body_projection(posting) IS DISTINCT FROM
        accounting.posting_body_projection(accounting.financial_posting_body(entry.id),false)
     OR NEW.basis_digest IS DISTINCT FROM accounting.financial_sha(jsonb_build_object(
        'source',fact,'source_digest',NEW.source_digest,'mapping',NEW.snapshot::jsonb->'mapping',
        'command',command,'posting',posting,'supplier_payment_return',proof))
     OR NEW.snapshot->>'basis_digest' IS DISTINCT FROM NEW.basis_digest
  THEN RAISE EXCEPTION 'Supplier payment return requires its reviewed statement, command and posting'; END IF;

  SELECT * INTO STRICT origin FROM accounting.line WHERE entry_id=fulfilled.expense_entry_id
    AND side='credit' AND NOT cash AND category='liability' AND account_code ~ '^60([.]|$)';
  SELECT * INTO STRICT cash_leg FROM accounting.line WHERE entry_id=NEW.entry_id AND cash;
  SELECT * INTO STRICT prior_cash FROM accounting.line WHERE entry_id=fulfilled.entry_id AND cash;
  SELECT * INTO STRICT supplier_leg FROM accounting.line WHERE entry_id=NEW.entry_id AND NOT cash;
  IF origin.currency<>'BYN' OR supplier_leg.side<>'credit' OR cash_leg.side<>'debit'
     OR supplier_leg.account_code<>origin.account_code OR supplier_leg.category<>'liability'
     OR supplier_leg.dimensions::jsonb IS DISTINCT FROM origin.dimensions::jsonb
     OR command->'settlement_dimensions' IS DISTINCT FROM supplier_leg.dimensions::jsonb
     OR command->>'cash_activity' IS DISTINCT FROM cash_leg.cash_activity
     OR command->'bank_dimensions' IS DISTINCT FROM cash_leg.dimensions::jsonb-ARRAY['bank_statement','bank_transaction_id']
     OR cash_leg.account_code<>prior_cash.account_code OR cash_leg.cash_activity IS DISTINCT FROM prior_cash.cash_activity
     OR cash_leg.dimensions::jsonb-ARRAY['bank_statement','bank_transaction_id'] IS DISTINCT FROM
        prior_cash.dimensions::jsonb-ARRAY['bank_statement','bank_transaction_id']
     OR NOT EXISTS (
        SELECT 1 FROM accounting.bank_account_mapping m JOIN accounting.account a ON a.id=m.ledger_account_id
        WHERE m.id=(NEW.snapshot #>> '{mapping,mapping_id}')::integer AND m.organization_id=NEW.organization_id
          AND m.provider=incoming.source_provider AND m.external_account=incoming.account_code AND m.currency='BYN'
          AND m.valid_from<=incoming.occurred_on AND (m.valid_to IS NULL OR m.valid_to>incoming.occurred_on)
          AND a.id=cash_leg.account_id AND m.dimensions::jsonb=cash_leg.dimensions::jsonb-ARRAY['bank_statement','bank_transaction_id'])
  THEN RAISE EXCEPTION 'Supplier payment return differs from its reviewed ledger accounts'; END IF;

  balance_after := accounting.supplier_expense_plan_open(NEW.organization_id,origin,entry.posting_date);
  IF balance_after IS NULL OR balance_after<incoming.amount
     OR proof IS DISTINCT FROM jsonb_build_object(
        'original_entry_id',fulfilled.entry_id,'original_statement_id',original.source_transaction_id,
        'statement_reference',outgoing.source_external_id,'plan_id',fulfilled.plan_id,
        'approval_revision',fulfilled.approval_revision,'expense_entry_id',fulfilled.expense_entry_id,
        'currency','BYN','amount',incoming.amount::numeric(20,2)::text,
        'payable_before',(balance_after-incoming.amount)::numeric(20,2)::text,
        'payable_after',balance_after::numeric(20,2)::text,'cash_inflow',incoming.amount::numeric(20,2)::text)
  THEN RAISE EXCEPTION 'Supplier payment return proof differs from the exact payable and original payment'; END IF;
  RETURN NULL;
END $guard$;

CREATE TRIGGER supplier_plan_payment_return_guard AFTER INSERT ON accounting.bank_import_receipt
  FOR EACH ROW EXECUTE FUNCTION accounting.guard_supplier_plan_payment_return();

CREATE FUNCTION accounting.reject_expense_reversal_before_supplier_return() RETURNS trigger
LANGUAGE plpgsql AS $reversal$
BEGIN
  IF EXISTS (SELECT 1 FROM accounting.supplier_plan_payment_return r
             JOIN accounting.entry e ON e.id=NEW.entry_id
             WHERE r.organization_id=NEW.organization_id AND r.expense_entry_id=NEW.original_entry_id
               AND r.posting_date>e.posting_date) THEN
    RAISE EXCEPTION 'Expense reversal cannot precede its verified supplier bank return';
  END IF;
  RETURN NEW;
END $reversal$;
CREATE TRIGGER reject_expense_reversal_before_supplier_return
  BEFORE INSERT ON accounting.period_expense_reversal FOR EACH ROW
  EXECUTE FUNCTION accounting.reject_expense_reversal_before_supplier_return();

DO $correct$
DECLARE
  definition text := pg_get_functiondef('accounting.reject_supplier_plan_bank_correction()'::regprocedure);
  anchor constant text := 'IF EXISTS (SELECT 1 FROM accounting.supplier_plan_fulfillment f WHERE f.entry_id=NEW.correction_of)';
  addition constant text := $correction$
     OR EXISTS (SELECT 1 FROM accounting.supplier_plan_payment_return r WHERE r.entry_id=NEW.correction_of)$correction$;
BEGIN
  IF cardinality(string_to_array(definition,anchor))<>2 THEN
    RAISE EXCEPTION 'Unexpected supplier bank correction definition';
  END IF;
  EXECUTE replace(definition,anchor,anchor||addition);
END $correct$;

DO $payment_proof$
DECLARE targets text[] := ARRAY[
    'accounting.period_expense_payments(integer,integer,integer,integer)',
    'accounting.supplier_expense_plan_byn_payments(integer,integer,integer,integer,date)'];
  target text;
  anchor text := 'AND accounting.period_expense_reference(l.dimensions::jsonb,payable.dimensions::jsonb)';
  exclusion text;
  ddl text;
BEGIN
  FOREACH target IN ARRAY targets LOOP
    ddl := pg_get_functiondef(target::regprocedure);
    IF cardinality(string_to_array(ddl,anchor))<>2 THEN
      RAISE EXCEPTION 'Unexpected supplier payment proof definition';
    END IF;
    exclusion := $exclude$
      AND NOT EXISTS (SELECT 1 FROM accounting.supplier_plan_payment_return bank_return
        WHERE bank_return.organization_id=org AND bank_return.expense_entry_id=original
          AND e.id IN (bank_return.original_entry_id,bank_return.entry_id)
          AND (cutoff_entry IS NULL OR bank_return.entry_id<cutoff_entry)$exclude$;
    IF target LIKE 'accounting.supplier_expense_plan_byn_payments%' THEN
      exclusion := exclusion || ' AND bank_return.posting_date<=as_of';
    END IF;
    EXECUTE replace(ddl,anchor,anchor||exclusion||')');
  END LOOP;
END $payment_proof$;

