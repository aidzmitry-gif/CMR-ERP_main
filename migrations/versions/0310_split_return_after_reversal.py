"""Return a split FIFO shipment on the original cost basis after a verified reversal."""

from pathlib import Path

from alembic import op

revision = "0310"
down_revision = "0309"
branch_labels = None
depends_on = None

GROUPS = "accounting.shipment_return_split_groups(integer,integer,text,text,jsonb,date,integer)"
AFTER_REVERSAL = "accounting.split_return_groups_after_reversal(integer,integer,text,text,jsonb,date,integer)"
VERIFIER = "accounting.verify_split_return_journal(integer)"
START = """  IF cost->>'method' IS DISTINCT FROM 'fifo' THEN RETURN NULL; END IF;"""
AFTER_START = START + """
  result := accounting.split_return_groups_after_reversal(
      org,shipment_id,line_source,inventory_code,inventory_dimensions,cutoff,before_entry);
  IF result='null'::jsonb THEN RETURN NULL; END IF;
  IF result IS NOT NULL THEN RETURN result; END IF;"""
HISTORY = """sum((g.value->>'adjusted_byn')::numeric*100) AS adjusted_cents"""
COMPENSATED_HISTORY = """sum((CASE WHEN package_groups ? 'reversal_entry_id'
                      THEN g.value->>'original_byn' ELSE g.value->>'adjusted_byn' END)::numeric*100) AS adjusted_cents"""


def _swap(function, before, after):
    op.execute(f"""
    DO $patch$
    DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
    BEGIN
      IF cardinality(string_to_array(body,$before${before}$before$))<>2 THEN
        RAISE EXCEPTION 'Unexpected split-return definition for {function}';
      END IF;
      EXECUTE replace(body,$before${before}$before$,$after${after}$after$);
    END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _swap(GROUPS, START, AFTER_START)
    _swap(VERIFIER, HISTORY, COMPENSATED_HISTORY)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $isolation$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Split return downgrade requires read committed isolation';
        END IF;
      END $isolation$;
      LOCK TABLE accounting.pool_expense_reversal,accounting.shipment_return_accounting_receipt
        IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.pool_expense_reversal rev
          JOIN accounting.entry e ON e.id=rev.entry_id AND e.organization_id=rev.organization_id
          JOIN accounting.late_pool_package p ON p.late_entry_id=rev.original_entry_id
            AND p.organization_id=rev.organization_id
          CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'pools') pool(item)
          CROSS JOIN LATERAL jsonb_array_elements(pool.item->'movements') movement(item)
          JOIN accounting.shipment_return_accounting_receipt h
            ON h.organization_id=rev.organization_id AND h.shipment_receipt_id=(movement.item->>'receipt_id')::integer
            AND h.anchor_entry_id>rev.entry_id AND h.posting_date>=e.posting_date
          JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
          JOIN accounting.line stock ON stock.id=l.accounting_line_id AND stock.entry_id=l.accounting_entry_id
          CROSS JOIN LATERAL jsonb_array_elements(h.snapshot::jsonb->'split_cogs') split(item)
          WHERE rev.basis->>'method'='signed_fifo' AND movement.item->>'kind'='shipment_split'
            AND jsonb_array_length(coalesce(movement.item->'destinations','[]'::jsonb))>0
            AND (split.item->>'quality_line_id')::integer=l.quality_line_id
            AND stock.account_code=movement.item#>>'{baseline,layers,0,inventory_account}'
            AND (l.warehouse,l.sku_code,l.original_lot)=(
                movement.item#>>'{baseline,layers,0,inventory_dimensions,warehouse}',
                movement.item#>>'{baseline,layers,0,inventory_dimensions,sku}',
                movement.item#>>'{baseline,layers,0,inventory_dimensions,lot}')
        ) THEN
          RAISE EXCEPTION 'Cannot downgrade with analytical returns after a signed expense reversal';
        END IF;
      END $guard$;
    """)
    _swap(VERIFIER, COMPENSATED_HISTORY, HISTORY)
    _swap(GROUPS, AFTER_START, START)
    op.execute(f"DROP FUNCTION {AFTER_REVERSAL}")
