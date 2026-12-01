"""Seal zero-cost BYN return quantities beside their commercial journal."""

from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0350"
down_revision = "0349"
branch_labels = None
depends_on = None

TABLE = "shipment_return_accounting_line"
OLD_CHECK = "ck_return_line_cost_signed_0306"
OLD_BASIS = """quantity>0 AND quantity<1000000000000 AND restored_cost_byn>0
    AND original_cogs_byn>=0 AND late_cogs_byn>'-Infinity'::numeric AND late_cogs_byn<'Infinity'::numeric
    AND restored_cost_byn=original_cogs_byn+late_cogs_byn"""
NEW_CHECK = "ck_return_line_quantity_locator_0350"
NEW_BASIS = OLD_BASIS.replace("restored_cost_byn>0", """(
    (accounting_line_id IS NOT NULL AND restored_cost_byn>0)
    OR (accounting_line_id IS NULL AND restored_cost_byn=0 AND original_cogs_byn=0 AND late_cogs_byn=0)
)""")

LEDGER_LOOKUP = """            SELECT l.entry_id, l.side, l.category, l.cash, l.amount, l.quantity, l.dimensions,
                   e.organization_id, e.source, e.operation
              INTO ledger_line
              FROM accounting.line l
              JOIN accounting.entry e ON e.id = l.entry_id
             WHERE l.id = NEW.accounting_line_id
             FOR SHARE OF l, e;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Return accounting inventory line is missing';
            END IF;
"""
LEDGER_CHECK = "            IF ledger_line.organization_id IS DISTINCT FROM header_row.organization_id"
VERIFY_LINES = "WHERE l.receipt_id=r.id\n    LOOP"
VERIFY_SORTED_LINES = "WHERE l.receipt_id=r.id ORDER BY l.id\n  LOOP"
ASSET_COUNT = "(SELECT count(*) FROM accounting.shipment_return_accounting_line WHERE receipt_id=r.id)"
VERIFY_HEADER = "  IF shipment.command->>'format'='fx-shipment-v1' OR r.snapshot::jsonb ? 'fx_return_basis' THEN"


def _patch(function, pairs, *, reverse):
    pairs = [(pair[0], pair[1], pair[2] if len(pair) == 3 else 1) for pair in pairs]
    if reverse:
        pairs = [(after, before, count) for before, after, count in reversed(pairs)]
    changes = "\n".join(f"""
        IF cardinality(string_to_array(body,$old${before}$old$))<>{count + 1} THEN
          RAISE EXCEPTION 'Unexpected quantity return definition for {function}';
        END IF;
        body := replace(body,$old${before}$old$,$new${after}$new$);
    """ for before, after, count in pairs)
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        {changes}
        EXECUTE body;
      END $patch$;
    """)


def _patch_readers(*, reverse=False):
    # Replace the old lookup with a harmless statement so its exact position
    # can be restored on downgrade. Every row still passes the QC comparison.
    _patch("accounting.guard_shipment_return_accounting_line()", [
        (LEDGER_LOOKUP, "            NULL; -- quantity return locator is checked after QC\n"),
        (LEDGER_CHECK, "            IF NEW.accounting_line_id IS NULL THEN RETURN NEW; END IF;\n"
         + LEDGER_LOOKUP + LEDGER_CHECK),
    ], reverse=reverse)
    _patch("accounting.verify_split_return_journal(integer)", [
        (VERIFY_HEADER, "  PERFORM accounting.verify_quantity_return_package(r.id);\n\n" + VERIFY_HEADER),
        (VERIFY_LINES, "WHERE l.receipt_id=r.id AND l.accounting_line_id IS NOT NULL\n    LOOP"),
        (VERIFY_SORTED_LINES, "WHERE l.receipt_id=r.id AND l.accounting_line_id IS NOT NULL ORDER BY l.id\n  LOOP"),
        (ASSET_COUNT, ASSET_COUNT[:-1] + " AND accounting_line_id IS NOT NULL)", 2),
    ], reverse=reverse)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.drop_constraint(op.f(OLD_CHECK), TABLE, schema="accounting", type_="check")
    op.alter_column(TABLE, "accounting_line_id", nullable=True, existing_type=sa.Integer(), schema="accounting")
    op.create_check_constraint(op.f(NEW_CHECK), TABLE, NEW_BASIS, schema="accounting")
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _patch_readers()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Quantity return downgrade requires read committed isolation';
        END IF;
      END $$;
      LOCK TABLE accounting.shipment_return_accounting_line IN ACCESS EXCLUSIVE MODE;
      DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_line WHERE accounting_line_id IS NULL) THEN
          RAISE EXCEPTION 'Cannot downgrade with recorded quantity-only customer returns';
        END IF;
      END $$;
    """)
    _patch_readers(reverse=True)
    op.execute("DROP FUNCTION accounting.verify_quantity_return_package(integer)")
    op.execute("DROP FUNCTION accounting.quantity_customer_return_origin(integer,integer,text,integer,integer)")
    op.drop_constraint(op.f(NEW_CHECK), TABLE, schema="accounting", type_="check")
    op.alter_column(TABLE, "accounting_line_id", nullable=False, existing_type=sa.Integer(), schema="accounting")
    op.create_check_constraint(op.f(OLD_CHECK), TABLE, OLD_BASIS, schema="accounting")
