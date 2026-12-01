"""Protect the original, reversal, replacement and any reallocated supplier payment."""

from alembic import op

revision = "0255"
down_revision = "0254"
branch_labels = None
depends_on = None

DDL = """
CREATE TABLE accounting.period_expense_correction (
    original_entry_id integer PRIMARY KEY REFERENCES accounting.late_cost_receipt(entry_id),
    reversal_entry_id integer NOT NULL UNIQUE REFERENCES accounting.period_expense_reversal(entry_id),
    replacement_entry_id integer NOT NULL UNIQUE REFERENCES accounting.late_cost_receipt(entry_id),
    allocation_entry_id integer UNIQUE REFERENCES accounting.entry(id),
    organization_id integer NOT NULL REFERENCES accounting.organization(id),
    request_key varchar(36) NOT NULL,
    basis json NOT NULL,
    basis_digest varchar(64) NOT NULL,
    CONSTRAINT uq_period_expense_correction_request UNIQUE (organization_id, request_key)
);

CREATE FUNCTION accounting.verify_period_expense_correction(original integer) RETURNS void
LANGUAGE plpgsql AS $correction$
DECLARE c accounting.period_expense_correction; r accounting.period_expense_reversal;
    original_primary accounting.late_cost_receipt; replacement accounting.late_cost_receipt;
    old_entry accounting.entry; new_entry accounting.entry; reversed_entry accounting.entry;
    allocated accounting.entry; claim accounting.line; old_payable accounting.line; new_payable accounting.line;
    command jsonb; discovered date; transferred numeric; expected jsonb; actual jsonb;
BEGIN
    SELECT * INTO STRICT c FROM accounting.period_expense_correction WHERE original_entry_id=original;
    SELECT * INTO STRICT r FROM accounting.period_expense_reversal WHERE entry_id=c.reversal_entry_id;
    SELECT * INTO STRICT original_primary FROM accounting.late_cost_receipt WHERE entry_id=original;
    SELECT * INTO STRICT replacement FROM accounting.late_cost_receipt WHERE entry_id=c.replacement_entry_id;
    SELECT * INTO STRICT old_entry FROM accounting.entry WHERE id=original;
    SELECT * INTO STRICT reversed_entry FROM accounting.entry WHERE id=c.reversal_entry_id;
    SELECT * INTO STRICT new_entry FROM accounting.entry WHERE id=c.replacement_entry_id;
    SELECT * INTO STRICT old_payable FROM accounting.line WHERE entry_id=original AND side='credit';
    SELECT * INTO STRICT new_payable FROM accounting.line WHERE entry_id=c.replacement_entry_id AND side='credit';
    command := c.basis::jsonb->'command';
    discovered := (command->>'discovered_on')::date;
    IF c.request_key IS DISTINCT FROM (c.request_key::uuid)::text
       OR c.basis_digest IS DISTINCT FROM accounting.financial_sha(c.basis::jsonb)
       OR (c.basis->>'original_entry_id')::integer IS DISTINCT FROM original
       OR original_primary.organization_id<>c.organization_id OR replacement.organization_id<>c.organization_id
       OR old_entry.organization_id<>c.organization_id OR new_entry.organization_id<>c.organization_id
       OR reversed_entry.organization_id<>c.organization_id OR r.organization_id<>c.organization_id
       OR r.original_entry_id<>original OR replacement.expense_id=original_primary.expense_id
       OR r.request_key<>c.request_key OR replacement.request_key<>c.request_key
       OR original>=reversed_entry.id OR reversed_entry.id>=new_entry.id
       OR replacement.expense_id IS DISTINCT FROM (command->>'replacement_expense_id')::integer
       OR r.command::jsonb IS DISTINCT FROM command->'reversal'
       OR replacement.command::jsonb IS DISTINCT FROM command->'replacement'
       OR r.basis_digest IS DISTINCT FROM c.basis->>'reversal_digest'
       OR replacement.calculation->>'basis_digest' IS DISTINCT FROM c.basis->>'replacement_basis_digest'
       OR replacement.digest IS DISTINCT FROM c.basis->>'replacement_digest'
       OR reversed_entry.actor<>new_entry.actor OR replacement.actor<>new_entry.actor
       OR new_entry.rule_version<>'late-cost-byn-v1'
       OR replacement.calculation #>> '{history,document,expense_scope}' IS DISTINCT FROM 'period'
       OR replacement.calculation #>> '{history,document,currency}' IS DISTINCT FROM 'BYN'
       OR reversed_entry.policy_id<>new_entry.policy_id
       OR new_entry.posting_date IS DISTINCT FROM discovered OR reversed_entry.posting_date IS DISTINCT FROM discovered
       OR discovered > (CURRENT_TIMESTAMP AT TIME ZONE 'Europe/Minsk')::date
       OR discovered < greatest(old_entry.posting_date,new_entry.document_date,new_entry.operation_date)
       OR extract(year FROM discovered) IS DISTINCT FROM extract(year FROM old_entry.operation_date)
       OR old_payable.dimensions->>'counterparty' IS DISTINCT FROM new_payable.dimensions->>'counterparty'
       OR old_payable.dimensions->>'contract' IS DISTINCT FROM new_payable.dimensions->>'contract'
       OR new_payable.dimensions->>'settlement_document' IS NOT DISTINCT FROM r.command->>'document_reference'
       OR EXISTS (
           SELECT 1 FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
           WHERE e.organization_id=c.organization_id AND e.id<new_entry.id AND l.account_code ~ '^60([.]|$)'
             AND accounting.period_expense_reference(l.dimensions::jsonb,new_payable.dimensions::jsonb)
       ) THEN
        RAISE EXCEPTION 'Expense correction must bind its reviewed original, reversal and distinct replacement';
    END IF;
    PERFORM accounting.verify_period_expense_reversal(reversed_entry.id);
    transferred := least(coalesce((r.basis->>'paid_byn')::numeric,0),new_payable.amount);
    IF transferred=0 THEN
        IF c.allocation_entry_id IS NOT NULL OR c.basis->>'allocation_digest' IS NOT NULL THEN
            RAISE EXCEPTION 'Unpaid expense correction cannot allocate a payment';
        END IF;
        RETURN;
    END IF;
    SELECT * INTO STRICT allocated FROM accounting.entry WHERE id=c.allocation_entry_id;
    SELECT * INTO STRICT claim FROM accounting.line WHERE entry_id=reversed_entry.id
        AND dimensions::jsonb ? 'supplier_claim_origin_id';
    expected := jsonb_build_array(
        jsonb_build_array(new_payable.account_code,'liability',false,'BYN',transferred,NULL,
            new_payable.dimensions::jsonb,'debit'),
        jsonb_build_array(claim.account_code,'asset',false,'BYN',transferred,NULL,claim.dimensions::jsonb,'credit')
    );
    SELECT jsonb_agg(jsonb_build_array(account_code,category,cash,currency,amount,quantity,
        dimensions::jsonb,side) ORDER BY id) INTO actual FROM accounting.line WHERE entry_id=allocated.id;
    IF allocated.id<=new_entry.id OR allocated.organization_id<>c.organization_id
       OR allocated.actor<>new_entry.actor OR allocated.opening OR allocated.correction_of IS NOT NULL
       OR allocated.operation<>'period_expense_allocation' OR allocated.rule_version<>'period-expense-allocation-v1'
       OR allocated.source<>('period-expense-allocation:'||original) OR allocated.source_version<>1
       OR allocated.policy_id<>new_entry.policy_id OR allocated.posting_date<>discovered
       OR allocated.document_date<>discovered OR allocated.operation_date<>discovered
       OR allocated.digest IS DISTINCT FROM c.basis->>'allocation_digest'
       OR allocated.digest IS DISTINCT FROM accounting.financial_sha(accounting.financial_posting_body(allocated.id))
       OR EXISTS (
           SELECT 1 FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
           WHERE e.organization_id=c.organization_id AND reversed_entry.id<e.id AND e.id<allocated.id
             AND ((l.account_code=claim.account_code AND l.dimensions::jsonb=claim.dimensions::jsonb)
                  OR (e.id<>new_entry.id AND l.account_code ~ '^60([.]|$)'
                      AND accounting.period_expense_reference(l.dimensions::jsonb,new_payable.dimensions::jsonb)))
       )
       OR actual IS DISTINCT FROM expected THEN
        RAISE EXCEPTION 'Supplier payment allocation must match the confirmed expense correction';
    END IF;
END $correction$;

CREATE FUNCTION accounting.expense_correction_receipt_guard() RETURNS trigger LANGUAGE plpgsql AS $guard$
BEGIN
    IF (SELECT count(*) FROM accounting.entry_transaction t WHERE t.root_transaction=txid_current()
        AND t.entry_id IN (NEW.reversal_entry_id,NEW.replacement_entry_id,NEW.allocation_entry_id)) <>
        num_nonnulls(NEW.reversal_entry_id,NEW.replacement_entry_id,NEW.allocation_entry_id) THEN
        RAISE EXCEPTION 'Expense correction and its postings must be saved in one transaction';
    END IF;
    PERFORM accounting.verify_period_expense_correction(NEW.original_entry_id);
    RETURN NULL;
END $guard$;
CREATE CONSTRAINT TRIGGER verified_expense_correction AFTER INSERT ON accounting.period_expense_correction
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION accounting.expense_correction_receipt_guard();
CREATE TRIGGER immutable_expense_correction BEFORE UPDATE OR DELETE ON accounting.period_expense_correction
    FOR EACH ROW EXECUTE FUNCTION accounting.reject_history_mutation();
CREATE TRIGGER no_truncate_expense_correction BEFORE TRUNCATE ON accounting.period_expense_correction
    FOR EACH STATEMENT EXECUTE FUNCTION accounting.reject_history_mutation();

CREATE FUNCTION accounting.expense_correction_allocation_guard() RETURNS trigger LANGUAGE plpgsql AS $guard$
DECLARE original integer;
BEGIN
    SELECT original_entry_id INTO original
    FROM accounting.period_expense_correction WHERE allocation_entry_id=NEW.id;
    IF original IS NULL THEN RAISE EXCEPTION 'Supplier allocation has no expense correction receipt'; END IF;
    PERFORM accounting.verify_period_expense_correction(original);
    RETURN NULL;
END $guard$;
CREATE CONSTRAINT TRIGGER verified_expense_correction_allocation AFTER INSERT ON accounting.entry
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN (NEW.operation='period_expense_allocation' OR NEW.rule_version='period-expense-allocation-v1'
          OR NEW.source LIKE 'period-expense-allocation:%')
    EXECUTE FUNCTION accounting.expense_correction_allocation_guard();
"""

