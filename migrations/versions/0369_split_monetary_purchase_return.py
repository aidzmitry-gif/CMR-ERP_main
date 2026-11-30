"""Prove booked FIFO cents per physical purchase receipt at customer return."""

from pathlib import Path

from alembic import op

revision = "0369"
down_revision = "0368"
branch_labels = None
depends_on = None

ANCHOR = "  PERFORM accounting.verify_quantity_return_package(r.id);"
VERIFY = ANCHOR + "\n  PERFORM accounting.verify_monetary_purchase_return_slices(r.id);"


def _patch_verifier(before, after):
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('accounting.verify_split_return_journal(integer)'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${before}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected split return verifier definition';
        END IF;
        EXECUTE replace(body,$old${before}$old$,$new${after}$new$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _patch_verifier(ANCHOR, VERIFY)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Split monetary return downgrade requires read committed isolation';
        END IF;
      END $$;
      LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $$ BEGIN
        IF EXISTS (
          SELECT 1
          FROM accounting.shipment_return_accounting_receipt r
          JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=r.id AND l.accounting_line_id IS NOT NULL
          CROSS JOIN LATERAL accounting.monetary_purchase_return_slices(
            r.organization_id,r.shipment_receipt_id,l.line_source,l.original_lot
          ) p
          WHERE p.receipt_line_id=l.receipt_line_id AND p.source_movement_id=l.source_movement_id
        ) THEN
          RAISE EXCEPTION 'Cannot downgrade with posted split monetary purchase returns';
        END IF;
      END $$;
    """)
    _patch_verifier(VERIFY, ANCHOR)
    op.execute("DROP FUNCTION accounting.verify_monetary_purchase_return_slices(integer)")
    op.execute("DROP FUNCTION accounting.monetary_purchase_return_slices(integer,integer,text,text)")
