"""Protect FX invoices against the existing BYN-only whole-act receipt."""

from alembic import op

revision = "0242"
down_revision = "0241"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
      CREATE FUNCTION accounting.require_byn_whole_shipment_invoice() RETURNS trigger
      LANGUAGE plpgsql AS $$
      BEGIN
        IF EXISTS (
          SELECT 1
          FROM wms.physical_shipment_act a
          JOIN sales.deal_document d ON d.id=a.document_id AND d.kind='invoice'
          WHERE a.organization_id=NEW.organization_id
            AND a.source_key=split_part(NEW.source,':',4)
            AND NEW.source='wms:physical-shipment:'||a.organization_id||':'||a.source_key
            AND d.snapshot_json->>'currency'<>'BYN'
        ) THEN
          RAISE EXCEPTION 'Foreign invoice cannot use the BYN-only shipment receipt';
        END IF;
        RETURN NEW;
      END $$;

      CREATE TRIGGER require_byn_whole_shipment_invoice
      BEFORE INSERT ON accounting.shipment_accounting_receipt
      FOR EACH ROW EXECUTE FUNCTION accounting.require_byn_whole_shipment_invoice();
    """)


def downgrade():
    op.execute("""
      DROP TRIGGER require_byn_whole_shipment_invoice ON accounting.shipment_accounting_receipt;
      DROP FUNCTION accounting.require_byn_whole_shipment_invoice();
    """)
