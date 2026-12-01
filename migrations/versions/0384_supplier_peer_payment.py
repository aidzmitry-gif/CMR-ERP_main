"""Require a verified bank receipt to settle the remaining act with a repeated supplier number."""

from pathlib import Path

from alembic import op

revision = "0384"
down_revision = "0383"
branch_labels = None
depends_on = None

VERIFIER = "accounting.verify_pool_expense_reversal_structure(integer)"
PROTECT = "accounting.protect_pool_expense_reversal()"
OPEN = "accounting.supplier_expense_plan_open(integer,accounting.line,date)"
BASE_OPEN = "IF paid ? 'error' THEN RETURN NULL; END IF;"
PEER_OPEN = """IF paid ? 'error' THEN
          RETURN accounting.supplier_peer_balance(org,origin.entry_id,as_of,NULL);
        END IF;"""
PROTECTED_REFERENCE = "WHERE r.entry_id<>NEW.entry_id AND"
BANK_CANDIDATE = """WHERE r.entry_id<>NEW.entry_id
          AND (e.operation<>'bank_settlement' OR NEW.currency<>'BYN' OR NEW.cash OR NEW.category<>'liability')
          AND"""
AFTER_REVERSAL = "AND (e.rule_version='pool-expense-reversal-v1' OR prior.id>target)"
VERIFIED_AFTER_REVERSAL = AFTER_REVERSAL + """
           AND NOT (e.rule_version='pool-expense-reversal-v2'
             AND accounting.supplier_peer_bank_after_reversal(r.organization_id,target,l))"""


def _change(reverse: bool = False) -> None:
    for function, old, new in (
        (OPEN, BASE_OPEN, PEER_OPEN),
        (PROTECT, PROTECTED_REFERENCE, BANK_CANDIDATE),
        (VERIFIER, AFTER_REVERSAL, VERIFIED_AFTER_REVERSAL),
    ):
        if reverse:
            old, new = new, old
        op.execute(f"""
            DO $change$
            DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
            BEGIN
              IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
                RAISE EXCEPTION 'Unexpected supplier peer payment definition for {function}';
              END IF;
              EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
            END $change$;
        """)


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _change()


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
        DO $$ BEGIN
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Supplier peer payment downgrade requires read committed isolation';
          END IF;
        END $$;
        LOCK TABLE accounting.entry, accounting.line, accounting.pool_expense_reversal,
          accounting.supplier_expense_payment_plan, accounting.bank_import_receipt IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM accounting.supplier_plan_fulfillment fulfillment
            JOIN LATERAL accounting.supplier_peer_reversal_pair(
              fulfillment.organization_id,fulfillment.expense_entry_id,fulfillment.posting_date,NULL
            ) pair ON pair.reversal_entry<fulfillment.entry_id
          ) OR EXISTS (
            SELECT 1 FROM (
              SELECT DISTINCT ON (organization_id,plan_id) *
              FROM accounting.supplier_expense_payment_plan
              ORDER BY organization_id,plan_id,revision DESC
            ) plan
            JOIN LATERAL accounting.supplier_peer_reversal_pair(
              plan.organization_id,plan.expense_entry_id,
              greatest(plan.planned_on,(statement_timestamp() AT TIME ZONE 'Europe/Minsk')::date),NULL
            ) pair ON true
            WHERE plan.state IN ('planned','approved')
          ) THEN
            RAISE EXCEPTION 'Cannot downgrade with supplier peer plans or posted payments';
          END IF;
        END $$;
        DROP TRIGGER require_supplier_peer_bank_receipt ON accounting.line;
    """)
    _change(reverse=True)
    op.execute("""
        DROP FUNCTION accounting.require_supplier_peer_bank_receipt();
        DROP FUNCTION accounting.supplier_peer_bank_after_reversal(integer,integer,accounting.line);
        DROP FUNCTION accounting.supplier_peer_balance(integer,integer,date,timestamptz);
        DROP FUNCTION accounting.supplier_peer_bank_target(integer,accounting.line);
        DROP FUNCTION accounting.supplier_peer_reversal_pair(integer,integer,date,timestamptz);
    """)
