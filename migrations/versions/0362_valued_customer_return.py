"""Restore the booked FIFO cost when a valued return shipment comes back."""

from pathlib import Path

from alembic import op

revision = "0362"
down_revision = "0361"
branch_labels = None
depends_on = None

GROUPS = "accounting.shipment_return_split_groups(integer,integer,text,text,jsonb,date,integer)"
MARKER = "  IF cost->>'method' IS DISTINCT FROM 'fifo' THEN RETURN NULL; END IF;"
VALUED_RETURN = """
  IF (cost->'return_quantity_origin') ? 'freight_value_line_id'
     AND (cost->>'issue_cost_byn')::numeric>0 THEN
    RETURN accounting.valued_customer_return_groups(
      org,shipment_id,line_source,inventory_code,inventory_dimensions,cutoff,before_entry);
  END IF;"""


def _patch(before, after):
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef('{GROUPS}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$before${before}$before$))<>2 THEN
          RAISE EXCEPTION 'Unexpected split return definition for valued customer return';
        END IF;
        EXECUTE replace(body,$before${before}$before$,$after${after}$after$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        _patch(MARKER, MARKER + VALUED_RETURN)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $isolation$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Valued return downgrade requires read committed isolation';
        END IF;
      END $isolation$;
      LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.shipment_return_accounting_receipt h
          JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
          JOIN accounting.shipment_accounting_receipt s ON s.id=h.shipment_receipt_id
          CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c
          WHERE l.accounting_line_id IS NOT NULL AND h.snapshot::jsonb ? 'split_cogs'
            AND (c->'return_quantity_origin') ? 'freight_value_line_id'
            AND (c#>>'{inventory_dimensions,warehouse}',c#>>'{inventory_dimensions,sku}',
                 c#>>'{inventory_dimensions,lot}')=(l.warehouse,l.sku_code,l.original_lot)
        ) THEN RAISE EXCEPTION 'Cannot downgrade with returns of valued shipments'; END IF;
      END $guard$;
    """)
    _patch(MARKER + VALUED_RETURN, MARKER)
    op.execute("DROP FUNCTION accounting.valued_customer_return_groups(integer,integer,text,text,jsonb,date,integer)")
    op.execute("DROP FUNCTION accounting.valued_customer_return_basis(integer,integer,text,integer,integer)")
