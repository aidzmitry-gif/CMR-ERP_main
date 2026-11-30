"""Verify returns of previously valued stock from a subsequent native sale."""

from pathlib import Path

from alembic import op

revision = "0377"
down_revision = "0376"
branch_labels = None
depends_on = None

JOURNAL = "accounting.verify_split_return_journal(integer)"
ANCHOR = "  IF NOT r.snapshot::jsonb ? 'split_cogs' THEN"
VERIFY_RESALE = "  PERFORM accounting.verify_monetary_resale_customer_return(r.id);\n" + ANCHOR


def _patch(before, after):
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{JOURNAL}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${before}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected monetary resale return verifier';
        END IF;
        EXECUTE replace(body,$old${before}$old$,$new${after}$new$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        _patch(ANCHOR, VERIFY_RESALE)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Resale return downgrade requires read committed isolation';
        END IF;
        IF EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_receipt
          WHERE snapshot::jsonb ? 'monetary_resale_origins') THEN
          RAISE EXCEPTION 'Cannot downgrade with a posted monetary resale return';
        END IF;
      END $guard$;
    """)
    _patch(VERIFY_RESALE, ANCHOR)
    op.execute("DROP FUNCTION accounting.verify_monetary_resale_customer_return(integer)")
    op.execute("DROP FUNCTION accounting.monetary_resale_return_basis(integer,integer,text,integer,integer)")
