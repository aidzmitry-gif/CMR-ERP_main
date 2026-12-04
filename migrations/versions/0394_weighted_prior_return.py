"""Reprice stock returned before a weighted freight reversal."""

from pathlib import Path

from alembic import op

revision = "0394"
down_revision = "0393"
branch_labels = None
depends_on = None

REPLAY = "accounting.weighted_freight_reversal_basis(integer,integer,date,integer)"
HISTORY = "accounting.weighted_freight_reversal_sale_history(integer,integer,date,integer,integer)"
SOURCES = "accounting.weighted_reversal_return_sources(integer,integer,text,text,jsonb,date,integer,integer,integer)"
RETURN_JOURNAL = "accounting.verify_split_return_journal(integer)"
DECLARATION = "    processed_sales integer[];"
SCOPE_LOOP = "        processed_sales := ARRAY[]::integer[];"
SALE_PROOF = "                expense_cents := (sale->>'booked_cents')"
OLD_HOLD = """                IF source.anchor_entry_id>=original.id THEN
                    RAISE EXCEPTION 'Weighted reversal must reprice the exact later shipment return';
                END IF;"""
EARLIER_RETURN = """                IF source.anchor_entry_id>=original.id THEN
                    contribution := accounting.weighted_freight_reprice_return(org,
                        replayed_scope->source.shipment_receipt_id::text,scope.account,scope.warehouse,scope.sku,
                        movement.line_id);
                    repriced_returns := repriced_returns||contribution;
                    scope_stock_cents := scope_stock_cents+(contribution->>'expense_cents')::numeric;
                    SELECT scope_sold_parts||coalesce(jsonb_agg(jsonb_build_object('shipment_id',source.shipment_receipt_id,
                        'account',part->'account','dimensions',part->'dimensions',
                        'cents',-(part->>'expense_cents')::numeric)),'[]'::jsonb)
                    INTO scope_sold_parts FROM jsonb_array_elements(contribution->'groups') part;
                    CONTINUE;
                END IF;"""
REPLAY_RESULT = "        'lines',stock_lines||sold_lines||excluded_lines);"
EVIDENCE_RESULT = """        'lines',stock_lines||sold_lines||excluded_lines)||CASE WHEN repriced_returns='[]'::jsonb
            THEN '{}'::jsonb ELSE jsonb_build_object('repriced_returns',repriced_returns) END;"""
SLICE_DECLARATION = "result jsonb := '[]'; first_unit numeric; last_unit numeric; shipped numeric; valid boolean;"
SLICE_CALL = """        SELECT jsonb_agg(jsonb_build_object('account',g.value->'account','dimensions',g.value->'dimensions',
            'quantity',g.value->'quantity',
            'original_byn',((g.value->>'original_cents')::numeric/100)::numeric(20,2)::text,
            'delta_byn',(((g.value->>'adjusted_cents')::numeric-(g.value->>'original_cents')::numeric)/100)
                ::numeric(20,2)::text) ORDER BY g.position)
        INTO parts FROM jsonb_array_elements(accounting.weighted_freight_reversal_sale_slice(
            r.snapshot::jsonb,origin,line_source,inventory_dimensions,wms_line,incoming_movement)->'groups')
            WITH ORDINALITY g(value,position)
        HAVING bool_or(g.value->'original_cents'<>g.value->'adjusted_cents');
"""
PRIOR_LOOP = "        IF NOT (prior.snapshot ? 'split_cogs') OR NOT EXISTS ("
PRIOR_HISTORY = """      weighted_history := NULL;
      IF previous_quantity>0 AND coalesce(jsonb_array_length(package_groups->'weighted_reversals'),0)>0 THEN
        weighted_history := accounting.weighted_reversal_prior_return_groups(r.organization_id,shipment.id,
          returned.line_source,returned.original_lot,returned.receipt_line_id,returned.source_movement_id,
          r.posting_date,r.anchor_entry_id);
      END IF;
"""
PRIOR_TOTALS = "      IF previous_quantity>0 AND EXISTS ("
WEIGHTED_TOTALS = """      IF weighted_history IS NOT NULL AND EXISTS (
        WITH expected AS (
          SELECT b.value->>'account' AS account,b.value->'dimensions' AS dimensions,
                 (b.value->>'amount_cents')::numeric AS original_cents,
                 (d.value->>'amount_cents')::numeric AS adjusted_cents
          FROM jsonb_array_elements(before_original) WITH ORDINALITY b(value,position)
          JOIN jsonb_array_elements(before_adjusted) WITH ORDINALITY d(value,position) USING(position)
          WHERE (b.value->>'amount_cents')::numeric<>0 OR (d.value->>'amount_cents')::numeric<>0
        ), actual AS (
          SELECT value->>'account' AS account,value->'dimensions' AS dimensions,
                 (value->>'original_byn')::numeric*100 AS original_cents,
                 (value->>'adjusted_byn')::numeric*100 AS adjusted_cents
          FROM jsonb_array_elements(weighted_history)
          WHERE (value->>'original_byn')::numeric<>0 OR (value->>'adjusted_byn')::numeric<>0
        )
        (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
        UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
      ) THEN RAISE EXCEPTION 'Repriced weighted return history differs from the current lot boundary'; END IF;
      IF weighted_history IS NULL AND previous_quantity>0 AND EXISTS ("""


