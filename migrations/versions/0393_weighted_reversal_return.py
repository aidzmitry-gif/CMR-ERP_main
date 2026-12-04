"""Verify exact weighted customer return shares after freight reversal."""

from pathlib import Path

from alembic import op

revision = "0393"
down_revision = "0392"
branch_labels = None
depends_on = None

BASIS = "accounting.weighted_freight_reversal_basis(integer,integer,date,integer)"
ARGS = "integer,integer,text,text,jsonb,date,integer,integer,integer"
SOURCES = f"accounting.weighted_freight_return_sources({ARGS})"
LOT_SOURCES = "accounting.weighted_freight_return_lot_sources(integer,integer,text,text,jsonb,date,integer)"
GROUPS = f"accounting.weighted_freight_return_groups({ARGS})"
SPLIT_RETURN = "accounting.verify_split_return_journal(integer)"
SOURCE_RETURN = "  RETURN result;\nEND"
WITH_REVERSALS = """  RETURN result||accounting.weighted_reversal_return_sources(org,shipment_id,line_source,
      inventory_code,inventory_dimensions,cutoff,before_entry,wms_line,incoming_movement);
END"""
EMPTY_RETURN = "  IF sources='[]'::jsonb THEN RETURN sources; END IF;"
WITH_EMPTY_REVERSALS = """  IF sources='[]'::jsonb THEN
    RETURN accounting.weighted_reversal_return_sources(org,shipment_id,line_source,
      inventory_code,inventory_dimensions,cutoff,before_entry,wms_line,incoming_movement);
  END IF;"""
GROUP_RESULT = "        RETURN output;"
LOT_REVERSAL_HOLD = """    IF EXISTS (
      SELECT 1 FROM accounting.pool_expense_reversal rev
      JOIN accounting.entry e ON e.id=rev.entry_id AND e.organization_id=org
      WHERE rev.organization_id=org AND rev.original_entry_id=expense.late_entry_id
        AND e.posting_date<=cutoff AND (before_entry IS NULL OR e.id<before_entry)
    ) THEN RAISE EXCEPTION 'Weighted freight return after reversal requires a separate valuation'; END IF;
"""
LOT_GROUP_ANCHOR = "    SELECT groups.evidence INTO STRICT evidence"
GROUP_DECL = "source_count integer; output jsonb; valid boolean;"
GROUP_AFTER_REVERSAL = """        SELECT count(*),max(rev.entry_id) INTO cancelled_count,cancelled_entry
        FROM jsonb_array_elements(sources) s
        JOIN accounting.pool_expense_reversal rev ON rev.organization_id=org
          AND rev.original_entry_id=(s->>'expense_entry_id')::integer
          AND rev.basis->>'method'='weighted_average'
        JOIN accounting.entry e ON e.id=rev.entry_id AND e.organization_id=org
          AND e.posting_date<=cutoff AND (before_entry IS NULL OR e.id<before_entry)
        WHERE NOT (s ? 'weighted_reversal_of');
        IF cancelled_count>0 THEN
          IF cancelled_count<>1 OR source_count<>1 THEN
            RAISE EXCEPTION 'Overlapping weighted freight corrections require a verified return history';
          END IF;
          PERFORM accounting.verify_pool_expense_reversal(cancelled_entry);
          RETURN output||jsonb_build_object('reversal_entry_id',cancelled_entry,'groups',(
            SELECT jsonb_agg(g.value||jsonb_build_object('adjusted_cents',g.value->'original_cents') ORDER BY g.position)
            FROM jsonb_array_elements(output->'groups') WITH ORDINALITY AS g(value,position)
          ));
        END IF;
"""
GROUP_PROOF = GROUP_AFTER_REVERSAL + """        RETURN output||jsonb_build_object('weighted_reversals',
          coalesce((SELECT jsonb_agg(s ORDER BY (s->>'expense_entry_id')::integer)
                   FROM jsonb_array_elements(sources) s WHERE s ? 'weighted_reversal_of'),'[]'::jsonb));"""
SPLIT_GROUP_CHECK = "    IF (package_groups IS NOT NULL) IS DISTINCT FROM (split_item IS NOT NULL) THEN"
SPLIT_GROUP_PROOF = """    IF coalesce(package_groups->'weighted_reversals','[]'::jsonb) IS DISTINCT FROM coalesce((
        SELECT jsonb_agg(jsonb_build_object('expense_entry_id',s->'expense_entry_id','expense_id',s->'expense_id',
            'weighted_reversal_of',s->'weighted_reversal_of','posting_date',s->'posting_date',
            'parts',s->'split_cost_allocations') ORDER BY (s->>'expense_entry_id')::integer)
        FROM jsonb_array_elements(r.snapshot::jsonb->'late_cost_attribution') trace
        CROSS JOIN LATERAL jsonb_array_elements(trace->'sources') s
        WHERE trace->'quality_line_id'=to_jsonb(returned.quality_line_id) AND s ? 'weighted_reversal_of'
    ),'[]'::jsonb) THEN
      RAISE EXCEPTION 'Weighted reversal provenance differs from the verified return allocation';
    END IF;
""" + SPLIT_GROUP_CHECK