PRIOR_ALLOCATION = """IF fact.operation='period_expense_allocation' THEN
      SELECT r.basis->>'supplier_bank_unp', c.original_entry_id INTO payment_unp, prior_original
      FROM accounting.period_expense_correction c
      JOIN accounting.period_expense_reversal r ON r.entry_id=c.reversal_entry_id
      WHERE c.organization_id=org AND c.allocation_entry_id=fact.entry_id AND c.replacement_entry_id=original;
      IF prior_original IS NULL THEN
        RETURN jsonb_build_object('error','Supplier allocation has no reviewed expense correction');
      END IF;
      IF known_unp IS NOT NULL AND payment_unp IS NOT NULL AND known_unp<>payment_unp THEN
        RETURN jsonb_build_object('error','Supplier payments have conflicting bank tax identifiers');
      END IF;
      known_unp := coalesce(known_unp,payment_unp);
      paid := paid+fact.amount;
      last_on := greatest(last_on,fact.posting_date);
      evidence := evidence || jsonb_build_array(jsonb_build_object('entry_id',fact.entry_id,
        'line_id',fact.line_id,'bank_entry_id',NULL,'expense_correction_origin_id',prior_original,
        'digest',fact.digest,'posting_date',fact.posting_date,'amount_byn',fact.amount::text));
      CONTINUE;
    END IF;
    bank := NULL;"""

