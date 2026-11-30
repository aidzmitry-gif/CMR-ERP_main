"""Support a second zero-cost customer return using its sealed resale."""

from pathlib import Path

from alembic import op

revision = "0355"
down_revision = "0354"
branch_labels = None
depends_on = None

ORIGIN = "quantity_customer_return_origin(integer,integer,text,integer,integer)"
PURCHASE_ORIGIN = "quantity_customer_return_purchase_origin"
ANCHOR = "       OR proof->>'act_digest' IS DISTINCT FROM header.act_digest"
RESALE_ORDER = """       OR (proof->>'kind'='quantity_customer_return'
           AND ((proof->>'resale_entry_id')::integer<header.anchor_entry_id) IS NOT TRUE)
"""


def _patch_order(old, new):
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef('accounting.verify_quantity_return_package(integer)'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$before${old}$before$))<>2 THEN
          RAISE EXCEPTION 'Unexpected quantity return package verifier';
        END IF;
        EXECUTE replace(body,$before${old}$before$,$after${new}$after$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(f"ALTER FUNCTION accounting.{ORIGIN} RENAME TO {PURCHASE_ORIGIN}")
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _patch_order(ANCHOR, RESALE_ORDER + ANCHOR)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.shipment_return_accounting_receipt r,
          LATERAL jsonb_array_elements(r.snapshot::jsonb->'quantity_origins') c
          WHERE c#>>'{origin,kind}'='quantity_customer_return'
        ) THEN RAISE EXCEPTION 'Cannot downgrade with posted returns after quantity-only resale'; END IF;
      END $$;
    """)
    _patch_order(RESALE_ORDER + ANCHOR, ANCHOR)
    op.execute(f"DROP FUNCTION accounting.{ORIGIN}")
    op.execute(f"ALTER FUNCTION accounting.{ORIGIN.replace('quantity_customer_return_origin', PURCHASE_ORIGIN)} "
               "RENAME TO quantity_customer_return_origin")
