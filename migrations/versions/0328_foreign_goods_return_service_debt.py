"""Verify service sale and reversal entries in a foreign goods return's debt."""

from importlib import import_module
from pathlib import Path

from alembic import op

revision = "0328"
down_revision = "0327"
branch_labels = None
depends_on = None

POSITION = "accounting.fx_return_invoice_position(accounting.entry,text,jsonb,text,boolean)"
LEGACY = """          WHEN exact_account_only AND e.rule_version='customer-service-sale-fx-v1' THEN NOT EXISTS (
            SELECT 1 FROM sales.service_performance a
            WHERE a.entry_id=e.id AND a.organization_id=e.organization_id
              AND invoice_ref='sales:document:'||a.document_id
              AND a.snapshot->'foreign_valuation'->>'currency'=fx_currency
              AND ((l.currency=fx_currency AND l.side='debit') OR
                   accounting.fx_service_carry_currency(e,l)=fx_currency)
          )"""
VERIFIED = """          WHEN e.rule_version IN ('customer-service-sale-fx-v1','customer-service-reversal-fx-v1') THEN (
            accounting.fx_return_service_evidence(e,invoice_ref,fx_currency)
            AND ((l.currency=fx_currency AND l.side=CASE
                  WHEN e.rule_version='customer-service-sale-fx-v1' THEN 'debit' ELSE 'credit' END)
                 OR accounting.fx_service_carry_currency(e,l)=fx_currency)
          ) IS NOT TRUE"""


def _replace(connection, old, new):
    definition = connection.exec_driver_sql(f"SELECT pg_get_functiondef('{POSITION}'::regprocedure)").scalar_one()
    if definition.count(old) != 1:
        raise RuntimeError("Unexpected foreign return debt position reader")
    import_module("migrations.versions.0323_foreign_service_revaluation").execute(
        connection, definition.replace(old, new)
    )


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    import_module("migrations.versions.0323_foreign_service_revaluation").execute(
        connection, Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    )
    _replace(connection, LEGACY, VERIFIED)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Mixed return downgrade requires READ COMMITTED")
    op.execute("LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1
        FROM accounting.shipment_return_accounting_receipt r
        JOIN accounting.entry e ON e.organization_id=r.organization_id AND e.id<r.anchor_entry_id
        JOIN accounting.line l ON l.entry_id=e.id
        WHERE e.rule_version IN ('customer-service-sale-fx-v1','customer-service-reversal-fx-v1')
          AND l.account_code ~ '^62([.]|$)'
          AND l.dimensions->>'settlement_document'=r.snapshot #>> '{fx_return_basis,settlement,invoice_ref}'
        LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade with a foreign goods return depending on service debt")
    _replace(connection, VERIFIED, LEGACY)
    op.execute("DROP FUNCTION accounting.fx_return_service_evidence(accounting.entry,text,text)")
