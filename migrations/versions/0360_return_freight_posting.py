"""Post the first verified freight expense on an admitted zero-cost return lot."""

from pathlib import Path

from alembic import op

revision = "0360"
down_revision = "0359"
branch_labels = None
depends_on = None

REPLAY = "accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb)"
VERIFY = "accounting.verify_late_pool_package(integer)"
REPORT = "accounting.quantity_inventory_report_events(integer,date,text,text,text)"
STRICT_SOURCE = "accounting.read_quantity_return_fifo_source(integer,integer,date,integer)"
RETURN = "accounting.verify_quantity_return_package(integer)"
REVERSAL = "accounting.verify_pool_expense_reversal(integer)"
GUARD = """    IF accounting.quantity_return_expense_conflict(org,before_entry,origin_shares) THEN
        RAISE EXCEPTION 'Itemized expense overlaps a registered zero-cost customer return';
    END IF;
"""
START = "    IF EXISTS (\n        SELECT 1 FROM accounting.inventory_zero_value_disposal_receipt z"
DATE_GUARD = """    IF accounting.return_freight_after_cutoff(org,before_entry,cutoff,origin_shares) THEN
        RAISE EXCEPTION 'Itemized expense conflicts with a registered zero-cost customer return';
    END IF;
"""
LEDGER = "              AND l.dimensions->>'warehouse'=site AND l.dimensions->>'sku'=product"
IGNORE_TYPED = """
              AND NOT EXISTS (SELECT 1 FROM accounting.return_freight_value_link t WHERE t.value_line_id=l.id)"""
APPEND = """                    SELECT destinations||coalesce(jsonb_agg(value||jsonb_build_object(
                        'kind','shipment_split','identity',ev.portions#>'{0,split_receipt}')),'[]'::jsonb)
                    INTO destinations FROM jsonb_array_elements(split_destinations);"""
ROUTE = """                    routed := NULL;
                    IF ev.portions#>>'{0,quantity_only}'='true' AND split_cents<>stable_take THEN
                        routed := accounting.return_freight_destinations(org,(ev.portions#>>'{0,split_receipt}')::integer,
                            (layer->>'entry')::integer,(layer->>'line')::integer,cutoff,before_entry,stable_take,split_cents);
                    END IF;
                    IF routed IS NOT NULL THEN
                        destinations := destinations||routed;
                    ELSE
""" + APPEND + """
                    END IF;"""
DECLARE = "    split_quantity numeric; split_destinations jsonb;"
VERIFIER = "      PERFORM accounting.verify_itemized_inventory_package(target,false,false);"
REPORT_READ = "accounting.read_quantity_return_fifo_source(org,al.id,through_date,NULL)"
REPORT_ONLY_READ = "accounting.read_quantity_return_reporting_source(org,al.id,through_date,NULL)"
STRICT_LOT = "          AND l.dimensions->>'lot'=basis.lot"
ALLOW_TYPED_VALUE = """
          AND NOT EXISTS (
            SELECT 1 FROM accounting.return_freight_value_link v
            JOIN accounting.late_pool_package p ON p.id=v.package_id
            WHERE v.value_line_id=l.id AND v.admission_line_id=basis.admission_line_id
              AND p.late_entry_id=e.id AND p.organization_id=target_org
              AND l.quantity IS NULL AND l.account_code=basis.account
          )"""
RETURN_GUARD = "    -- No omitted active adjustment may be turned into a zero-valued return."
ROUTED_SALE_GUARD = """    IF EXISTS (
      SELECT 1 FROM accounting.late_pool_package p
      JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=header.organization_id
      CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'destinations') d
      WHERE p.organization_id=header.organization_id AND e.id<header.anchor_entry_id
        AND d->>'kind'='shipment_split' AND d ? 'return_origin_shipment_id'
        AND (d->>'identity')::integer=header.shipment_receipt_id
        AND d->'inventory_dimensions'=proof->'inventory_dimensions'
    ) THEN RAISE EXCEPTION 'Quantity return still carries an active routed freight expense'; END IF;
"""
REVERSAL_ANCHOR = "  SELECT posting_date INTO STRICT booked FROM accounting.entry WHERE id=target;"
ROUTED_REVERSAL_GUARD = """  IF EXISTS (SELECT 1 FROM jsonb_array_elements(p.calculation->'destinations') d
       WHERE d ? 'return_origin_shipment_id')
    THEN RAISE EXCEPTION 'Return freight requires verified value-only reversal'; END IF;
"""


def _edit(function, changes, *, reverse=False):
    if reverse:
        changes = [(new, old) for old, new in reversed(changes)]
    patches = "\n".join(f"""
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected return freight anchor in {function}';
        END IF;
        body := replace(body,$old${old}$old$,$new${new}$new$);
    """ for old, new in changes)
    op.execute(f"""
      DO $edit$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        {patches}
        EXECUTE body;
      END $edit$;
    """)


def _patch(*, reverse=False):
    _edit(REPLAY, [(GUARD + START, DATE_GUARD + START), (DECLARE, DECLARE + " routed jsonb;"),
                   (LEDGER, LEDGER + IGNORE_TYPED), (APPEND, ROUTE)], reverse=reverse)
    _edit(VERIFY, [(VERIFIER, VERIFIER + "\n      PERFORM accounting.verify_return_freight_links(target);")],
          reverse=reverse)
    _edit(REPORT, [(REPORT_READ, REPORT_ONLY_READ)], reverse=reverse)
    _edit(RETURN, [(RETURN_GUARD, ROUTED_SALE_GUARD + RETURN_GUARD)], reverse=reverse)
    _edit(REVERSAL, [(REVERSAL_ANCHOR, ROUTED_REVERSAL_GUARD + REVERSAL_ANCHOR)], reverse=reverse)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _edit(STRICT_SOURCE, [
        ("FUNCTION accounting.read_quantity_return_fifo_source(", "FUNCTION accounting.read_quantity_return_reporting_source("),
        (STRICT_LOT, STRICT_LOT + ALLOW_TYPED_VALUE),
    ])
    _patch()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.return_freight_value_link,accounting.late_pool_package IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM accounting.late_pool_package p
                     CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'destinations') d
                     WHERE d ? 'return_origin_shipment_id')
          THEN RAISE EXCEPTION 'Cannot downgrade with posted return freight'; END IF;
        END $$;
    """)
    _patch(reverse=True)
    op.execute("""
        DROP FUNCTION accounting.read_quantity_return_reporting_source(integer,integer,date,integer);
        DROP TRIGGER complete_return_freight_value_link ON accounting.return_freight_value_link;
        DROP FUNCTION accounting.verify_return_freight_links(integer);
        DROP TABLE accounting.return_freight_value_link;
        DROP FUNCTION accounting.return_freight_destinations(integer,integer,integer,integer,date,integer,numeric,numeric);
        DROP FUNCTION accounting.return_freight_after_cutoff(integer,integer,date,jsonb);
    """)
