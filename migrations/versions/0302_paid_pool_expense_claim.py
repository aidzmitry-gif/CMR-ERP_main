"""Reuse verified supplier payments for mixed FIFO expense reversals."""

from alembic import op

revision = "0302"
down_revision = "0301"
branch_labels = None
depends_on = None

DDL = """
CREATE VIEW accounting.supplier_expense_reversals AS
  SELECT entry_id,original_entry_id,organization_id,basis FROM accounting.period_expense_reversal
  UNION ALL
  SELECT entry_id,original_entry_id,organization_id,basis || coalesce(basis->'supplier_payments','{}'::jsonb)
    FROM accounting.pool_expense_reversal;

CREATE FUNCTION accounting.pool_expense_payment_basis(
    org integer, original integer, payable integer, cutoff integer, booked_on date
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $payment$
DECLARE proof jsonb;
BEGIN
  IF NOT EXISTS (SELECT 1 FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
      WHERE l.id=payable AND e.id=original AND e.organization_id=org AND l.side='credit'
        AND l.category='liability' AND l.currency='BYN' AND l.account_code ~ '^60([.]|$)') THEN
    RETURN jsonb_build_object('error','Не подтверждено обязательство по акту поставщика.');
  END IF;
  proof := accounting.period_expense_payments(org,original,payable,cutoff);
  IF proof ? 'error' THEN RETURN proof; END IF;
  IF (proof->>'last_payment_on')::date>booked_on OR EXISTS (
      SELECT 1 FROM accounting.supplier_plan_payment_return r
      WHERE r.organization_id=org AND r.expense_entry_id=original AND r.posting_date>booked_on
        AND (cutoff IS NULL OR r.entry_id<cutoff)
  ) THEN
    RETURN jsonb_build_object('error','Дата сторно раньше проведённой оплаты или её банковского возврата.');
  END IF;
  RETURN proof;
END $payment$;
"""

VERIFY = "accounting.verify_pool_expense_reversal(integer)"
REVERSALS = "accounting.supplier_expense_reversals r"
PERIOD_ONLY = "accounting.period_expense_reversal r"
LEGACY_ONLY = "OR e.rule_version IS DISTINCT FROM 'pool-expense-reversal-v1'"
BOTH_RULES = "OR coalesce(e.rule_version,'') NOT IN ('pool-expense-reversal-v1','pool-expense-reversal-v2')"
OLD_CLAIM = """OR r.command->'supplier_claim_account' IS DISTINCT FROM 'null'::jsonb
          AND r.command ? 'supplier_claim_account'"""
NEW_CLAIM = """OR e.rule_version='pool-expense-reversal-v1' AND (
          r.command->>'supplier_claim_account' IS NOT NULL OR r.basis ? 'supplier_payments')"""
OLD_SETTLEMENTS = """OR EXISTS (
         SELECT 1 FROM accounting.entry prior JOIN accounting.line l ON l.entry_id=prior.id
         WHERE prior.organization_id=r.organization_id AND prior.id NOT IN (target,r.original_entry_id)
           AND l.account_code ~ '^60([.]|$)'
           AND accounting.period_expense_reference(l.dimensions::jsonb,payable.dimensions::jsonb)
     ) THEN"""
NEW_SETTLEMENTS = """OR EXISTS (
         SELECT 1 FROM accounting.entry prior JOIN accounting.line l ON l.entry_id=prior.id
         WHERE prior.organization_id=r.organization_id AND prior.id NOT IN (target,r.original_entry_id)
           AND (e.rule_version='pool-expense-reversal-v1' OR prior.id>target)
           AND l.account_code ~ '^60([.]|$)'
           AND accounting.period_expense_reference(l.dimensions::jsonb,payable.dimensions::jsonb)
     ) THEN"""
OLD_DEBITS = """expected := expected || jsonb_build_array(jsonb_build_array(payable.account_code,
                 payable.dimensions::jsonb,payable.amount,'debit'));"""
