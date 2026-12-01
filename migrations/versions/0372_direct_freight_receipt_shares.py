"""Verify late freight portions for separate physical receipts of one FIFO lot."""

from pathlib import Path

from alembic import op

revision = "0372"
down_revision = "0371"
branch_labels = None
depends_on = None

JOURNAL = "accounting.verify_split_return_journal(integer)"
ORIGINAL = "accounting.verify_monetary_purchase_return_slices(integer)"
CHECK_HEADER = "  PERFORM accounting.verify_monetary_purchase_return_slices(r.id);"
CHECK_TRACE_LOCATORS = CHECK_HEADER + """
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(r.snapshot::jsonb->'late_cost_attribution') item
    WHERE item ? 'physical_freight_basis' AND NOT EXISTS (
      SELECT 1 FROM accounting.shipment_return_accounting_line l
      WHERE l.receipt_id=r.id AND l.accounting_line_id IS NOT NULL
        AND l.quality_line_id=(item->>'quality_line_id')::integer
    )
  ) THEN RAISE EXCEPTION 'Direct freight attribution must refer to a valued return line'; END IF;"""
CHECK_ORDINARY = "      IF inventory_dims IS NOT NULL AND accounting.shipment_return_split_groups("
CHECK_DIRECT = "      PERFORM accounting.verify_direct_freight_return(r.id,returned.quality_line_id);\n" + CHECK_ORDINARY
GROUPS = """    IF (package_groups IS NOT NULL) IS DISTINCT FROM (split_item IS NOT NULL) THEN"""
DIRECT_GROUPS = """    source_groups := accounting.verify_direct_freight_return(r.id,returned.quality_line_id);
    IF source_groups IS NOT NULL THEN
      IF package_groups IS NOT NULL THEN
        RAISE EXCEPTION 'Return has overlapping grouped and direct freight';
      END IF;
      package_groups := source_groups;
    END IF;
""" + GROUPS
ORIGINAL_CHECK = "    IF NOT FOUND OR source.original_byn<=0 OR returned.late_cogs_byn<>0 THEN"
DIRECT_CHECK = """    IF NOT FOUND OR ((source.original_byn<=0 OR returned.late_cogs_byn<>0) AND NOT EXISTS (
      SELECT 1 FROM jsonb_array_elements(r.snapshot::jsonb->'late_cost_attribution') trace
      WHERE (trace->>'quality_line_id')::integer=returned.quality_line_id
        AND trace->>'physical_freight_basis'='ordered_receipt_cost_v1'
    )) THEN"""


def _patch(function, before, after):
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${before}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected freight return verifier definition for {function}';
        END IF;
        EXECUTE replace(body,$old${before}$old$,$new${after}$new$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _patch(JOURNAL, CHECK_HEADER, CHECK_TRACE_LOCATORS)
    _patch(JOURNAL, CHECK_ORDINARY, CHECK_DIRECT)
    _patch(JOURNAL, GROUPS, DIRECT_GROUPS)
    _patch(ORIGINAL, ORIGINAL_CHECK, DIRECT_CHECK)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Direct freight return downgrade requires read committed isolation';
        END IF;
      END $$;
      LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_receipt r
          WHERE r.snapshot::jsonb @? '$.late_cost_attribution[*] ? (@.physical_freight_basis == "ordered_receipt_cost_v1")')
        THEN RAISE EXCEPTION 'Cannot downgrade with posted direct freight receipt shares'; END IF;
      END $$;
    """)
    _patch(ORIGINAL, DIRECT_CHECK, ORIGINAL_CHECK)
    _patch(JOURNAL, DIRECT_GROUPS, GROUPS)
    _patch(JOURNAL, CHECK_DIRECT, CHECK_ORDINARY)
    _patch(JOURNAL, CHECK_TRACE_LOCATORS, CHECK_HEADER)
    op.execute("DROP FUNCTION accounting.verify_direct_freight_return(integer,integer)")
    op.execute("DROP FUNCTION accounting.direct_freight_return_basis(integer,integer,text,text,integer,integer,date,integer)")
