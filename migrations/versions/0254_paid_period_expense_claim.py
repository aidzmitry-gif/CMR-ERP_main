"""Tie paid expense reversals and claim receipts to posted bank grounds."""

from alembic import op

revision = "0254"
down_revision = "0253"
branch_labels = None
depends_on = None

BASIS_FUNCTION = "accounting.period_expense_reversal_basis(integer,integer,integer)"
VERIFY_FUNCTION = "accounting.verify_period_expense_reversal(integer)"
OLD_MATCH = """IF EXISTS (
    SELECT 1 FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
    WHERE e.organization_id=org AND e.id<>original.id AND (cutoff_entry IS NULL OR e.id<cutoff_entry)
      AND l.account_code ~ '^60([.]|$)'
      AND accounting.period_expense_reference(l.dimensions::jsonb,payable.dimensions::jsonb)
  ) THEN
    RETURN jsonb_build_object('error','Supplier expense has settlements or ambiguous ledger movements');
  END IF;"""
NEW_MATCH = """payments := accounting.period_expense_payments(org, original.id, payable.id, cutoff_entry);
  IF payments ? 'error' THEN RETURN payments; END IF;"""
OLD_RESULT = """'payable_line_id',payable.id,'payable_byn',payable.amount::text,'vat',vat);"""
NEW_RESULT = """'payable_line_id',payable.id,'payable_byn',payable.amount::text,'vat',vat)||payments;"""
OLD_RULE = "OR e.rule_version IS DISTINCT FROM 'period-expense-reversal-v1'"
NEW_RULE = "OR e.rule_version NOT IN ('period-expense-reversal-v1','period-expense-reversal-v2')"
OLD_MESSAGE = "Period expense reversal requires the original fully unpaid supplier liability"
NEW_MESSAGE = "Period expense reversal requires the original verified supplier liability"
OLD_EXPECTED = """SELECT jsonb_agg(jsonb_build_array(account_code, category, cash, currency, amount, quantity, dimensions::jsonb,
    CASE side WHEN 'debit' THEN 'credit' ELSE 'debit' END) ORDER BY id) INTO expected
    FROM accounting.line WHERE entry_id=r.original_entry_id;"""
NEW_EXPECTED = """expected := accounting.period_expense_reversal_lines(b, r.command, e.rule_version);"""