ALLOCATION_LINE = """IF NEW.side='credit' AND e.operation='period_expense_allocation' THEN
    PERFORM accounting.verify_period_expense_correction((
      SELECT original_entry_id FROM accounting.period_expense_correction WHERE allocation_entry_id=e.id
    ));
    RETURN NULL;
  END IF;"""


def _replace(function, old, new):
    op.execute(f"""
      DO $change$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected expense correction SQL definition';
        END IF;
        EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
      END $change$;
    """)


def _patches():
    payments = "accounting.period_expense_payments(integer,integer,integer,integer)"
    supplier_line = "accounting.verify_supplier_claim_line()"
    anchor = "IF NEW.side<>'credit' OR NOT accounting.period_expense_bank_ground"
    return (
        (payments, "bank_on date; known_unp text;", "bank_on date; prior_original integer; known_unp text;"),
        (payments, "bank := NULL;", PRIOR_ALLOCATION),
        (supplier_line, anchor, ALLOCATION_LINE + "\n  " + anchor),
    )


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(DDL)
    for function, old, new in _patches():
        _replace(function, old, new)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.period_expense_correction IN ACCESS EXCLUSIVE MODE;
      DO $history$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.period_expense_correction) THEN
          RAISE EXCEPTION 'Cannot downgrade with period expense correction history';
        END IF;
      END $history$;
    """)
    for function, old, new in reversed(_patches()):
        _replace(function, new, old)
    op.execute("""
      DROP TRIGGER verified_expense_correction_allocation ON accounting.entry;
      DROP TABLE accounting.period_expense_correction;
      DROP FUNCTION accounting.expense_correction_allocation_guard();
      DROP FUNCTION accounting.expense_correction_receipt_guard();
      DROP FUNCTION accounting.verify_period_expense_correction(integer);
    """)
