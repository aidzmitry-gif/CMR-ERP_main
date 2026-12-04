"""Verify and replay freight reversals under the weighted-average policy."""

from pathlib import Path

from alembic import op

revision = "0392"
down_revision = "0391"
branch_labels = None
depends_on = None

STRUCTURE = "accounting.verify_pool_expense_reversal_structure(integer)"
COMPARE = "accounting.compare_fifo_reversal_amounts(integer,integer,date,integer,jsonb)"
SHIPMENT = "accounting.validate_weighted_shipment_costs(integer)"
ITEMIZED = "accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb)"

FIFO_ONLY = "OR p.calculation->>'inventory_method' IS DISTINCT FROM 'fifo'"
RECOGNIZED_METHOD = """
     OR (p.calculation->>'inventory_method'='fifo'
         OR (p.calculation->>'inventory_method'='weighted_average'
             AND e.rule_version='pool-expense-reversal-v2'
             AND r.basis->>'method'='weighted_average')) IS NOT TRUE"""
STRUCTURE_BRANCH = "IF accounting.requires_signed_fifo_reversal(p.calculation) OR"
WEIGHTED_STRUCTURE = """IF p.calculation->>'inventory_method'='weighted_average' THEN
    IF jsonb_typeof(r.basis->'lines') IS DISTINCT FROM 'array' THEN
      RAISE EXCEPTION 'Weighted reversal must provide signed journal lines';
    END IF;
    SELECT jsonb_agg(jsonb_build_array(j.item->>'account',j.item->'dimensions',
            (j.item->>'amount_byn')::numeric,j.item->>'side') ORDER BY j.ordinal)
    INTO expected FROM jsonb_array_elements(r.basis->'lines') WITH ORDINALITY j(item,ordinal);
  ELS""" + STRUCTURE_BRANCH
SIGNED = "r.basis->>'method'='signed_fifo' THEN"
SIGNED_WEIGHTED = "r.basis->>'method' IN ('signed_fifo','weighted_average') THEN"

COMPARE_DECL = "DECLARE signed_basis jsonb;"
COMPARE_ENTRY = "SELECT * INTO STRICT orig FROM accounting.entry WHERE id=p.late_entry_id AND organization_id=org;"
WEIGHTED_COMPARE = """
    IF p.calculation->>'inventory_method'='weighted_average' THEN
      SELECT r.basis INTO STRICT weighted_saved FROM accounting.pool_expense_reversal r
      WHERE r.organization_id=org AND r.original_entry_id=orig.id AND r.entry_id=before_entry;
      weighted_proof := accounting.weighted_freight_reversal_basis(org,orig.id,cutoff,before_entry);
      IF weighted_proof->'lines' IS DISTINCT FROM provided OR weighted_saved->'lines' IS DISTINCT FROM provided
         OR EXISTS (SELECT 1 FROM jsonb_each(weighted_proof) f WHERE weighted_saved->f.key IS DISTINCT FROM f.value)
         OR (weighted_saved->>'expense_id')::integer IS DISTINCT FROM (p.calculation->>'expense_id')::integer THEN
        RAISE EXCEPTION 'Weighted freight reversal differs from the verified journal calculation';
      END IF;
      RETURN;
    END IF;"""

FREIGHT_VALUE = "accounting.verified_weighted_freight_value(r.organization_id,e.id,l.id)"
WEIGHTED_VALUE = "accounting.verified_weighted_reversal_value(r.organization_id,e.id,l.id)"
READERS = (
    (STRUCTURE, ((FIFO_ONLY, RECOGNIZED_METHOD), (STRUCTURE_BRANCH, WEIGHTED_STRUCTURE), (SIGNED, SIGNED_WEIGHTED))),
    (COMPARE, ((COMPARE_DECL, COMPARE_DECL + " weighted_proof jsonb; weighted_saved jsonb;"),
               (COMPARE_ENTRY, COMPARE_ENTRY + WEIGHTED_COMPARE))),
    (ITEMIZED, ((SIGNED, SIGNED_WEIGHTED),)),
    (SHIPMENT, ((f"AND NOT {FREIGHT_VALUE}", f"AND NOT {FREIGHT_VALUE}\n         AND NOT {WEIGHTED_VALUE}"),
                (f"OR {FREIGHT_VALUE});", f"OR {FREIGHT_VALUE} OR {WEIGHTED_VALUE});"))),
)


def _patch(*, reverse=False):
    for function, pairs in (reversed(READERS) if reverse else READERS):
        if reverse:
            pairs = tuple((new, old) for old, new in reversed(pairs))
        changes = "\n".join(f"""
            IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
                RAISE EXCEPTION 'Unexpected weighted reversal definition for {function}';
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
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        _patch()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        DO $$ BEGIN
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Weighted freight reversal downgrade requires read committed isolation';
          END IF;
        END $$;
        LOCK TABLE accounting.entry, accounting.pool_expense_reversal IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS (
            SELECT 1 FROM accounting.pool_expense_reversal r
            JOIN accounting.late_pool_package p ON p.late_entry_id=r.original_entry_id
              AND p.organization_id=r.organization_id
            WHERE p.calculation->>'inventory_method'='weighted_average'
          ) THEN RAISE EXCEPTION 'Cannot downgrade posted weighted freight reversal history'; END IF;
        END $$;
    """)
    _patch(reverse=True)
    op.execute("""
        DROP FUNCTION accounting.verified_weighted_reversal_value(integer,integer,integer);
        DROP FUNCTION accounting.weighted_freight_reversal_basis(integer,integer,date,integer);
        DROP FUNCTION accounting.weighted_freight_reversal_sale(integer,integer,text,text,text,numeric);
        DROP FUNCTION accounting.weighted_freight_reversal_stock(integer,text,text,text,date,integer,numeric);
        DROP FUNCTION accounting.weighted_freight_reversal_prior_return(integer,integer,integer);
    """)