FUNCTIONS = """
CREATE FUNCTION accounting.period_expense_bank_ground(org integer, target integer, expected_direction text)
RETURNS boolean LANGUAGE sql STABLE AS $bank$
  SELECT EXISTS (
    SELECT 1 FROM accounting.entry e JOIN accounting.bank_import_receipt r ON r.entry_id=e.id
    JOIN finance.bank_transaction s ON s.id=r.source_transaction_id
    JOIN accounting.source_binding b ON b.source_id=s.id AND b.organization_id=org
      AND b.source_type='finance_bank_transaction' AND b.ownership='own'
    WHERE e.id=target AND e.organization_id=org AND r.organization_id=org
      AND e.operation='bank_settlement' AND e.rule_version='bank-byn-v1' AND e.source=r.source
      AND e.source=('finance:bank-transaction:' || r.source_transaction_id)
      AND e.digest=r.digest AND e.correction_of IS NULL AND NOT e.opening
      AND r.snapshot #>> '{source_snapshot,currency}'='BYN'
      AND coalesce(r.snapshot #>> '{source_snapshot,direction}','receipt')=expected_direction
      AND s.currency='BYN' AND s.direction=expected_direction AND s.amount=r.amount
      AND s.occurred_on=e.operation_date
      AND NOT EXISTS (SELECT 1 FROM accounting.entry c WHERE c.correction_of=e.id)
  )
$bank$;

CREATE FUNCTION accounting.period_expense_payments(org integer, original integer, payable_line integer, cutoff_entry integer)
RETURNS jsonb LANGUAGE plpgsql STABLE AS $pay$
DECLARE payable accounting.line; fact record; evidence jsonb := '[]'::jsonb; paid numeric := 0; bank integer;
        last_on date; original_entry accounting.entry; bank_source finance.bank_transaction;
        bank_on date; known_unp text; payment_unp text;
BEGIN
  SELECT * INTO STRICT original_entry FROM accounting.entry WHERE id=original;
  SELECT * INTO STRICT payable FROM accounting.line WHERE id=payable_line AND entry_id=original;
  FOR fact IN
    SELECT e.id AS entry_id,e.digest,e.posting_date,e.operation_date,e.operation,e.rule_version,e.correction_of,e.opening,
           l.id AS line_id,l.side,l.account_code,l.category,l.cash,l.currency,l.amount,l.dimensions::jsonb AS dimensions
    FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
    WHERE e.organization_id=org AND e.id<>original AND (cutoff_entry IS NULL OR e.id<cutoff_entry)
      AND l.account_code ~ '^60([.]|$)'
      AND accounting.period_expense_reference(l.dimensions::jsonb,payable.dimensions::jsonb)
    ORDER BY e.id,l.id
  LOOP
    IF fact.entry_id<original OR fact.posting_date<original_entry.posting_date
       OR fact.operation_date<original_entry.operation_date OR fact.correction_of IS NOT NULL OR fact.opening
       OR fact.side<>'debit' OR fact.account_code<>payable.account_code OR fact.category<>'liability'
       OR fact.cash OR fact.currency<>'BYN' OR fact.amount<=0
       OR fact.dimensions->>'counterparty' IS DISTINCT FROM payable.dimensions->>'counterparty'
       OR fact.dimensions->>'contract' IS DISTINCT FROM payable.dimensions->>'contract'
       OR fact.dimensions->>'settlement_document' IS DISTINCT FROM payable.dimensions->>'settlement_document'
       OR coalesce(fact.dimensions->>'settlement_document_number',payable.dimensions->>'settlement_document')
          IS DISTINCT FROM payable.dimensions->>'settlement_document'
       OR EXISTS (SELECT 1 FROM accounting.entry c WHERE c.correction_of=fact.entry_id) THEN
      RETURN jsonb_build_object('error','Supplier expense has settlements or ambiguous ledger movements');
    END IF;
    bank := NULL;
    IF fact.operation='bank_settlement' THEN
      bank := fact.entry_id;
    ELSIF fact.operation='settlement_offset' AND fact.rule_version='settlement-offset-v1' THEN
      SELECT o.bank_entry_id INTO bank FROM accounting.settlement_offset_receipt o
      JOIN accounting.bank_import_receipt r ON r.entry_id=o.bank_entry_id AND r.organization_id=org
      WHERE o.entry_id=fact.entry_id AND o.organization_id=org AND o.kind='supplier_advance'
        AND o.digest=fact.digest AND o.amount=fact.amount AND o.target_account=fact.account_code
        AND o.target_snapshot::jsonb->'dimensions'=fact.dimensions
        AND o.source_snapshot->>'digest'=r.digest;
    END IF;
    IF bank IS NULL OR NOT accounting.period_expense_bank_ground(org, bank, 'payment') THEN
      RETURN jsonb_build_object('error','Supplier expense has settlements or ambiguous ledger movements');
    END IF;
    SELECT s.* INTO STRICT bank_source FROM accounting.bank_import_receipt r
    JOIN finance.bank_transaction s ON s.id=r.source_transaction_id WHERE r.entry_id=bank;
    SELECT posting_date INTO STRICT bank_on FROM accounting.entry WHERE id=bank;
    IF fact.posting_date<bank_on OR fact.operation_date<bank_source.occurred_on THEN
      RETURN jsonb_build_object('error','Supplier advance cannot be applied before its bank payment');
    END IF;
    IF lower(btrim(bank_source.payer_name)) IS DISTINCT FROM lower(btrim(payable.dimensions->>'counterparty')) THEN
      RETURN jsonb_build_object('error','Bank counterparty differs from the supplier on the expense');
    END IF;
    payment_unp := nullif(btrim(bank_source.payer_unp),'');
    IF known_unp IS NOT NULL AND payment_unp IS NOT NULL AND known_unp<>payment_unp THEN
      RETURN jsonb_build_object('error','Supplier payments have conflicting bank tax identifiers');
    END IF;
    known_unp := coalesce(known_unp,payment_unp);
    paid := paid+fact.amount;
    last_on := greatest(last_on,fact.posting_date,bank_on);
    evidence := evidence || jsonb_build_array(jsonb_build_object('entry_id',fact.entry_id,
      'line_id',fact.line_id,'bank_entry_id',bank,'digest',fact.digest,
      'posting_date',fact.posting_date,'amount_byn',fact.amount::text));
  END LOOP;
  IF paid>payable.amount THEN
    RETURN jsonb_build_object('error','Supplier payments exceed the original liability');
  END IF;
  IF paid=0 THEN RETURN '{}'::jsonb; END IF;
  RETURN jsonb_build_object('payments',evidence,'paid_byn',paid::numeric(20,2)::text,
      'open_byn',(payable.amount-paid)::numeric(20,2)::text,'last_payment_on',last_on,'supplier_bank_unp',known_unp);
END $pay$;

CREATE FUNCTION accounting.period_expense_reversal_lines(basis jsonb, command jsonb, rule text)
RETURNS jsonb LANGUAGE plpgsql STABLE AS $lines$
DECLARE expected jsonb; paid numeric; unpaid numeric; payable integer; claim text;
BEGIN
  paid := coalesce((basis->>'paid_byn')::numeric,0);
  unpaid := coalesce((basis->>'open_byn')::numeric,(basis->>'payable_byn')::numeric);
  payable := (basis->>'payable_line_id')::integer;
  claim := command->>'supplier_claim_account';
  IF paid>0 THEN
    IF rule<>'period-expense-reversal-v2' OR claim IS NULL OR claim !~ '^76[.]3([.]|$)'
       OR (command->>'posting_date')::date < (basis->>'last_payment_on')::date THEN
      RAISE EXCEPTION 'Paid expense reversal requires an effective supplier claim and date after payment';
    END IF;
  ELSIF rule<>'period-expense-reversal-v1' OR claim IS NOT NULL THEN
    RAISE EXCEPTION 'Unpaid expense reversal has no supplier claim';
  END IF;
  SELECT jsonb_agg(jsonb_build_array(account_code, category, cash, currency,
    CASE WHEN id=payable THEN unpaid ELSE amount END, quantity, dimensions::jsonb,
    CASE side WHEN 'debit' THEN 'credit' ELSE 'debit' END) ORDER BY id) INTO expected
    FROM accounting.line WHERE entry_id=(basis->>'entry_id')::integer AND (id<>payable OR unpaid>0);
  IF paid>0 THEN
    SELECT expected||jsonb_build_array(jsonb_build_array(claim,'asset',false,'BYN',paid,NULL,
      jsonb_build_object('counterparty',dimensions->>'counterparty','contract',dimensions->>'contract',
        'settlement_document','supplier-claim:' || (basis->>'entry_id'),
        'supplier_claim_origin_id',basis->>'entry_id'), 'debit'))
      INTO expected FROM accounting.line WHERE id=payable;
  END IF;
  RETURN expected;
END $lines$;

CREATE FUNCTION accounting.protect_claim_payment_evidence() RETURNS trigger LANGUAGE plpgsql AS $guard$
BEGIN
  IF NEW.rule_version='period-expense-reversal-v2' AND NEW.operation<>'period_expense_reversal' THEN
    RAISE EXCEPTION 'Paid expense reversal requires its dedicated receipt';
  END IF;
  IF EXISTS (SELECT 1 FROM accounting.period_expense_reversal r
    CROSS JOIN LATERAL jsonb_to_recordset(r.basis->'payments') p(entry_id integer, bank_entry_id integer)
    WHERE r.organization_id=NEW.organization_id AND NEW.correction_of IN (p.entry_id,p.bank_entry_id))
    OR EXISTS (SELECT 1 FROM accounting.line l
      WHERE l.entry_id=NEW.correction_of AND l.dimensions::jsonb ? 'supplier_claim_origin_id') THEN
    RAISE EXCEPTION 'Payment is part of a confirmed supplier claim';
  END IF;
  RETURN NEW;
END $guard$;
CREATE TRIGGER protect_claim_payment_evidence BEFORE INSERT ON accounting.entry
  FOR EACH ROW WHEN (NEW.correction_of IS NOT NULL OR NEW.rule_version='period-expense-reversal-v2')
  EXECUTE FUNCTION accounting.protect_claim_payment_evidence();

CREATE FUNCTION accounting.supplier_claim_refund_issue(org integer, code text, analytics jsonb,
    amount_byn numeric, posting_on date, source_transaction integer, own_entry integer)
RETURNS text LANGUAGE plpgsql STABLE AS $refund$
DECLARE claim_amount numeric; claim_entry integer; booked_on date; credits numeric;
        bank_source finance.bank_transaction; supplier_unp text;
BEGIN
  SELECT l.amount,e.id,e.posting_date,r.basis->>'supplier_bank_unp'
  INTO claim_amount,claim_entry,booked_on,supplier_unp
    FROM accounting.period_expense_reversal r JOIN accounting.entry e ON e.id=r.entry_id
    JOIN accounting.line l ON l.entry_id=e.id AND l.side='debit'
    WHERE r.organization_id=org AND e.rule_version='period-expense-reversal-v2'
      AND l.account_code=code AND l.dimensions::jsonb=analytics
      AND analytics->>'settlement_document'=('supplier-claim:' || r.original_entry_id);
  IF claim_amount IS NULL THEN RETURN 'Supplier claim account or reference does not match a posted claim'; END IF;
  IF posting_on<booked_on OR own_entry<=claim_entry THEN RETURN 'Supplier refund cannot precede the claim'; END IF;
  SELECT coalesce(sum(l.amount),0) INTO credits
    FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
    WHERE e.organization_id=org AND (own_entry IS NULL OR e.id<>own_entry)
      AND l.account_code=code AND l.side='credit' AND l.dimensions::jsonb=analytics;
  IF amount_byn<=0 OR amount_byn>claim_amount-credits THEN RETURN 'Supplier refund exceeds the claim balance'; END IF;
  SELECT s.* INTO bank_source FROM finance.bank_transaction s JOIN accounting.source_binding b
    ON b.source_id=s.id AND b.organization_id=org AND b.source_type='finance_bank_transaction' AND b.ownership='own'
    WHERE s.id=source_transaction;
  IF bank_source.id IS NULL OR bank_source.direction<>'receipt' OR bank_source.currency<>'BYN'
     OR bank_source.amount IS DISTINCT FROM amount_byn THEN
    RETURN 'Supplier refund requires its confirmed incoming bank statement';
  END IF;
  IF bank_source.occurred_on<booked_on THEN RETURN 'Supplier refund cannot precede the claim'; END IF;
  IF lower(btrim(bank_source.payer_name)) IS DISTINCT FROM lower(btrim(analytics->>'counterparty'))
     OR (supplier_unp IS NOT NULL AND nullif(btrim(bank_source.payer_unp),'') IS DISTINCT FROM supplier_unp) THEN
    RETURN 'Incoming bank counterparty does not match the supplier claim';
  END IF;
  RETURN NULL;
END $refund$;

CREATE FUNCTION accounting.verify_supplier_claim_line() RETURNS trigger LANGUAGE plpgsql AS $guard$
DECLARE e accounting.entry; account_row accounting.account; issue text; bank_source integer;
BEGIN
  SELECT * INTO STRICT e FROM accounting.entry WHERE id=NEW.entry_id;
  SELECT * INTO STRICT account_row FROM accounting.account WHERE id=NEW.account_id;
  IF NEW.category<>'asset' OR NEW.cash OR NEW.currency<>'BYN' OR NEW.quantity IS NOT NULL
     OR account_row.currency_tracking OR account_row.quantity_tracking THEN
    RAISE EXCEPTION 'Supplier claim must use a BYN asset account without cash or stock';
  END IF;
  IF NEW.side='debit' AND e.operation='period_expense_reversal' THEN
    PERFORM accounting.verify_period_expense_reversal(e.id);
    RETURN NULL;
  END IF;
  IF NEW.side<>'credit' OR NOT accounting.period_expense_bank_ground(e.organization_id,e.id,'receipt') THEN
    RAISE EXCEPTION 'Supplier refund requires its confirmed incoming bank statement';
  END IF;
  SELECT source_transaction_id INTO STRICT bank_source FROM accounting.bank_import_receipt WHERE entry_id=e.id;
  issue := accounting.supplier_claim_refund_issue(e.organization_id,NEW.account_code,NEW.dimensions::jsonb,
                                                  NEW.amount,e.posting_date,bank_source,e.id);
  IF issue IS NOT NULL THEN RAISE EXCEPTION '%', issue; END IF;
  RETURN NULL;
END $guard$;
CREATE CONSTRAINT TRIGGER verified_supplier_claim_line AFTER INSERT ON accounting.line
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
  WHEN (NEW.dimensions::jsonb ? 'supplier_claim_origin_id')
  EXECUTE FUNCTION accounting.verify_supplier_claim_line();
"""


