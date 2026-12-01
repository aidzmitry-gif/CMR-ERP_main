"""Register an immutable FIFO source for zero-cost stock returns."""

from pathlib import Path

from alembic import op

revision = "0352"
down_revision = "0351"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE wms.shipment_return_stock_admission_line IN ACCESS EXCLUSIVE MODE;
        LOCK TABLE accounting.quantity_return_fifo_source IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM accounting.quantity_return_fifo_source) THEN
            RAISE EXCEPTION 'Cannot downgrade with registered return FIFO sources';
          END IF;
        END $$;
        DROP TRIGGER register_quantity_return_fifo_source ON wms.shipment_return_stock_admission_line;
        DROP FUNCTION accounting.read_quantity_return_fifo_source(integer,integer,date,integer);
        DROP FUNCTION accounting.register_quantity_return_fifo_source();
        DROP TABLE accounting.quantity_return_fifo_source;
        DROP FUNCTION accounting.assign_quantity_return_fifo_token();
    """)
