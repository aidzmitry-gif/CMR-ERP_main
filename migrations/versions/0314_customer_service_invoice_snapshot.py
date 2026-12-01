"""Verify service-line price and unit evidence at invoice issuance."""
from pathlib import Path

from alembic import op

revision = "0314"
down_revision = "0313"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.get_bind().exec_driver_sql(Path(__file__).with_suffix(".up.sql").read_text(encoding="utf-8"))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    if op.get_bind().exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Service invoice downgrade requires READ COMMITTED")
    op.execute("LOCK TABLE sales.deal_document, sales.invoice_issuance_receipt IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().exec_driver_sql("""
        SELECT 1 FROM sales.deal_document
        WHERE kind = 'invoice' AND snapshot_json::jsonb @> '{"lines":[{"line_kind":"service"}]}'
        LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade with issued customer service invoice lines")
    op.execute("""
        DROP TRIGGER verify_service_invoice_receipt ON sales.invoice_issuance_receipt;
        DROP FUNCTION sales.verify_service_invoice_receipt();
        DROP FUNCTION sales.assert_service_invoice_lines(jsonb, integer, text, text);
    """)
