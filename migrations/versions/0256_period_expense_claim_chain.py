"""Preserve unrefunded supplier payments across the chain of expense corrections."""

from alembic import op

revision = "0256"
down_revision = "0255"
branch_labels = None
depends_on = None

PLAN_SIGNATURE = "accounting.period_expense_claim_plan(integer,integer,jsonb,text,numeric,date,integer)"
PLAN = """
CREATE FUNCTION accounting.period_expense_claim_plan(
    org integer, original integer, reversal_basis jsonb, claim_account text,
    payable_amount numeric, discovered date, cutoff integer
) RETURNS jsonb LANGUAGE sql STABLE AS $plan$
    WITH RECURSIVE ancestry(origin) AS (
        SELECT c.original_entry_id FROM accounting.period_expense_correction c
        WHERE c.organization_id=org AND c.replacement_entry_id=original
        UNION ALL
        SELECT c.original_entry_id FROM ancestry a JOIN accounting.period_expense_correction c
          ON c.organization_id=org AND c.replacement_entry_id=a.origin
    ), claim_sources AS (
        SELECT a.origin,l.account_code,l.dimensions::jsonb AS analytics,
               l.amount-coalesce(spent.amount,0) AS available,r.basis->>'supplier_bank_unp' AS tax_id,
               1 AS priority,spent.last_on
        FROM ancestry a JOIN accounting.period_expense_correction c ON c.original_entry_id=a.origin
        JOIN accounting.period_expense_reversal r ON r.entry_id=c.reversal_entry_id
        JOIN accounting.entry e ON e.id=r.entry_id
        JOIN accounting.line l ON l.entry_id=e.id AND l.side='debit' AND l.dimensions::jsonb ? 'supplier_claim_origin_id'
        LEFT JOIN LATERAL (
            SELECT sum(m.amount) AS amount,max(b.posting_date) AS last_on
            FROM accounting.line m JOIN accounting.entry b ON b.id=m.entry_id
            WHERE b.organization_id=org AND b.id>e.id AND (cutoff IS NULL OR b.id<cutoff)
              AND m.side='credit' AND m.account_code=l.account_code AND m.dimensions::jsonb=l.dimensions::jsonb
        ) spent ON true
        WHERE e.posting_date<=discovered AND (cutoff IS NULL OR e.id<cutoff)
        UNION ALL
        SELECT original,claim_account,
               jsonb_build_object('counterparty',l.dimensions->>'counterparty','contract',l.dimensions->>'contract',
                                  'settlement_document','supplier-claim:'||original,'supplier_claim_origin_id',original::text),
               (reversal_basis->>'paid_byn')::numeric,reversal_basis->>'supplier_bank_unp',0,NULL::date
        FROM accounting.line l
        WHERE l.id=(reversal_basis->>'payable_line_id')::integer AND l.entry_id=original
          AND (reversal_basis->>'paid_byn')::numeric>0
    ), allocated AS (
        SELECT *,least(available,greatest(payable_amount-coalesce(sum(available) OVER (
            ORDER BY priority,origin ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
        ),0),0)) AS used
        FROM claim_sources WHERE available>0
    )
    SELECT CASE WHEN EXISTS (SELECT 1 FROM claim_sources WHERE last_on>discovered)
        THEN jsonb_build_object('error','Supplier claim has posted movements after the correction date')
        WHEN count(DISTINCT tax_id) FILTER (WHERE used>0)>1
        THEN jsonb_build_object('error','Supplier payment sources have conflicting bank tax identifiers')
        ELSE jsonb_build_object(
            'sources',coalesce(jsonb_agg(jsonb_build_object(
                'origin_entry_id',origin,'account',account_code,'dimensions',analytics,
                'amount_byn',used::numeric(20,2)::text
            ) ORDER BY priority,origin) FILTER (WHERE used>0),'[]'::jsonb),
            'transferred_byn',coalesce(sum(used),0)::numeric(20,2)::text,
            'remaining_byn',coalesce(sum(available-used),0)::numeric(20,2)::text,
            'supplier_unp',max(tax_id) FILTER (WHERE used>0))
        END
    FROM allocated
$plan$;
"""

LEGACY_EXPECTED = """SELECT * INTO STRICT claim FROM accounting.line WHERE entry_id=reversed_entry.id
        AND dimensions::jsonb ? 'supplier_claim_origin_id';
    expected := jsonb_build_array(
        jsonb_build_array(new_payable.account_code,'liability',false,'BYN',transferred,NULL,
            new_payable.dimensions::jsonb,'debit'),
        jsonb_build_array(claim.account_code,'asset',false,'BYN',transferred,NULL,claim.dimensions::jsonb,'credit')
    );"""

