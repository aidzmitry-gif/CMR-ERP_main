"""Reprice sealed quantity-only FIFO shipments in the itemized expense check."""

from alembic import op

revision = "0349"
down_revision = "0348"
branch_labels = None
depends_on = None

REPLAY_ARGS = "(integer,date,integer,text,text,text,text,jsonb)"
SPLIT_ARGS = "integer,integer,text,jsonb,date,integer,numeric,numeric"
SAVED_COST = "saved_cents IS NULL OR saved_cents<=0"
VERIFIED_COST = """saved_cents IS NULL OR saved_cents<0
       OR (saved_cents=0 AND 1<>(
           SELECT count(*) FROM accounting.wms_shipment_quantity_history(org,inventory_code) q
           WHERE q.shipment_receipt_id=receipt.id AND q.entry_id=receipt.anchor_entry_id
             AND q.act_digest=receipt.act_digest AND q.dimensions=inventory_dimensions
             AND q.quantity=total_quantity
       ))"""
GROUPS = "AND (SELECT count(*) FROM groups)>1"
VERIFIED_GROUPS = "AND (SELECT count(*) FROM groups)>CASE WHEN saved_cents=0 THEN 0 ELSE 1 END"
BOOKED_QUANTITY = "AND (SELECT sum(quantity) FROM actual)=total_quantity"
VERIFIED_QUANTITY = """AND (SELECT coalesce(sum(quantity),0) FROM actual)=
            CASE WHEN saved_cents=0 THEN 0 ELSE total_quantity END"""

EVENT_ORDER = "        ORDER BY posting_date,token,line_id"
QUANTITY_ROWS = """        UNION ALL
        SELECT q.entry_id,q.posting_date,q.origin_line_id,'split',q.entry_id,'fifo',NULL,q.dimensions,
               q.dimensions->>'lot',jsonb_build_array(jsonb_build_object(
                   'line',q.origin_line_id,'entry',q.origin_entry_id,'qty',q.quantity,'book',0,
                   'split_receipt',q.shipment_receipt_id,'stock_dimensions',q.dimensions,'quantity_only',true)),
               NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL
        FROM accounting.wms_shipment_quantity_history(org,inventory_code) q
        WHERE q.entry_id<before_entry AND q.dimensions->>'warehouse'=site AND q.dimensions->>'sku'=product
"""
SPLIT_REPRICE = "                IF source_cents<>extra_cents THEN"
QUANTITY_REPRICE = "                IF source_cents<>extra_cents OR ev.portions#>>'{0,quantity_only}'='true' THEN"
REVERSE_ARGS = "(integer,date,integer,text,text,text,text,jsonb,integer)"
REVERSE_ACCUMULATION = "                    new_take := new_take+extra_cents;"
REVERSE_QUANTITY_GUARD = """                    IF ev.kind='quantity_shipment' AND extra_cents<>0 THEN
                        RAISE EXCEPTION 'A later quantity-only shipment requires a separate reversal attribution';
                    END IF;
"""


def _edit(function, pairs, *, reverse):
    if reverse:
        pairs = [(new, old) for old, new in reversed(pairs)]
    changes = "\n".join(f"""
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected quantity-only FIFO expense reader: {function}';
        END IF;
        body := replace(body,$old${old}$old$,$new${new}$new$);
    """ for old, new in pairs)
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        {changes}
        EXECUTE body;
      END $patch$;
    """)


def _apply(*, reverse=False):
    for args in (SPLIT_ARGS, SPLIT_ARGS + ",boolean"):
        _edit(f"accounting.fifo_shipment_split_delta({args})", [
            (SAVED_COST, VERIFIED_COST), (GROUPS, VERIFIED_GROUPS), (BOOKED_QUANTITY, VERIFIED_QUANTITY),
        ], reverse=reverse)
    for name in ("itemized_pool_destinations", "fifo_registration_layer_destinations"):
        _edit(f"accounting.{name}{REPLAY_ARGS}", [
            (EVENT_ORDER, QUANTITY_ROWS + EVENT_ORDER), (SPLIT_REPRICE, QUANTITY_REPRICE),
        ], reverse=reverse)
    _edit(f"accounting.fifo_reversal_destinations{REVERSE_ARGS}", [
        (EVENT_ORDER, QUANTITY_ROWS.replace("'split'", "'quantity_shipment'") + EVENT_ORDER),
        (REVERSE_ACCUMULATION, REVERSE_QUANTITY_GUARD + REVERSE_ACCUMULATION),
    ], reverse=reverse)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        _apply()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $guard$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Quantity-only expense downgrade requires read committed isolation';
        END IF;
      END $guard$;
      LOCK TABLE accounting.late_pool_package IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.late_pool_package p,
                        jsonb_array_elements(p.calculation::jsonb->'pools') pool,
                        jsonb_array_elements(pool->'movements') movement
          WHERE movement->>'quantity_only'='true'
        ) THEN RAISE EXCEPTION 'Cannot downgrade with a posted expense using quantity-only shipment history'; END IF;
      END $guard$;
    """)
    _apply(reverse=True)
