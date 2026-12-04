"""Verify zero-cost returns of exact weighted-average purchase slices."""

from pathlib import Path

from alembic import op

revision = "0395"
down_revision = "0394"
branch_labels = None
depends_on = None

ARGS = "integer,integer,text,integer,integer,numeric,date,integer"
ORIGIN = f"accounting.rounded_purchase_return_origin({ARGS})"
EXPENSE_CONFLICT = "accounting.rounded_purchase_return_expense_conflict(integer,integer,jsonb)"
PREVIOUS = "    IF NOT FOUND OR returned_qty IS NULL OR returned_qty<=0 THEN RETURN NULL; END IF;"
WITH_WEIGHTED = """    IF NOT FOUND THEN
        RETURN accounting.weighted_zero_slice_return_origin(org,shipment_id,physical_source,wms_line,
            incoming_movement,returned_qty,cutoff,before_entry);
    END IF;
    IF returned_qty IS NULL OR returned_qty<=0 THEN RETURN NULL; END IF;"""
EXACT_LINE_CONFLICT = """          AND claim#>>'{origin,kind}'='rounded_purchase_return' AND (s->>'amount_byn')::numeric>0
    )"""
WITH_WEIGHTED_POOL_CONFLICT = EXACT_LINE_CONFLICT + """ OR EXISTS (
        SELECT 1 FROM accounting.shipment_return_accounting_receipt r
        JOIN accounting.shipment_accounting_receipt shipment
          ON shipment.id=r.shipment_receipt_id AND shipment.organization_id=org
        JOIN accounting.entry sale ON sale.id=shipment.anchor_entry_id AND sale.organization_id=org
        CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'quantity_origins') claim
        CROSS JOIN jsonb_array_elements(shares) s
        JOIN accounting.line l
          ON (l.entry_id,l.id)=((s->>'source_entry_id')::integer,(s->>'source_line_id')::integer)
        JOIN accounting.entry acquisition ON acquisition.id=l.entry_id AND acquisition.organization_id=org
        WHERE r.organization_id=org AND (before_entry IS NULL OR r.anchor_entry_id<before_entry)
          AND claim#>'{origin,weighted_receipt_slice}'='true'::jsonb AND (s->>'amount_byn')::numeric>0
          AND l.account_code=claim#>>'{origin,account}'
          AND l.dimensions->>'warehouse'=claim#>>'{origin,inventory_dimensions,warehouse}'
          AND l.dimensions->>'sku'=claim#>>'{origin,inventory_dimensions,sku}'
          AND (acquisition.posting_date,acquisition.id)<(sale.posting_date,sale.id)
    )"""


def _edit(function, before, after):
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${before}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected rounded return proof definition';
        END IF;
        EXECUTE replace(body,$old${before}$old$,$new${after}$new$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        _edit(ORIGIN, PREVIOUS, WITH_WEIGHTED)
        _edit(EXPENSE_CONFLICT, EXACT_LINE_CONFLICT, WITH_WEIGHTED_POOL_CONFLICT)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Weighted zero slice downgrade requires read committed isolation';
        END IF;
      END $$;
      LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.shipment_return_accounting_receipt r
          WHERE r.snapshot::jsonb @? '$.quantity_origins[*].origin ? (@.weighted_receipt_slice == true)'
        ) THEN RAISE EXCEPTION 'Cannot downgrade with posted weighted zero slice returns'; END IF;
      END $$;
    """)
    _edit(EXPENSE_CONFLICT, WITH_WEIGHTED_POOL_CONFLICT, EXACT_LINE_CONFLICT)
    _edit(ORIGIN, WITH_WEIGHTED, PREVIOUS)
    op.execute(f"DROP FUNCTION accounting.weighted_zero_slice_return_origin({ARGS})")
