"""Accept verified customer return history before a foreign shipment."""

from pathlib import Path

from alembic import op

revision = "0294"
down_revision = "0293"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8-sig"))


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
    LOCK TABLE accounting.shipment_accounting_receipt, accounting.shipment_return_accounting_receipt
        IN ACCESS EXCLUSIVE MODE;
    DO $restore$
    DECLARE
      original text := pg_get_functiondef('accounting.verify_fx_shipment_history(integer,integer,jsonb,text)'::regprocedure);
      start_marker constant text := E'  -- Begin verified foreign shipment return history\\n';
      end_marker constant text := E'  -- End verified foreign shipment return history\\n';
      start_at integer := strpos(original,start_marker);
      end_at integer := strpos(original,end_marker);
      return_validator text := pg_get_functiondef('accounting.validate_fx_return_package(integer,boolean)'::regprocedure);
      old_signature constant text := 'accounting.validate_fx_return_package(receipt_key integer)';
      new_signature constant text := 'accounting.validate_fx_return_package(receipt_key integer, lock_organization boolean)';
      lock_row constant text := '  PERFORM 1 FROM accounting.organization WHERE id=r.organization_id FOR UPDATE;';
      lock_mode constant text := E'  IF lock_organization THEN\\n'||lock_row||E'\\n  END IF;';
    BEGIN
      IF EXISTS (
        SELECT 1 FROM accounting.shipment_return_accounting_receipt r
        JOIN accounting.shipment_accounting_receipt prior
          ON (prior.id,prior.organization_id)=(r.shipment_receipt_id,r.organization_id)
        JOIN accounting.shipment_accounting_receipt later
          ON later.organization_id=r.organization_id AND later.anchor_entry_id>r.anchor_entry_id
        JOIN accounting.entry e ON e.id=later.anchor_entry_id
        WHERE prior.command->>'format'='fx-shipment-v1' AND later.command->>'format'='fx-shipment-v1'
          AND r.posting_date<=e.operation_date
          AND r.snapshot->'fx_return_basis'->'settlement'->>'invoice_ref'=
              'sales:document:'||(later.snapshot->'fx_basis'->'valuation'->>'invoice_id')
          AND (r.snapshot->'fx_return_basis'->'settlement'->>'debt_reduction_original')::numeric>0
      ) THEN
        RAISE EXCEPTION 'Cannot downgrade with a foreign shipment after a verified return';
      END IF;
      IF cardinality(string_to_array(original,start_marker))<>2
         OR cardinality(string_to_array(original,end_marker))<>2 OR end_at<=start_at
         OR cardinality(string_to_array(return_validator,new_signature))<>2
         OR cardinality(string_to_array(return_validator,lock_mode))<>2 THEN
        RAISE EXCEPTION 'Unexpected verified foreign shipment return history definition';
      END IF;
      EXECUTE left(original,start_at-1) || substr(original,end_at+length(end_marker));
      EXECUTE replace(replace(return_validator,new_signature,old_signature),lock_mode,lock_row);
    END
    $restore$;
    DROP FUNCTION accounting.validate_fx_return_package(integer,boolean);
    """)
