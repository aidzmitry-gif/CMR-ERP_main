"""Keep exact receipt costs for weighted returns of a shared accounting lot."""

from pathlib import Path

from alembic import op

revision = "0391"
down_revision = "0390"
branch_labels = None
depends_on = None

SOURCE_ARGS = "integer,integer,text,text,jsonb,date,integer"
LOCATOR_ARGS = SOURCE_ARGS + ",integer,integer"
JOURNAL = "accounting.verify_split_return_journal(integer)"
FIFO_SLICES = "accounting.monetary_purchase_return_slices(integer,integer,text,text)"
GROUPS = f"accounting.weighted_freight_return_groups({SOURCE_ARGS})"
SOURCES = f"accounting.weighted_freight_return_sources({SOURCE_ARGS})"
LOT_GUARD = """      SELECT count(*),sum((slice.value->>'qty')::numeric) INTO slice_count,slice_qty
      FROM jsonb_array_elements(saved#>'{act,snapshot,lines}') physical(value)
      CROSS JOIN LATERAL jsonb_array_elements(physical.value->'origin_slices') slice(value)
      JOIN wms.receipt_line incoming ON incoming.id=(slice.value->>'receipt_line_id')::integer
        AND incoming.batch_ref=inventory_dimensions->>'lot'
      WHERE physical.value->>'source'=line_source AND physical.value->>'warehouse'=site
        AND physical.value->>'sku_code'=product;
      IF slice_count<>1 OR slice_qty IS DISTINCT FROM (
        SELECT sum((part.value->>'quantity')::numeric) FROM jsonb_array_elements(parts) part(value)
      ) THEN RAISE EXCEPTION 'Weighted freight return requires an exact physical acquisition slice'; END IF;
"""
ORIGINAL_ARGS = "inventory_code,inventory_dims,r.posting_date,r.anchor_entry_id"
JOURNAL_LOCATOR = ORIGINAL_ARGS + ",returned.receipt_line_id,returned.source_movement_id"
INITIAL_CHECK = "  PERFORM accounting.verify_monetary_purchase_return_slices(r.id);"
WEIGHTED_CHECK = INITIAL_CHECK + "\n  PERFORM accounting.verify_weighted_purchase_return_slices(r.id);"


def _edit(function, *replacements):
    checks = "\n".join(f"""
      IF cardinality(string_to_array(body,$old${old}$old$))<>{matches + 1} THEN
        RAISE EXCEPTION 'Unexpected multi-receipt return definition: {function}';
      END IF;
      body := replace(body,$old${old}$old$,$new${new}$new$);
    """ for old, new, matches in replacements)
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        {checks}
        EXECUTE body;
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    _edit(FIFO_SLICES,
          ("accounting.monetary_purchase_return_slices(", "accounting.weighted_purchase_return_slices(", 1),
          ("c->>'method'='fifo'", "c->>'method'='weighted_average'", 1),
          ("m.cents>0", "m.cents>=0", 1))
    _edit(SOURCES,
          ("accounting.weighted_freight_return_sources(", "accounting.weighted_freight_return_lot_sources(", 1),
          (LOT_GUARD, "", 1),
          ("; slice_count integer; slice_qty numeric", "", 1))
    _edit(GROUPS,
          ("cutoff date, before_entry integer)",
           "cutoff date, before_entry integer, wms_line integer, incoming_movement integer)", 1),
          ("inventory_dimensions,cutoff,before_entry);",
           "inventory_dimensions,cutoff,before_entry,wms_line,incoming_movement);", 1))
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _edit(JOURNAL, (ORIGINAL_ARGS, JOURNAL_LOCATOR, 2), (INITIAL_CHECK, WEIGHTED_CHECK, 1))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $isolation$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Multi-receipt return downgrade requires read committed isolation';
        END IF;
      END $isolation$;
      LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.shipment_return_accounting_receipt r
          JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=r.id AND l.accounting_line_id IS NOT NULL
          CROSS JOIN LATERAL accounting.weighted_purchase_return_slices(r.organization_id,r.shipment_receipt_id,
                            l.line_source,l.original_lot) p
          GROUP BY l.id HAVING count(*)>1
        ) THEN RAISE EXCEPTION 'Cannot downgrade posted weighted returns from several receipt slices'; END IF;
      END $guard$;
    """)
    _edit(JOURNAL, (JOURNAL_LOCATOR, ORIGINAL_ARGS, 2), (WEIGHTED_CHECK, INITIAL_CHECK, 1))
    op.execute(f"""
      DROP FUNCTION accounting.shipment_return_split_groups({LOCATOR_ARGS});
      DROP FUNCTION accounting.weighted_freight_return_groups({LOCATOR_ARGS});
      DROP FUNCTION accounting.verify_weighted_purchase_return_slices(integer);
      DROP FUNCTION accounting.weighted_freight_return_sources({LOCATOR_ARGS});
      DROP FUNCTION accounting.weighted_freight_return_lot_sources({SOURCE_ARGS});
      DROP FUNCTION accounting.weighted_purchase_return_slices(integer,integer,text,text);
    """)
