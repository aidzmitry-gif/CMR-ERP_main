"""Allow mixed expense reversal beside distinct, verified unpaid supplier acts."""

from alembic import op

revision = "0383"
down_revision = "0382"
branch_labels = None
depends_on = None

BASIS = "accounting.pool_expense_payment_basis(integer,integer,integer,integer,date)"
OLD_GUARD = "IF proof ? 'error' THEN RETURN proof; END IF;"
NEW_GUARD = """IF proof ? 'error' THEN
    IF NOT accounting.pool_expense_has_only_unpaid_peers(org,original,payable,cutoff) THEN
      RETURN proof;
    END IF;
    proof := '{}'::jsonb;
  END IF;"""

PROOF = """
CREATE FUNCTION accounting.pool_expense_has_only_unpaid_peers(
    org integer, original integer, payable integer, cutoff integer
) RETURNS boolean LANGUAGE sql STABLE AS $peers$
  WITH position AS (
    SELECT l.* FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
    WHERE l.id=payable AND e.id=original AND e.organization_id=org
  ), movements AS (
    SELECT e.id AS entry_id, e.source, e.source_version, e.operation, e.rule_version,
           e.document_date, e.opening, e.correction_of, e.digest, l.id AS line_id, l.amount,
           l.side, l.category, l.cash, l.currency, l.account_code, l.dimensions::jsonb AS dimensions
    FROM position p JOIN accounting.entry e ON e.organization_id=org
    JOIN accounting.line l ON l.entry_id=e.id
    WHERE l.account_code ~ '^60([.]|$)' AND (cutoff IS NULL OR e.id<cutoff)
      AND (e.id=original OR accounting.period_expense_reference(l.dimensions::jsonb,p.dimensions::jsonb))
  ), proved AS (
    SELECT m.*, d.id AS expense_id, r.document::jsonb AS document
    FROM movements m CROSS JOIN position p
    JOIN procurement.additional_expense_document d
      ON d.organization_id=org AND m.source='procurement:additional-expense:'||d.id
    JOIN procurement.additional_expense_revision r ON r.expense_id=d.id AND r.version=m.source_version
    LEFT JOIN accounting.late_pool_package pool ON pool.late_entry_id=m.entry_id
      AND pool.organization_id=org AND pool.digest=m.digest
    LEFT JOIN accounting.late_cost_receipt receipt ON receipt.entry_id=m.entry_id
      AND receipt.organization_id=org AND receipt.expense_id=d.id AND receipt.source_version=r.version
      AND receipt.digest=m.digest
    WHERE m.operation='inventory_late_cost' AND m.side='credit' AND m.category='liability'
      AND m.currency='BYN' AND m.amount>0 AND NOT m.cash AND NOT m.opening AND m.correction_of IS NULL
      AND m.account_code=p.account_code AND m.dimensions=p.dimensions::jsonb
      AND r.document->>'currency'='BYN' AND r.document->>'document_date'=m.document_date::text
      AND r.document->>'invoice_reference'=m.dimensions->>'settlement_document'
      AND m.amount=CASE WHEN r.document->>'amount' ~ '^[0-9]+([.][0-9]+)?$'
                         THEN (r.document->>'amount')::numeric END
      AND r.document #>> '{registration,supplier_id}' IS NOT NULL
      AND r.document #>> '{registration,contract_id}' IS NOT NULL
      AND r.document #>> '{registration,supplier_unp}' IS NOT NULL
      AND (
        (m.rule_version='late-cost-pool-v3' AND r.document->>'expense_scope'='itemized_inventory'
          AND pool.calculation->'document'=r.document::jsonb
          AND pool.calculation->>'expense_id'=d.id::text
          AND pool.calculation->>'source_version'=r.version::text)
        OR (m.entry_id<>original AND receipt.calculation::jsonb #> '{history,document}'=r.document::jsonb
          AND r.document->>'expense_scope'='period')
      )
      AND NOT EXISTS (
        SELECT 1 FROM accounting.entry correction
        WHERE correction.organization_id=org AND correction.correction_of=m.entry_id
          AND (cutoff IS NULL OR correction.id<cutoff)
      )
  )
  SELECT EXISTS (
    SELECT 1 FROM proved root WHERE root.entry_id=original AND root.line_id=payable
      AND (SELECT count(*) FROM movements)>1
      AND NOT EXISTS (
        SELECT 1 FROM movements m LEFT JOIN proved peer ON peer.line_id=m.line_id
        WHERE m.line_id<>payable AND (
          peer.expense_id IS NULL OR peer.expense_id=root.expense_id OR peer.document_date=root.document_date
          OR peer.document #> '{registration,supplier_id}' IS DISTINCT FROM root.document #> '{registration,supplier_id}'
          OR peer.document #> '{registration,contract_id}' IS DISTINCT FROM root.document #> '{registration,contract_id}'
          OR peer.document #> '{registration,supplier_unp}' IS DISTINCT FROM root.document #> '{registration,supplier_unp}'
        )
      )
      AND (SELECT count(DISTINCT document_date) FROM proved)=(SELECT count(*) FROM movements)
  )
$peers$;
"""


def _patch(before: str, after: str) -> None:
    op.execute(f"""
        DO $change$
        DECLARE definition text := pg_get_functiondef('{BASIS}'::regprocedure);
        BEGIN
            IF cardinality(string_to_array(definition,$before${before}$before$)) <> 2 THEN
                RAISE EXCEPTION 'Unexpected mixed expense payment basis definition';
            END IF;
            EXECUTE replace(definition,$before${before}$before$,$after${after}$after$);
        END $change$;
    """)


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(PROOF)
        _patch(OLD_GUARD, NEW_GUARD)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
        DO $$ BEGIN
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Supplier peer proof downgrade requires read committed isolation';
          END IF;
        END $$;
        LOCK TABLE accounting.pool_expense_reversal IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM accounting.pool_expense_reversal r
            WHERE r.basis->'supplier_payments'='{}'::jsonb
              AND accounting.period_expense_payments(
                r.organization_id,r.original_entry_id,(r.basis->>'supplier_line_id')::integer,r.entry_id
              ) ? 'error'
          ) THEN RAISE EXCEPTION 'Cannot downgrade with supplier peer reversal receipts'; END IF;
        END $$;
    """)
    _patch(NEW_GUARD, OLD_GUARD)
    op.execute("DROP FUNCTION accounting.pool_expense_has_only_unpaid_peers(integer,integer,integer,integer)")