def _replace(function, old, new):
    op.execute(f"""
      DO $change$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected expense reversal SQL definition';
        END IF;
        EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
      END $change$;
    """)


def _patches():
    return (
        (BASIS_FUNCTION, "payable accounting.line; vat jsonb;", "payable accounting.line; payments jsonb; vat jsonb;"),
        (BASIS_FUNCTION, OLD_MATCH, NEW_MATCH),
        (BASIS_FUNCTION, OLD_RESULT, NEW_RESULT),
        (VERIFY_FUNCTION, OLD_RULE, NEW_RULE),
        (VERIFY_FUNCTION, OLD_MESSAGE, NEW_MESSAGE),
        (VERIFY_FUNCTION, OLD_EXPECTED, NEW_EXPECTED),
        (VERIFY_FUNCTION, "AS ordinal FROM accounting.line WHERE entry_id=r.original_entry_id",
         "AS ordinal FROM accounting.line WHERE entry_id=r.original_entry_id AND side='debit'"),
        (VERIFY_FUNCTION, "AS ordinal FROM accounting.line WHERE entry_id=target",
         "AS ordinal FROM accounting.line WHERE entry_id=target AND side='credit'"),
    )


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(FUNCTIONS)
    for function, old, new in _patches():
        _replace(function, old, new)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.period_expense_reversal IN ACCESS EXCLUSIVE MODE;
      DO $history$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.period_expense_reversal WHERE basis ? 'payments') THEN
          RAISE EXCEPTION 'Cannot downgrade with paid expense reversal history';
        END IF;
      END $history$;
    """)
    for function, old, new in reversed(_patches()):
        _replace(function, new, old)
    op.execute("""
      DROP TRIGGER protect_claim_payment_evidence ON accounting.entry;
      DROP TRIGGER verified_supplier_claim_line ON accounting.line;
      DROP FUNCTION accounting.verify_supplier_claim_line();
      DROP FUNCTION accounting.supplier_claim_refund_issue(integer,text,jsonb,numeric,date,integer,integer);
      DROP FUNCTION accounting.protect_claim_payment_evidence();
      DROP FUNCTION accounting.period_expense_reversal_lines(jsonb,jsonb,text);
      DROP FUNCTION accounting.period_expense_payments(integer,integer,integer,integer);
      DROP FUNCTION accounting.period_expense_bank_ground(integer,integer,text);
    """)
