"""Seal shipment credits against their registered zero-cost return source."""

from pathlib import Path

from alembic import op

revision = "0353"
down_revision = "0352"
branch_labels = None
depends_on = None


ANCHOR = "    IF policy.inventory_method='fifo' THEN\n      IF cost->>'method' IS DISTINCT FROM 'fifo'"
RETURN_BUCKET = """    IF cost ? 'return_quantity_origin' THEN
      PERFORM accounting.validate_quantity_return_shipment_bucket(
        r.id, cost, bucket.quantity, bucket.mapped_cost, policy.inventory_method
      );
      CONTINUE;
    END IF;
"""


def _patch_guard(old, new):
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef('accounting.validate_shipment_costs(integer)'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$before${old}$before$))<>2 THEN
          RAISE EXCEPTION 'Unexpected return shipment cost validator';
        END IF;
        EXECUTE replace(body,$before${old}$before$,$after${new}$after$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _patch_guard(ANCHOR, RETURN_BUCKET + ANCHOR)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.shipment_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.shipment_accounting_receipt r,
            LATERAL jsonb_array_elements(r.snapshot::jsonb->'costs') c WHERE c ? 'return_quantity_origin'
        ) THEN RAISE EXCEPTION 'Cannot downgrade with posted return shipment credits'; END IF;
      END $$;
    """)
    _patch_guard(RETURN_BUCKET + ANCHOR, ANCHOR)
    op.execute("""
      DROP FUNCTION accounting.validate_quantity_return_shipment_bucket(integer,jsonb,numeric,numeric,text);
      DROP FUNCTION accounting.quantity_return_shipment_cost(integer,integer,integer,numeric,integer);
      DROP FUNCTION accounting.quantity_return_shipment_credit_history(integer,integer,integer);
      DROP FUNCTION accounting.quantity_return_act_slices(integer,integer,jsonb);
    """)
