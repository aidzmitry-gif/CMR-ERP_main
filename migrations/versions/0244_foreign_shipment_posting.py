"""Post the first verified foreign shipment in the shared whole-act register."""

from pathlib import Path

from alembic import op

revision = "0244"
down_revision = "0243"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8-sig"))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.shipment_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $restore$
      BEGIN
        IF EXISTS (SELECT 1 FROM accounting.shipment_accounting_receipt
                   WHERE command->>'format'='fx-shipment-v1') THEN
          RAISE EXCEPTION 'Cannot downgrade with recorded foreign shipments';
        END IF;
        EXECUTE replace(pg_get_functiondef('accounting.validate_legacy_shipment_receipt(integer)'::regprocedure),
            'accounting.validate_legacy_shipment_receipt', 'accounting.validate_shipment_receipt');
        EXECUTE replace(pg_get_functiondef('accounting.require_byn_whole_shipment_invoice()'::regprocedure),
            'IF (NEW.command->>''format'') IS DISTINCT FROM ''fx-shipment-v1'' AND EXISTS (', 'IF EXISTS (');
        EXECUTE replace(pg_get_functiondef('accounting.require_foreign_customer_advance_receipt()'::regprocedure),
            'IF NOT accounting.is_foreign_shipment_entry(NEW.entry_id) AND NOT EXISTS (', 'IF NOT EXISTS (');
      END
      $restore$;
      DROP TRIGGER require_foreign_shipment_ledger ON accounting.entry;
      DROP FUNCTION accounting.require_foreign_shipment_ledger();
      DROP FUNCTION accounting.is_foreign_shipment_entry(integer);
      DROP FUNCTION accounting.validate_foreign_shipment_receipt(integer);
      DROP FUNCTION accounting.validate_legacy_shipment_receipt(integer);
      DROP FUNCTION accounting.verify_fx_shipment_value_for_write(integer, integer, jsonb, text);
    """)
