"""Verify a zero-cost return for each physical supplier receipt within a lot."""

from alembic import op

revision = "0368"
down_revision = "0367"
branch_labels = None
depends_on = None

PURCHASE_ORIGIN = "accounting.quantity_customer_return_purchase_origin(integer,integer,text,integer,integer)"
SLICE = ")=(slice->>'qty')::numeric"
LOT_LINE = """)=CASE WHEN c->>'method'='fifo'
        THEN accounting.quantity_shipment_lot_line_quantity(physical,received.batch_ref)
        ELSE (slice->>'qty')::numeric END"""


def _revise_purchase_proof(old, new):
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef('{PURCHASE_ORIGIN}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected purchase return proof definition';
        END IF;
        EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    # The existing purchase-origin proof revalidates every slice of the entire
    # lot. This quantity reconciles its physical line to the frozen cost mapping.
    op.execute("""
      CREATE FUNCTION accounting.quantity_shipment_lot_line_quantity(physical jsonb, lot text)
      RETURNS numeric LANGUAGE sql STABLE AS $quantity$
        SELECT sum((slice->>'qty')::numeric)
        FROM jsonb_array_elements(coalesce(physical->'origin_slices','[]')) slice
        JOIN wms.receipt_line received ON received.id=(slice->>'receipt_line_id')::integer
        WHERE received.batch_ref=lot
        HAVING count(*)=count(DISTINCT received.id)
          AND count(*)=count(DISTINCT (slice->>'source_movement_id'))
          AND bool_and((slice->>'qty')::numeric>0)
      $quantity$;
    """)
    _revise_purchase_proof(SLICE, LOT_LINE)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Split purchase return downgrade requires read committed isolation';
        END IF;
      END $$;
      LOCK TABLE accounting.shipment_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $$ BEGIN
        IF EXISTS (
          SELECT 1
          FROM accounting.shipment_accounting_receipt s
          CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') cost
          CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb#>'{act,snapshot,lines}') physical
          CROSS JOIN LATERAL jsonb_array_elements(coalesce(physical->'origin_slices','[]')) slice
          JOIN wms.receipt_line received ON received.id=(slice->>'receipt_line_id')::integer
          WHERE cost ? 'quantity_origin' AND cost->>'method'='fifo'
            AND received.batch_ref=cost#>>'{inventory_dimensions,lot}'
            AND physical->>'warehouse'=cost#>>'{inventory_dimensions,warehouse}'
            AND physical->>'sku_code'=cost#>>'{inventory_dimensions,sku}'
            AND accounting.quantity_shipment_lot_line_quantity(physical,received.batch_ref)>(slice->>'qty')::numeric
        ) THEN
          RAISE EXCEPTION 'Cannot downgrade with posted split purchase lot quantities';
        END IF;
      END $$;
    """)
    _revise_purchase_proof(LOT_LINE, SLICE)
    op.execute("DROP FUNCTION accounting.quantity_shipment_lot_line_quantity(jsonb,text)")
