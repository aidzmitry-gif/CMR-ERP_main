"""Use confirmed earlier freight when allocating a new expense to returned stock."""

from pathlib import Path

from alembic import op
from sqlalchemy import text

revision = "0365"
down_revision = "0364"
branch_labels = None
depends_on = None

DISTRIBUTION = "accounting.quantity_shipment_expense_distribution(integer,integer,integer,integer,date,integer,numeric)"

DECLARATION = "    distributed numeric; matched integer;"
WITH_BASIS = DECLARATION + """
    carried jsonb; carried_cents numeric;"""
SALE_SCAN = "            issued := 0;"
LOAD_BASIS = """            carried := coalesce(accounting.monetary_freight_sale_basis(
                org,graph,node,through_date,before_token),'{}'::jsonb);
            SELECT coalesce(sum(value::numeric),0) INTO carried_cents FROM jsonb_each_text(carried);
""" + SALE_SCAN
BASE = "sum(booked) AS book,"
CUMULATIVE_BASE = "sum(div((full_book+carried_cents)*upto,quantity)-div((full_book+carried_cents)*(upto-qty),quantity)) AS book,"
NEW_VALUE = "sum(div((full_book+cents)*upto,quantity)-div((full_book+cents)*(upto-qty),quantity)) AS share,"
CUMULATIVE_VALUE = NEW_VALUE.replace("full_book+cents", "full_book+cents+carried_cents")
CHECK = "                issued := issued+part.qty;"
CHECK_BASIS = """                IF carried_cents<>0 AND (
                    coalesce((carried->>part.line_source)::numeric,0)<>part.book-part.sealed
                    OR (SELECT coalesce(sum((returned_row->>'quantity')::numeric),0)
                        FROM jsonb_array_elements(children) returned_row
                        WHERE returned_row->>'line_source'=part.line_source)<>part.qty
                ) THEN RAISE EXCEPTION 'Confirmed freight differs from cumulative cents for sale line %',part.line_source; END IF;
""" + CHECK


def _patch(*, reverse=False):
    pairs = [(DECLARATION, WITH_BASIS), (SALE_SCAN, LOAD_BASIS), (BASE, CUMULATIVE_BASE + " sum(booked) AS sealed,"),
             (NEW_VALUE, CUMULATIVE_VALUE), ("sum(book) AS book,", "sum(book) AS book,sum(sealed) AS sealed,"),
             (CHECK, CHECK_BASIS)]
    if reverse:
        pairs = [(new, old) for old, new in reversed(pairs)]
    checks = "\n".join(f"""
      IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
        RAISE EXCEPTION 'Unexpected cumulative freight anchor';
      END IF;
      body := replace(body,$old${old}$old$,$new${new}$new$);
    """ for old, new in pairs)
    op.execute(f"""
      DO $edit$ DECLARE body text := pg_get_functiondef('{DISTRIBUTION}'::regprocedure);
      BEGIN
        {checks}
        EXECUTE body;
      END $edit$;
    """)


def _lock_organizations():
    op.execute("""
      DO $guard$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Cumulative freight registration requires read committed isolation';
        END IF;
      END $guard$;
      LOCK TABLE accounting.organization IN SHARE ROW EXCLUSIVE MODE;
      DO $lock$ BEGIN
        PERFORM id FROM accounting.organization ORDER BY id FOR UPDATE;
      END $lock$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    _lock_organizations()
    op.execute("LOCK TABLE accounting.late_pool_package IN SHARE ROW EXCLUSIVE MODE")
    boundary = op.get_bind().execute(text("SELECT coalesce(max(late_entry_id),0) FROM accounting.late_pool_package")).scalar_one()
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8").replace("__LEGACY_ENTRY__", str(boundary)))
    _patch()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    _lock_organizations()
    op.execute("LOCK TABLE accounting.late_pool_package IN ACCESS EXCLUSIVE MODE")
    op.execute("""
      DO $guard$
      BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.late_pool_package p
          WHERE p.late_entry_id>accounting.cumulative_monetary_freight_legacy_entry()
            AND p.calculation::jsonb @? '$.destinations[*].monetary_admission_line_id'
        ) THEN RAISE EXCEPTION 'Cannot downgrade with monetary freight posted under cumulative valuation'; END IF;
      END $guard$;
    """)
    _patch(reverse=True)
    op.execute("DROP FUNCTION accounting.monetary_freight_sale_basis(integer,jsonb,jsonb,date,integer)")
    op.execute("DROP FUNCTION accounting.cumulative_monetary_freight_legacy_entry()")
