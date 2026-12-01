"""Extend exact service-invoice and no-stock cancellation guards to service-only invoices."""
import sqlalchemy as sa
from alembic import op

revision = "0315"
down_revision = "0314"
branch_labels = None
depends_on = None


SERVICE_GUARD = "sales.assert_service_invoice_lines(jsonb,integer,text,text)"
RECEIPT_GUARD = "sales.verify_service_invoice_receipt()"
NO_STOCK_GUARD = "sales.check_no_stock_cancellation(text)"
CHANGES = {
    "sales.check_invoice_issuance_reserve_mode()": (
        ("mode NOT IN ('stock', 'on_order')", "mode NOT IN ('stock', 'on_order', 'service')"),
        ("mode='on_order' AND (NEW.reservation_digest IS NOT NULL",
         "mode IN ('on_order','service') AND (NEW.reservation_digest IS NOT NULL"),
    ),
    SERVICE_GUARD: (
        ("        RETURN false;", """        IF supply_mode = 'service' THEN
            RAISE check_violation USING MESSAGE = 'Service invoice requires service lines';
        END IF;
        RETURN false;"""),
        ("OR supply_mode IS DISTINCT FROM 'stock' OR reservation IS NULL",
         """OR NOT (
           (supply_mode = 'stock' AND reservation IS NOT NULL)
           OR (supply_mode = 'service' AND reservation IS NULL)
       ) IS TRUE"""),
        ("OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(lines) l WHERE coalesce(l->>'sku_code', '') <> '')",
         """OR (supply_mode = 'stock' AND NOT EXISTS (
           SELECT 1 FROM jsonb_array_elements(lines) l WHERE coalesce(l->>'sku_code', '') <> ''
       ))"""),
        ("IF cardinality(seen) > 0 OR coalesce(line->>'sku_code', '') = ''",
         "IF supply_mode = 'service' OR cardinality(seen) > 0 OR coalesce(line->>'sku_code', '') = ''"),
    ),
    RECEIPT_GUARD: (
        ("    IF sales.assert_service_invoice_lines(", """    IF invoice.snapshot_json->>'reserve_mode' = 'service'
       AND invoice.reserve_status IS DISTINCT FROM 'unreserved' THEN
        RAISE check_violation USING MESSAGE = 'Service invoice has an invalid reserve status';
    END IF;
    IF sales.assert_service_invoice_lines("""),
        ("CASE WHEN invoice.reserve_status = 'reserved' THEN coalesce(invoice.snapshot_json->>'reserve_mode', 'stock') END,",
         """CASE
            WHEN invoice.reserve_status = 'reserved' THEN coalesce(invoice.snapshot_json->>'reserve_mode', 'stock')
            WHEN invoice.snapshot_json->>'reserve_mode' = 'service' THEN 'service'
        END,"""),
    ),
    NO_STOCK_GUARD: (
        ("d.snapshot_json->>'reserve_mode'='on_order'", "d.snapshot_json->>'reserve_mode' IN ('on_order','service')"),
        ("i.response->'document'->>'reserve_mode'='on_order'",
         "i.response->'document'->>'reserve_mode'=d.snapshot_json->>'reserve_mode'"),
    ),
}


def amend_guards(connection, *, reverse=False):
    for signature, replacements in CHANGES.items():
        definition = connection.execute(sa.text("SELECT pg_get_functiondef(CAST(:signature AS regprocedure))"),
                                        {"signature": signature}).scalar_one()
        for before, after in reversed(replacements) if reverse else replacements:
            source, target = (after, before) if reverse else (before, after)
            if definition.count(source) != 1:
                raise RuntimeError(f"Unexpected function body for {signature}")
            definition = definition.replace(source, target, 1)
        connection.execute(sa.text(definition.replace(":", r"\:")))


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        amend_guards(connection)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Service-only invoice downgrade requires READ COMMITTED")
    connection.exec_driver_sql("LOCK TABLE sales.deal_document, sales.invoice_issuance_receipt IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1 FROM sales.deal_document WHERE kind = 'invoice'
        AND (snapshot_json->>'reserve_mode' = 'service' OR terms_json->>'reserve_mode' = 'service')
        LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade with service-only invoices")
    amend_guards(connection, reverse=True)
