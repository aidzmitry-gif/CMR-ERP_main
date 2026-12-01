"""Keep the remaining FIFO expense on returns after one verified signed reversal."""

from pathlib import Path

from alembic import op

revision = "0343"
down_revision = "0342"
branch_labels = None
depends_on = None

VERIFIER = "accounting.verify_split_return_journal(integer)"
HISTORY_FN = "accounting.compensated_split_return_history(integer,integer,integer,integer)"
STORED_CENTS = "CASE WHEN package_groups ? 'reversal_entry_id'"
COMPENSATED_CENTS = "CASE WHEN package_groups ? 'reversal_entry_id' AND NOT (package_groups ? 'overlapping_reversal')"
STORED_GROUPS = """CROSS JOIN LATERAL jsonb_array_elements(h.snapshot::jsonb->'split_cogs') s(value)
          CROSS JOIN LATERAL jsonb_array_elements(s.value->'groups') g(value)"""
COMPENSATED_GROUPS = """JOIN LATERAL jsonb_array_elements(h.snapshot::jsonb->'split_cogs') s(value)
            ON l.quality_line_id=(s.value->>'quality_line_id')::integer
          CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN package_groups ? 'overlapping_reversal'
            THEN accounting.compensated_split_return_history(r.organization_id,h.id,l.quality_line_id,
              (package_groups->>'reversal_entry_id')::integer)
            ELSE s.value->'groups' END) g(value)"""


def _verifier(before_cents, after_cents, before_groups, after_groups):
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef('{VERIFIER}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${before_cents}$old$))<>2
          OR cardinality(string_to_array(body,$old${before_groups}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected FIFO split return verifier';
        END IF;
        EXECUTE replace(replace(body,$old${before_cents}$old$,$new${after_cents}$new$),
                        $old${before_groups}$old$,$new${after_groups}$new$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _verifier(STORED_CENTS, COMPENSATED_CENTS, STORED_GROUPS, COMPENSATED_GROUPS)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $isolation$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Overlapping FIFO return downgrade requires read committed isolation';
        END IF;
      END $isolation$;
      LOCK TABLE accounting.pool_expense_reversal,accounting.shipment_return_accounting_receipt
        IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.shipment_return_accounting_receipt h
          JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
          JOIN accounting.shipment_accounting_receipt s ON s.id=h.shipment_receipt_id
          JOIN accounting.line stock ON stock.id=l.accounting_line_id AND stock.entry_id=l.accounting_entry_id
          CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c(value)
          WHERE h.snapshot::jsonb ? 'split_cogs'
            AND c.value->>'method'='fifo' AND c.value->>'account'=stock.account_code
            AND (c.value#>>'{inventory_dimensions,warehouse}',c.value#>>'{inventory_dimensions,sku}',
                 c.value#>>'{inventory_dimensions,lot}')=(l.warehouse,l.sku_code,l.original_lot)
            AND accounting.split_return_groups_after_reversal(h.organization_id,h.shipment_receipt_id,
              l.line_source,stock.account_code,c.value->'inventory_dimensions',h.posting_date,h.anchor_entry_id)
                ? 'overlapping_reversal'
        ) THEN
          RAISE EXCEPTION 'Cannot downgrade with FIFO returns after an overlapping expense reversal';
        END IF;
      END $guard$;
    """)
    _verifier(COMPENSATED_CENTS, STORED_CENTS, COMPENSATED_GROUPS, STORED_GROUPS)
    previous = Path(__file__).with_name("0310_split_return_after_reversal.sql").read_text(encoding="utf-8")
    op.execute(previous.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
    op.execute(f"DROP FUNCTION {HISTORY_FN}")
