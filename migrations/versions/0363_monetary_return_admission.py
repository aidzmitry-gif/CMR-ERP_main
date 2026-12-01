"""Register positive-cost WMS return admissions on the accounting timeline."""

from pathlib import Path

from alembic import op

revision = "0363"
down_revision = "0362"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $isolation$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Monetary return registration downgrade requires read committed isolation';
        END IF;
      END $isolation$;
      LOCK TABLE wms.shipment_return_stock_admission_line IN ACCESS EXCLUSIVE MODE;
      LOCK TABLE accounting.monetary_return_fifo_source IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.monetary_return_fifo_source) THEN
          RAISE EXCEPTION 'Cannot downgrade with registered monetary return admissions';
        END IF;
      END $guard$;
      DROP TRIGGER register_monetary_return_fifo_source ON wms.shipment_return_stock_admission_line;
      DROP FUNCTION accounting.register_monetary_return_fifo_source();
      DROP FUNCTION accounting.read_monetary_return_fifo_source(integer,integer,date,integer);
      DROP TABLE accounting.monetary_return_fifo_source;
      DROP FUNCTION accounting.assign_monetary_return_fifo_token();
      DROP VIEW accounting.monetary_return_admission_evidence;
    """)