CHAIN_EXPECTED = """SELECT * INTO claim FROM accounting.line WHERE entry_id=reversed_entry.id
        AND dimensions::jsonb ? 'supplier_claim_origin_id';
    IF plan IS NULL THEN
        expected := jsonb_build_array(
            jsonb_build_array(new_payable.account_code,'liability',false,'BYN',transferred,NULL,
                new_payable.dimensions::jsonb,'debit'),
            jsonb_build_array(claim.account_code,'asset',false,'BYN',transferred,NULL,claim.dimensions::jsonb,'credit')
        );
    ELSE
        SELECT jsonb_build_array(jsonb_build_array(new_payable.account_code,'liability',false,'BYN',transferred,NULL,
            new_payable.dimensions::jsonb,'debit')) || jsonb_agg(jsonb_build_array(
                s.line->>'account','asset',false,'BYN',(s.line->>'amount_byn')::numeric,NULL,s.line->'dimensions','credit'
            ) ORDER BY s.ordinality)
        INTO expected FROM jsonb_array_elements(plan->'sources') WITH ORDINALITY AS s(line,ordinality);
    END IF;"""

TRANSFER = "transferred := least(coalesce((r.basis->>'paid_byn')::numeric,0),new_payable.amount);"
TRANSFER_CHAIN = """IF c.basis::jsonb ? 'claim_chain' THEN
        plan := accounting.period_expense_claim_plan(c.organization_id,original,r.basis::jsonb,
            r.command->>'supplier_claim_account',new_payable.amount,discovered,
            coalesce(c.allocation_entry_id,c.replacement_entry_id));
        IF plan ? 'error' OR plan IS DISTINCT FROM c.basis::jsonb->'claim_chain' THEN
            RAISE EXCEPTION 'Supplier payment allocation no longer matches the available claims';
        END IF;
        transferred := (plan->>'transferred_byn')::numeric;
    ELSE
        transferred := least(coalesce((r.basis->>'paid_byn')::numeric,0),new_payable.amount);
    END IF;"""

TRIGGER = """CREATE CONSTRAINT TRIGGER verified_expense_correction_allocation AFTER INSERT ON accounting.entry
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN (NEW.operation='period_expense_allocation' OR NEW.rule_version {rules}
          OR NEW.source LIKE 'period-expense-allocation:%')
    EXECUTE FUNCTION accounting.expense_correction_allocation_guard();"""


def _replace(function, old, new):
    op.execute(f"""
      DO $change$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected correction chain SQL definition';
        END IF;
        EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
      END $change$;
    """)


def _patches():
    verify = "accounting.verify_period_expense_correction(integer)"
    receipt = "accounting.expense_correction_receipt_guard()"
    payments = "accounting.period_expense_payments(integer,integer,integer,integer)"
    return (
        (verify, "expected jsonb; actual jsonb;", "expected jsonb; actual jsonb; plan jsonb;"),
        (verify, TRANSFER, TRANSFER_CHAIN),
        (verify, LEGACY_EXPECTED, CHAIN_EXPECTED),
        (verify, "allocated.rule_version<>'period-expense-allocation-v1'",
         "allocated.rule_version<>(CASE WHEN plan IS NULL THEN 'period-expense-allocation-v1' ELSE 'period-expense-allocation-v2' END)"),
        (receipt, "PERFORM accounting.verify_period_expense_correction(NEW.original_entry_id);",
         """IF NOT (NEW.basis::jsonb ? 'claim_chain') THEN
        RAISE EXCEPTION 'Expense correction requires its resolved claim chain';
    END IF;
    PERFORM accounting.verify_period_expense_correction(NEW.original_entry_id);"""),
        (payments, "SELECT r.basis->>'supplier_bank_unp', c.original_entry_id",
         """SELECT CASE WHEN c.basis::jsonb ? 'claim_chain' THEN c.basis #>> '{claim_chain,supplier_unp}'
                  ELSE r.basis->>'supplier_bank_unp' END, c.original_entry_id"""),
    )


def _replace_trigger(rules):
    op.execute("DROP TRIGGER verified_expense_correction_allocation ON accounting.entry;")
    op.execute(TRIGGER.format(rules=rules))


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(PLAN)
    for function, old, new in _patches():
        _replace(function, old, new)
    _replace_trigger("IN ('period-expense-allocation-v1','period-expense-allocation-v2')")


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.period_expense_correction IN ACCESS EXCLUSIVE MODE;
      DO $history$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.period_expense_correction WHERE basis::jsonb ? 'claim_chain') THEN
          RAISE EXCEPTION 'Cannot downgrade with chained expense correction history';
        END IF;
      END $history$;
    """)
    for function, old, new in reversed(_patches()):
        _replace(function, new, old)
    _replace_trigger("='period-expense-allocation-v1'")
    op.execute(f"DROP FUNCTION {PLAN_SIGNATURE}")
