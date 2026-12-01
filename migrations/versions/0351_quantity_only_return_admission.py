"""Allow the warehouse to admit proved zero-cost customer returns."""

import sqlalchemy as sa
from alembic import op

revision = "0351"
down_revision = "0350"
branch_labels = None
depends_on = None

TABLE = "shipment_return_stock_admission_line"
ANCHORS = "ck_shipment_return_stock_admission_line_return_stock_admission_line_anchors"
POSITIVE_ANCHORS = (
    "organization_id > 0 AND quality_line_id > 0 AND accounting_line_id > 0 "
    "AND receipt_line_id > 0 AND source_movement_id > 0 AND warehouse_id > 0"
)
NULLABLE_ANCHORS = POSITIVE_ANCHORS.replace(
    "accounting_line_id > 0", "(accounting_line_id IS NULL OR accounting_line_id > 0)",
)
MOVEMENT_JOINS = """                    ON arl.quality_line_id=ql.id AND arl.accounting_line_id=al.accounting_line_id
                  JOIN accounting.line ledger_line ON ledger_line.id=arl.accounting_line_id
                  JOIN accounting.entry ledger_entry ON ledger_entry.id=ledger_line.entry_id"""
QUANTITY_MOVEMENT_JOINS = """                    ON arl.quality_line_id=ql.id AND arl.receipt_id=a.accounting_receipt_id
                    AND arl.accounting_line_id IS NOT DISTINCT FROM al.accounting_line_id
                  LEFT JOIN accounting.line ledger_line ON ledger_line.id=arl.accounting_line_id
                  JOIN accounting.entry ledger_entry ON ledger_entry.id=arl.accounting_entry_id"""
MOVEMENT_COST = """                   AND arl.restored_cost_byn=ledger_line.amount AND ledger_line.quantity=al.quantity
                   AND ledger_line.entry_id=arl.accounting_entry_id AND ledger_line.side='debit'
                   AND ledger_line.category='asset' AND ledger_line.cash=false AND ledger_line.currency='BYN'
                   AND ledger_line.dimensions->>'lot'=al.internal_lot_id
                   AND ledger_line.dimensions->>'warehouse'=al.warehouse
                   AND ledger_line.dimensions->>'sku'=al.sku_code
                   AND ledger_line.dimensions->>'return_quality_line_id'=ql.id::text"""
INSERT_COST = """             OR ledger_line.entry_id IS DISTINCT FROM arl.accounting_entry_id OR ledger_line.side IS DISTINCT FROM 'debit'
             OR ledger_line.category IS DISTINCT FROM 'asset' OR ledger_line.cash IS DISTINCT FROM false
             OR ledger_line.currency IS DISTINCT FROM 'BYN' OR ledger_line.quantity IS DISTINCT FROM NEW.quantity
             OR ledger_line.amount IS DISTINCT FROM arl.restored_cost_byn
             OR ledger_line.dimensions->>'lot' IS DISTINCT FROM NEW.internal_lot_id
             OR ledger_line.dimensions->>'warehouse' IS DISTINCT FROM NEW.warehouse
             OR ledger_line.dimensions->>'sku' IS DISTINCT FROM NEW.sku_code
             OR ledger_line.dimensions->>'return_quality_line_id' IS DISTINCT FROM ql.id::text
"""


def _replace(function, replacements, *, reverse):
    if reverse:
        replacements = [(new, old) for old, new in reversed(replacements)]
    checks = "\n".join(f"""
        IF cardinality(string_to_array(body, $before${old}$before$)) <> 2 THEN
          RAISE EXCEPTION 'Unexpected definition of {function}';
        END IF;
        body := replace(body, $before${old}$before$, $after${new}$after$);
    """ for old, new in replacements)
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        {checks}
        EXECUTE body;
      END $patch$;
    """)


def _patch_guards(*, reverse=False):
    _replace("wms.native_origin_validate_receipt_movement(integer)", [
        (MOVEMENT_JOINS, QUANTITY_MOVEMENT_JOINS),
        (MOVEMENT_COST, """                   AND CASE WHEN al.accounting_line_id IS NULL THEN
                     wms.verify_quantity_return_admission(arl.receipt_id, arl.restored_cost_byn)
                   ELSE
                     true
""" + MOVEMENT_COST + """
                   END"""),
    ], reverse=reverse)
    _replace("wms.guard_shipment_return_stock_admission_line_insert()", [
        ("           WHERE accounting_line_id=NEW.accounting_line_id FOR SHARE;",
         """           WHERE receipt_id=a.accounting_receipt_id AND quality_line_id=NEW.quality_line_id
             AND accounting_line_id IS NOT DISTINCT FROM NEW.accounting_line_id FOR SHARE;"""),
        ("OR arl.id IS NULL OR ledger_line.entry_id IS NULL", "OR arl.id IS NULL"),
        (INSERT_COST, """             OR (CASE WHEN NEW.accounting_line_id IS NULL THEN
               NOT wms.verify_quantity_return_admission(arl.receipt_id, arl.restored_cost_byn)
             ELSE
               ledger_line.entry_id IS NULL
""" + INSERT_COST + """             END)
"""),
    ], reverse=reverse)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.drop_constraint(op.f(ANCHORS), TABLE, schema="wms", type_="check")
    op.alter_column(TABLE, "accounting_line_id", nullable=True, existing_type=sa.Integer(), schema="wms")
    op.create_check_constraint(op.f(ANCHORS), TABLE, NULLABLE_ANCHORS, schema="wms")
    op.execute("""
      CREATE FUNCTION wms.verify_quantity_return_admission(receipt_key integer, cost numeric)
      RETURNS boolean LANGUAGE plpgsql AS $verify$
      BEGIN
        IF receipt_key IS NULL OR cost IS DISTINCT FROM 0 THEN RETURN false; END IF;
        PERFORM accounting.verify_quantity_return_package(receipt_key);
        RETURN true;
      END $verify$;
    """)
    _patch_guards()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE wms.shipment_return_stock_admission_line IN ACCESS EXCLUSIVE MODE;
      DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM wms.shipment_return_stock_admission_line WHERE accounting_line_id IS NULL) THEN
          RAISE EXCEPTION 'Cannot downgrade with admitted quantity-only customer returns';
        END IF;
      END $$;
    """)
    _patch_guards(reverse=True)
    op.execute("DROP FUNCTION wms.verify_quantity_return_admission(integer,numeric)")
    op.drop_constraint(op.f(ANCHORS), TABLE, schema="wms", type_="check")
    op.alter_column(TABLE, "accounting_line_id", nullable=False, existing_type=sa.Integer(), schema="wms")
    op.create_check_constraint(op.f(ANCHORS), TABLE, POSITIVE_ANCHORS, schema="wms")
