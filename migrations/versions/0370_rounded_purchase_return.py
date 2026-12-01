"""Bind zero increments of a booked positive FIFO shipment to the exact return."""

from pathlib import Path

from alembic import op

revision = "0370"
down_revision = "0369"
branch_labels = None
depends_on = None

SLICES = "accounting.monetary_purchase_return_slices(integer,integer,text,text)"
VERIFY = "accounting.verify_quantity_return_package(integer)"
DESTINATIONS = "accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb)"
ONLY_SPLIT = "FROM shares WHERE (SELECT count(*) FROM shares)>1 ORDER BY n"
ALL_SLICES = "FROM shares ORDER BY n"
OLD_PROOF = """    proof := accounting.quantity_customer_return_origin(header.organization_id,header.shipment_receipt_id,
        item.line_source,item.receipt_line_id,item.source_movement_id);"""
NEW_PROOF = OLD_PROOF + """
    IF proof IS NULL THEN
      proof := accounting.rounded_purchase_return_origin(header.organization_id,header.shipment_receipt_id,
          item.line_source,item.receipt_line_id,item.source_movement_id,item.quantity,header.posting_date,header.anchor_entry_id);
    END IF;"""
DATE_GUARD = "    IF accounting.return_freight_after_cutoff(org,before_entry,cutoff,origin_shares) THEN"
ROUNDED_GUARD = """    IF accounting.rounded_purchase_return_expense_conflict(org,before_entry,origin_shares) THEN
        RAISE EXCEPTION 'Rounded purchase return requires freight reconciliation';
    END IF;
""" + DATE_GUARD


def _patch(function, before, after):
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${before}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected rounded-return proof definition for {function}';
        END IF;
        EXECUTE replace(body,$old${before}$old$,$new${after}$new$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    _patch(SLICES, ONLY_SPLIT, ALL_SLICES)
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _patch(VERIFY, OLD_PROOF, NEW_PROOF)
    _patch(DESTINATIONS, DATE_GUARD, ROUNDED_GUARD)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Rounded purchase return downgrade requires read committed isolation';
        END IF;
      END $$;
      LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_receipt r
            WHERE r.snapshot::jsonb @? '$.quantity_origins[*].origin ? (@.kind == "rounded_purchase_return")') THEN
          RAISE EXCEPTION 'Cannot downgrade with posted rounded purchase returns';
        END IF;
      END $$;
    """)
    _patch(DESTINATIONS, ROUNDED_GUARD, DATE_GUARD)
    _patch(VERIFY, NEW_PROOF, OLD_PROOF)
    op.execute("DROP FUNCTION accounting.rounded_purchase_return_expense_conflict(integer,integer,jsonb)")
    op.execute("DROP FUNCTION accounting.rounded_purchase_return_origin(integer,integer,text,integer,integer,numeric,date,integer)")
    _patch(SLICES, ALL_SLICES, ONLY_SPLIT)
