"""Continue valued native returns after an authenticated ordered freight reversal."""

from pathlib import Path

from alembic import op

revision = "0374"
down_revision = "0373"
branch_labels = None
depends_on = None

BASIS = "accounting.direct_freight_return_basis(integer,integer,text,text,integer,integer,date,integer)"
VERIFY = "accounting.verify_direct_freight_return(integer,integer)"
JOURNAL = "accounting.verify_split_return_journal(integer)"
HISTORY = "accounting.direct_freight_history_groups(integer,integer,jsonb,jsonb)"

DECLARATION = "sources jsonb := '[]'::jsonb;"
WITH_REVERSALS = DECLARATION + "\n        corrections jsonb := '[]'::jsonb;"
ACTIVE = "OR sale_cents+freight.delta_cents<0 OR freight.reversal_entry_id IS NOT NULL THEN"
SUPPORTED = "OR (freight.reversal_entry_id IS NULL AND sale_cents+freight.delta_cents<0) THEN"
BEFORE = "        sale_cents := sale_cents+freight.delta_cents;"
AFTER = """        IF freight.reversal_entry_id IS NOT NULL THEN
            PERFORM accounting.verify_pool_expense_reversal(freight.reversal_entry_id);
            corrections := corrections||jsonb_build_object(
                'expense_entry_id',freight.expense_entry_id,'reversed_by',freight.reversal_entry_id);
            prior_entry := freight.expense_entry_id;
            CONTINUE;
        END IF;
""" + BEFORE
EMPTY = "IF jsonb_array_length(sources)=0 THEN RETURN NULL; END IF;"
KEEP_REVERSED = "IF jsonb_array_length(sources)=0 AND jsonb_array_length(corrections)=0 THEN RETURN NULL; END IF;"
RETURN_BASIS = "'full_quantity',portion.shipped_quantity::numeric(24,6)::text, 'sources',sources,"
WITH_PROOF = RETURN_BASIS + "\n        'reversals',corrections,"
VERIFY_SOURCES = "OR trace->'sources' IS DISTINCT FROM basis->'sources'"
VERIFY_CORRECTIONS = VERIFY_SOURCES + """
       OR coalesce(trace->'physical_freight_reversals','[]'::jsonb) IS DISTINCT FROM basis->'reversals'"""
GROUPS = "ELSE s.value->'groups' END) g(value)"
COMPENSATED = """WHEN jsonb_array_length(package_groups->'reversals')>0
            THEN accounting.direct_freight_history_groups(h.id,l.quality_line_id,
              package_groups->'reversals',s.value->'groups')
            """ + GROUPS


def _patch(function, changes):
    for before, after in changes:
        op.execute(f"""
        DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
        BEGIN
            IF cardinality(string_to_array(body,$before${before}$before$))<>2 THEN
                RAISE EXCEPTION 'Unexpected direct freight history definition for {function}';
            END IF;
            EXECUTE replace(body,$before${before}$before$,$after${after}$after$);
        END $patch$;
        """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _patch(BASIS, ((DECLARATION, WITH_REVERSALS), (ACTIVE, SUPPORTED), (BEFORE, AFTER),
                   (EMPTY, KEEP_REVERSED), (RETURN_BASIS, WITH_PROOF)))
    _patch(VERIFY, ((VERIFY_SOURCES, VERIFY_CORRECTIONS),))
    _patch(JOURNAL, ((GROUPS, COMPENSATED),))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
        DO $guard$ BEGIN
            IF current_setting('transaction_isolation')<>'read committed' THEN
                RAISE EXCEPTION 'Freight return history downgrade requires read committed isolation';
            END IF;
            IF EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_receipt
                WHERE snapshot::jsonb @? '$.late_cost_attribution[*].physical_freight_reversals') THEN
                RAISE EXCEPTION 'Cannot downgrade with returns posted after ordered freight reversal';
            END IF;
        END $guard$;
    """)
    _patch(JOURNAL, ((COMPENSATED, GROUPS),))
    _patch(VERIFY, ((VERIFY_CORRECTIONS, VERIFY_SOURCES),))
    _patch(BASIS, ((WITH_PROOF, RETURN_BASIS), (KEEP_REVERSED, EMPTY), (AFTER, BEFORE),
                   (SUPPORTED, ACTIVE), (WITH_REVERSALS, DECLARATION)))
    op.execute(f"DROP FUNCTION {HISTORY}")
