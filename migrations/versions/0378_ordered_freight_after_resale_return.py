"""Route signed freight reversal to a later, fully returned resale lot."""

from pathlib import Path

from alembic import op

revision = "0378"
down_revision = "0377"
branch_labels = None
depends_on = None

BASIS = "accounting.split_pool_reversal_basis(integer,integer,date,integer)"
SIGNATURE = "integer,date,integer,integer,integer,integer,integer,numeric"
DECLARATION = "        scope record; pool_overlay jsonb;"
DATED_RETURN = "WHERE s.organization_id=org AND r.posting_date<=cutoff AND r.anchor_entry_id<before_entry"
ORDERED_RETURN = (
    "WHERE s.organization_id=org AND (r.posting_date<=cutoff OR link IS NOT NULL) AND r.anchor_entry_id<before_entry"
)
HOLD = """          RAISE EXCEPTION 'Signed reversal requires a separate check for a return after the later issue';"""
ROUTE = """          IF link IS NOT NULL AND EXISTS (
            SELECT 1 FROM jsonb_array_elements(ordered) fact
            WHERE (fact->'source_entry_id',fact->'source_line_id')=
                  (row_value->'source_entry_id',row_value->'source_line_id')
          ) THEN
            later_return := accounting.ordered_freight_resale_return_line(org,cutoff,before_entry,
                (row_value->>'identity')::integer,(row_value->>'shipment_credit_line_id')::integer,
                stock_source.entry_id,stock_source.id,delta);
            IF later_return IS NOT NULL THEN
              expected := expected||(later_return||jsonb_build_object(
                  'acquisition_entry_id',original_entry,'acquisition_line_id',original_line));
              CONTINUE;
            END IF;
          END IF;
""" + HOLD


def _patch(*, reverse=False):
    pairs = [(DECLARATION, DECLARATION + " later_return jsonb;"), (DATED_RETURN, ORDERED_RETURN), (HOLD, ROUTE)]
    if reverse:
        pairs = [(new, old) for old, new in reversed(pairs)]
    changes = "\n".join(f"""
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected ordered freight resale reversal anchor';
        END IF;
        body := replace(body,$old${old}$old$,$new${new}$new$);
    """ for old, new in pairs)
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{BASIS}'::regprocedure);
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
      LOCK TABLE accounting.pool_expense_reversal IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Ordered resale freight downgrade requires read committed isolation';
        END IF;
        IF EXISTS (SELECT 1 FROM accounting.pool_expense_reversal WHERE basis @? '$.lines[*].resale_return') THEN
          RAISE EXCEPTION 'Cannot downgrade with a posted ordered resale freight reversal';
        END IF;
      END $guard$;
    """)
    _patch(reverse=True)
    op.execute(f"""
        DROP TRIGGER verify_current_ordered_resale_return ON accounting.pool_expense_reversal;
        DROP FUNCTION accounting.verify_current_ordered_resale_return();
        DROP FUNCTION accounting.ordered_freight_resale_return_line({SIGNATURE});
    """)
