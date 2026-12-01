"""Check direct FIFO freight before admitting a rounded zero-cost return."""

from alembic import op

revision = "0371"
down_revision = "0370"
branch_labels = None
depends_on = None

FUNCTION = "accounting.rounded_purchase_return_origin(integer,integer,text,integer,integer,numeric,date,integer)"
DIRECT_FREIGHT_GUARD = """    -- Direct postings carry the exact acquisition in their two FIFO histories.
    IF EXISTS (
        SELECT 1 FROM accounting.late_pool_package p
        JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=org
        CROSS JOIN LATERAL jsonb_array_elements(p.calculation::jsonb->'pools') pool
        CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') move
        JOIN jsonb_array_elements(original.pages) page ON page->>'entry_id'=move->>'entry_id'
        CROSS JOIN LATERAL jsonb_array_elements(move#>'{baseline,layers}') baseline
        JOIN LATERAL jsonb_array_elements(move#>'{prospective,layers}') prospective
          ON (prospective->'source_entry_id',prospective->'source_line_id')=
             (baseline->'source_entry_id',baseline->'source_line_id')
        WHERE p.organization_id=org AND e.posting_date<=cutoff
          AND (before_entry IS NULL OR e.id<before_entry)
          AND move->>'kind'='entry'
          AND (baseline->'source_entry_id',baseline->'source_line_id')=(proof->'entry_id',proof->'line_id')
          AND baseline->'inventory_dimensions'=proof->'inventory_dimensions'
          AND (baseline->>'amount_byn')::numeric<>(prospective->>'amount_byn')::numeric
    ) THEN RETURN NULL; END IF;

"""
EXISTING_GUARD = "    -- A late expense on this sale needs a combined, signed cost distribution."


def _patch(before, after):
    if op.get_context().dialect.name == "postgresql":
        op.execute(f"""
          DO $patch$ DECLARE body text := pg_get_functiondef('{FUNCTION}'::regprocedure);
          BEGIN
            IF cardinality(string_to_array(body,$old${before}$old$))<>2 THEN
              RAISE EXCEPTION 'Unexpected rounded purchase return origin definition';
            END IF;
            EXECUTE replace(body,$old${before}$old$,$new${after}$new$);
          END $patch$;
        """)


def upgrade():
    _patch(EXISTING_GUARD, DIRECT_FREIGHT_GUARD + EXISTING_GUARD)


def downgrade():
    _patch(DIRECT_FREIGHT_GUARD + EXISTING_GUARD, EXISTING_GUARD)
