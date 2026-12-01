"""Authenticate rounded zero returns for a single fully reversed freight origin."""

from pathlib import Path

from alembic import op

revision = "0376"
down_revision = "0375"
branch_labels = None
depends_on = None

ORIGIN = "accounting.rounded_purchase_return_origin(integer,integer,text,integer,integer,numeric,date,integer)"
SINGLE = ("accounting.single_receipt_rounded_return_reversals"
          "(integer,integer,text,text,integer,integer,date,integer,integer[])")
DECLARATION = "freight_basis jsonb; previous_adjusted numeric; invalid_history boolean;"
WITH_SINGLE = DECLARATION + "\n        single_reversals jsonb;"
REQUIRE_BASIS = """        IF freight_basis IS NULL OR freight_basis->'sources' IS DISTINCT FROM '[]'::jsonb"""
ALLOW_SINGLE = """        IF freight_basis IS NULL THEN
            single_reversals := accounting.single_receipt_rounded_return_reversals(org,shipment_id,
                physical_source,original.lot,wms_line,incoming_movement,cutoff,before_entry,freight_entries);
            IF single_reversals IS NULL THEN RETURN NULL; END IF;
        ELSIF freight_basis->'sources' IS DISTINCT FROM '[]'::jsonb"""
VERIFY_GROUPS = "        SELECT coalesce(sum((effective.groups#>>'{0,adjusted_byn}')::numeric),0),"
SPLIT_ONLY = "        IF freight_basis IS NOT NULL THEN\n" + VERIFY_GROUPS
GROUPS_END = "        IF invalid_history OR previous_adjusted*100<>previous_cents THEN RETURN NULL; END IF;"
GROUPS_CLOSE = GROUPS_END + "\n        END IF;"
RECORD = """        proof := proof||jsonb_build_object('physical_freight_reversals',freight_basis->'reversals');
    END IF;"""
RECORD_SINGLE = """        proof := proof||jsonb_build_object('physical_freight_reversals',freight_basis->'reversals');
    ELSIF single_reversals IS NOT NULL THEN
        proof := proof||jsonb_build_object('physical_freight_reversals',single_reversals,
                                           'single_receipt_freight_history',true);
    END IF;"""
CHANGES = ((DECLARATION, WITH_SINGLE), (REQUIRE_BASIS, ALLOW_SINGLE), (VERIFY_GROUPS, SPLIT_ONLY),
           (GROUPS_END, GROUPS_CLOSE), (RECORD, RECORD_SINGLE))


def _patch(changes):
    replacements = "\n".join(f"""
        IF cardinality(string_to_array(body,$old${before}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected single receipt return basis';
        END IF;
        body := replace(body,$old${before}$old$,$new${after}$new$);
    """ for before, after in changes)
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{ORIGIN}'::regprocedure);
      BEGIN
        {replacements}
        EXECUTE body;
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _patch(CHANGES)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Single receipt rounded return downgrade requires read committed isolation';
        END IF;
        IF EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_receipt
            WHERE snapshot::jsonb @? '$.quantity_origins[*].origin.single_receipt_freight_history ? (@ == true)') THEN
          RAISE EXCEPTION 'Cannot downgrade with single-receipt rounded returns after freight reversal';
        END IF;
      END $guard$;
    """)
    _patch([(after, before) for before, after in reversed(CHANGES)])
    op.execute(f"DROP FUNCTION {SINGLE}")