def _edit(function, *pairs):
    changes = "\n".join(f"""
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
            RAISE EXCEPTION 'Unexpected weighted return definition: {function}';
        END IF;
        body := replace(body,$old${old}$old$,$new${new}$new$);
    """ for old, new in pairs)
    op.execute(f"""
        DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
        BEGIN
            {changes}
            EXECUTE body;
        END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    _edit(BASIS,
          ("accounting.weighted_freight_reversal_basis(", "accounting.weighted_freight_reversal_sale_history("),
          ("before_entry integer)", "before_entry integer, requested_shipment integer)"),
          ("    processed_sales integer[];", "    processed_sales integer[]; replayed_sales jsonb := '[]';"),
          ("                expense_cents := (sale->>'booked_cents')",
           """                IF shipment_key=requested_shipment THEN
                    replayed_sales := replayed_sales||jsonb_build_array(
                        sale||jsonb_build_object('inventory_account',scope.account));
                END IF;
                expense_cents := (sale->>'booked_cents')"""),
          ("""    RETURN jsonb_build_object('method','weighted_average','as_of',cutoff::text,'expense_entry_id',original.id,
        'original_supplier_byn',supplier.amount::numeric(20,2)::text,'supplier_line_id',supplier.id,
        'lines',stock_lines||sold_lines||excluded_lines);""", "    RETURN replayed_sales;"))
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _edit(LOT_SOURCES, (LOT_REVERSAL_HOLD + LOT_GROUP_ANCHOR, LOT_GROUP_ANCHOR))
    _edit(SOURCES, (EMPTY_RETURN, WITH_EMPTY_REVERSALS), (SOURCE_RETURN, WITH_REVERSALS))
    _edit(GROUPS, (GROUP_DECL, GROUP_DECL + " cancelled_count integer; cancelled_entry integer;"),
          (GROUP_RESULT, GROUP_PROOF))
    _edit(SPLIT_RETURN, (SPLIT_GROUP_CHECK, SPLIT_GROUP_PROOF))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        DO $$ BEGIN
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Weighted reversal return downgrade requires read committed isolation';
          END IF;
        END $$;
        LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM accounting.shipment_return_accounting_receipt r
            WHERE r.snapshot::jsonb @? '$.late_cost_attribution[*].sources[*].weighted_reversal_of'
            UNION ALL
            SELECT 1 FROM accounting.shipment_return_accounting_receipt r
            JOIN accounting.pool_expense_reversal rev ON rev.organization_id=r.organization_id
              AND rev.entry_id<r.anchor_entry_id AND rev.basis->>'method'='weighted_average'
            JOIN accounting.entry correction ON correction.id=rev.entry_id
              AND correction.organization_id=r.organization_id AND correction.posting_date<=r.posting_date
            JOIN accounting.late_pool_package p ON p.late_entry_id=rev.original_entry_id
              AND p.organization_id=rev.organization_id
            CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'destinations') d
            WHERE r.snapshot::jsonb ? 'split_cogs'
              AND d->>'kind'='weighted_shipment' AND d->'identity'=to_jsonb(r.shipment_receipt_id)
              AND (d->>'delta_byn')::numeric<>0
          ) THEN RAISE EXCEPTION 'Cannot downgrade posted returns after a weighted freight reversal'; END IF;
        END $$;
    """)
    _edit(SPLIT_RETURN, (SPLIT_GROUP_PROOF, SPLIT_GROUP_CHECK))
    _edit(GROUPS, (GROUP_PROOF, GROUP_RESULT),
          (GROUP_DECL + " cancelled_count integer; cancelled_entry integer;", GROUP_DECL))
    _edit(SOURCES, (WITH_REVERSALS, SOURCE_RETURN), (WITH_EMPTY_REVERSALS, EMPTY_RETURN))
    _edit(LOT_SOURCES, (LOT_GROUP_ANCHOR, LOT_REVERSAL_HOLD + LOT_GROUP_ANCHOR))
    op.execute(f"""
        DROP FUNCTION accounting.weighted_reversal_return_sources({ARGS});
        DROP FUNCTION accounting.weighted_freight_reversal_sale_history(integer,integer,date,integer,integer);
    """)