NEW_DEBITS = """unpaid := payable.amount;
  IF e.rule_version='pool-expense-reversal-v2' THEN
    proof := accounting.pool_expense_payment_basis(r.organization_id,r.original_entry_id,payable.id,target,e.posting_date);
    IF proof ? 'error' OR proof IS DISTINCT FROM r.basis->'supplier_payments' THEN
      RAISE EXCEPTION 'Mixed expense reversal needs the exact verified supplier payment basis';
    END IF;
    paid := coalesce((proof->>'paid_byn')::numeric,0);
    unpaid := unpaid-paid;
    IF (paid>0 AND coalesce(r.command->>'supplier_claim_account','') !~ '^76[.]3([.]|$)')
       OR (paid=0 AND r.command->>'supplier_claim_account' IS NOT NULL) THEN
      RAISE EXCEPTION 'Mixed expense reversal requires a supplier claim only for the paid amount';
    END IF;
  END IF;
  IF unpaid>0 THEN
    expected := expected || jsonb_build_array(jsonb_build_array(payable.account_code,
                 payable.dimensions::jsonb,unpaid,'debit'));
  END IF;
  IF paid>0 THEN
    expected := expected || jsonb_build_array(jsonb_build_array(r.command->>'supplier_claim_account',
      jsonb_build_object('counterparty',payable.dimensions->>'counterparty',
        'contract',payable.dimensions->>'contract','settlement_document','supplier-claim:' || r.original_entry_id,
        'supplier_claim_origin_id',r.original_entry_id::text),paid,'debit'));
  END IF;"""

PERIOD_CLAIM = "IF NEW.side='debit' AND e.operation='period_expense_reversal' THEN"
POOL_CLAIM = """IF NEW.side='debit' AND e.operation='pool_expense_reversal' THEN
    PERFORM accounting.verify_pool_expense_reversal(e.id);
    RETURN NULL;
  END IF;
  """ + PERIOD_CLAIM

PATCHES = (
    (VERIFY, "original_date date;", "original_date date; proof jsonb; paid numeric := 0; unpaid numeric;"),
    (VERIFY, LEGACY_ONLY, BOTH_RULES),
    (VERIFY, OLD_CLAIM, NEW_CLAIM),
    (VERIFY, OLD_SETTLEMENTS, NEW_SETTLEMENTS),
    (VERIFY, OLD_DEBITS, NEW_DEBITS),
    ("accounting.verify_supplier_claim_line()", PERIOD_CLAIM, POOL_CLAIM),
    ("accounting.supplier_claim_refund_issue(integer,text,jsonb,numeric,date,integer,integer)", PERIOD_ONLY, REVERSALS),
    ("accounting.supplier_claim_refund_issue(integer,text,jsonb,numeric,date,integer,integer)",
     "e.rule_version='period-expense-reversal-v2'", "e.rule_version IN ('period-expense-reversal-v2','pool-expense-reversal-v2')"),
    ("accounting.protect_claim_payment_evidence()", PERIOD_ONLY, REVERSALS),
    ("accounting.supplier_expense_plan_open(integer,accounting.line,date)", PERIOD_ONLY, REVERSALS),
    ("accounting.guard_supplier_expense_payment_plan()", PERIOD_ONLY, REVERSALS),
    ("accounting.requires_supplier_payment_return(integer,integer)", PERIOD_ONLY, REVERSALS),
    ("accounting.guard_supplier_plan_payment_return()", PERIOD_ONLY, REVERSALS),
    ("accounting.guard_supplier_expense_payment_term()", PERIOD_ONLY, REVERSALS),
)


def _replace(function, old, new):
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$before${old}$before$))<>2 THEN
          RAISE EXCEPTION 'Unexpected supplier claim definition for {function}';
        END IF;
        EXECUTE replace(body,$before${old}$before$,$after${new}$after$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(DDL)
    for function, before, after in PATCHES:
        _replace(function, before, after)
    op.execute("""
      CREATE CONSTRAINT TRIGGER complete_paid_pool_expense_marker AFTER INSERT ON accounting.entry
      DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
      WHEN (NEW.rule_version='pool-expense-reversal-v2' AND NEW.operation<>'pool_expense_reversal'
            AND NEW.source NOT LIKE 'pool-expense-reversal:%')
      EXECUTE FUNCTION accounting.check_pool_expense_reversal();
    """)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $isolation$ BEGIN
        IF current_setting('transaction_isolation') <> 'read committed' THEN
          RAISE EXCEPTION 'Mixed expense settlement downgrade requires read committed isolation';
        END IF;
      END $isolation$;
      LOCK TABLE accounting.entry, accounting.pool_expense_reversal IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.pool_expense_reversal r JOIN accounting.entry e ON e.id=r.entry_id
                   WHERE e.rule_version='pool-expense-reversal-v2') THEN
          RAISE EXCEPTION 'Cannot downgrade with mixed expense supplier settlement receipts';
        END IF;
      END $guard$;
      DROP TRIGGER complete_paid_pool_expense_marker ON accounting.entry;
    """)
    for function, before, after in reversed(PATCHES):
        _replace(function, after, before)
    op.execute("""
      DROP FUNCTION accounting.pool_expense_payment_basis(integer,integer,integer,integer,date);
      DROP VIEW accounting.supplier_expense_reversals;
    """)
