"""Check interim foreign payments against the exact chronological debt."""

from pathlib import Path

from alembic import op

revision = "0295"
down_revision = "0294"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8-sig"))


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
    LOCK TABLE accounting.shipment_accounting_receipt, wms.shipment_return_intake IN ACCESS EXCLUSIVE MODE;
    DO $restore$
    BEGIN
      IF EXISTS (
        SELECT 1 FROM accounting.shipment_accounting_receipt s
        JOIN wms.physical_shipment_act act ON act.organization_id=s.organization_id
          AND s.source='wms:physical-shipment:'||act.organization_id||':'||act.source_key
        JOIN wms.physical_shipment_act returned ON returned.organization_id=act.organization_id
          AND returned.document_id=act.document_id
        JOIN wms.shipment_return_intake intake ON intake.organization_id=returned.organization_id
          AND intake.act_id=returned.id
        WHERE s.command->>'format'='fx-shipment-v1'
          AND s.snapshot::jsonb->'fx_basis'->'valuation' ? 'interim_payments'
      ) THEN
        RAISE EXCEPTION 'Cannot downgrade with foreign shipment payments and return history';
      END IF;
      EXECUTE replace(pg_get_functiondef(
        'accounting.fx_shipment_interim_payments_before_returns(integer,integer,jsonb)'::regprocedure),
        'accounting.fx_shipment_interim_payments_before_returns','accounting.fx_shipment_interim_payments');
      EXECUTE replace(pg_get_functiondef(
        'accounting.fx_return_invoice_position_before_payments(accounting.entry,text,jsonb,text)'::regprocedure),
        'accounting.fx_return_invoice_position_before_payments','accounting.fx_return_invoice_position');
    END
    $restore$;
    DROP FUNCTION accounting.fx_shipment_interim_payments_before_returns(integer,integer,jsonb);
    DROP FUNCTION accounting.fx_return_invoice_position_before_payments(accounting.entry,text,jsonb,text);
    DROP FUNCTION accounting.fx_return_invoice_position(accounting.entry,text,jsonb,text,boolean);
    """)