def _edit(function, *pairs, reverse=False):
    if reverse:
        pairs = tuple((new, old) for old, new in reversed(pairs))
    changes = "\n".join(f"""
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
            RAISE EXCEPTION 'Unexpected weighted freight definition: {function}';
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


def _patch(*, reverse=False):
    previous = Path(__file__).with_name("0393_weighted_reversal_return.sql").read_text(encoding="utf-8")
    prior_slice = previous[previous.index("        WITH slices AS"):previous.index("        IF parts IS NOT NULL")]
    _edit(SOURCES, (SLICE_DECLARATION, "result jsonb := '[]';"), (prior_slice, SLICE_CALL), reverse=reverse)
    pairs = (
        (DECLARATION, DECLARATION + " replayed_scope jsonb; repriced_returns jsonb := '[]';"),
        (SCOPE_LOOP, SCOPE_LOOP + "\n        replayed_scope := '{}';"),
        (SALE_PROOF, "                replayed_scope := replayed_scope||jsonb_build_object(shipment_key::text,sale);"
         "\n" + SALE_PROOF),
        (OLD_HOLD, EARLIER_RETURN),
    )
    _edit(REPLAY, *pairs, (REPLAY_RESULT, EVIDENCE_RESULT), reverse=reverse)
    _edit(HISTORY, *pairs, reverse=reverse)
    _edit(RETURN_JOURNAL,
          ("before_original jsonb;", "before_original jsonb; weighted_history jsonb;"),
          ("      -- Prior quantities are accepted", PRIOR_HISTORY + "      -- Prior quantities are accepted"),
          (PRIOR_LOOP, "        IF weighted_history IS NOT NULL THEN CONTINUE; END IF;\n" + PRIOR_LOOP),
          (PRIOR_TOTALS, WEIGHTED_TOTALS), reverse=reverse)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        _patch()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        DO $$ BEGIN
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Weighted reversal downgrade requires read committed isolation';
          END IF;
        END $$;
        LOCK TABLE accounting.entry,accounting.pool_expense_reversal IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM accounting.pool_expense_reversal
              WHERE basis::jsonb ? 'repriced_returns') THEN
            RAISE EXCEPTION 'Cannot downgrade weighted freight reversals with earlier repriced returns';
          END IF;
        END $$;
    """)
    _patch(reverse=True)
    op.execute("""
        DROP FUNCTION accounting.weighted_reversal_prior_return_groups(integer,integer,text,text,integer,integer,date,integer);
        DROP FUNCTION accounting.weighted_shipment_gross_reversal_sources(integer,date,integer[]);
        DROP FUNCTION accounting.weighted_freight_reprice_return(integer,jsonb,text,text,text,integer);
        DROP FUNCTION accounting.weighted_freight_reversal_sale_slice(jsonb,jsonb,text,jsonb,integer,integer);
    """)
