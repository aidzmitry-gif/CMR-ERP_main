"""Bind first foreign service acts to their exact, atomic accounting journal."""
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0319"
down_revision = "0318"
branch_labels = None
depends_on = None


def execute(connection, definition):
    connection.execute(sa.text(definition.replace(":", r"\:")))


PATCHES = (
    ("sales.check_service_performance()", "    SELECT * INTO issue FROM sales.invoice_issuance_receipt",
     """    IF inv.snapshot_json->>'currency' IN ('USD','EUR') THEN
        PERFORM sales.verify_first_foreign_service_posting(NEW);
        RETURN NEW;
    END IF;
    SELECT * INTO issue FROM sales.invoice_issuance_receipt"""),
    ("sales.check_service_performance_reversal()", "    SELECT * INTO inv FROM sales.deal_document",
     """    IF act.snapshot->'result'->>'currency' IS DISTINCT FROM 'BYN' THEN
        RAISE check_violation USING MESSAGE = 'Foreign service act requires its dedicated reversal';
    END IF;
    SELECT * INTO inv FROM sales.deal_document"""),
    ("sales.require_service_performance()", "NEW.rule_version='customer-service-sale-v1'",
     "NEW.rule_version IN ('customer-service-sale-v1','customer-service-sale-fx-v1')"),
    ("accounting.require_foreign_customer_advance_receipt()",
     "IF NOT accounting.is_foreign_shipment_entry(NEW.entry_id) AND NOT EXISTS (",
     """IF NOT accounting.is_foreign_shipment_entry(NEW.entry_id)
      AND NOT EXISTS (SELECT 1 FROM sales.service_performance a JOIN accounting.entry e ON e.id=a.entry_id
          WHERE a.entry_id=NEW.entry_id AND e.rule_version='customer-service-sale-fx-v1')
      AND NOT EXISTS ("""),
    ("accounting.verify_foreign_customer_advance(accounting.bank_import_receipt,accounting.entry,"
     "finance.bank_transaction,accounting.line,accounting.line,integer,jsonb,jsonb)",
     "         OR EXISTS (SELECT 1 FROM wms.physical_shipment_act WHERE organization_id=r.organization_id",
     """         OR EXISTS (SELECT 1 FROM sales.service_performance
             WHERE organization_id=r.organization_id AND document_id=invoice.id
               AND snapshot->'result'->>'currency'=s.currency)
         OR EXISTS (SELECT 1 FROM wms.physical_shipment_act WHERE organization_id=r.organization_id"""),
)


def update_guards(connection, *, restore=False):
    for signature, former, replacement in PATCHES:
        old, new = (replacement, former) if restore else (former, replacement)
        original = connection.exec_driver_sql(f"SELECT pg_get_functiondef('{signature}'::regprocedure)").scalar_one()
        if original.count(old) != 1:
            raise RuntimeError(f"Unexpected definition of {signature}")
        execute(connection, original.replace(old, new))


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    signature = "accounting.verify_first_foreign_service_value"
    original = connection.exec_driver_sql(
        f"SELECT pg_get_functiondef('{signature}(integer,integer,date,jsonb,jsonb)'::regprocedure)"
    ).scalar_one()
    old_parameters = "requested jsonb, review jsonb)"
    old_history = "AND NOT(e.id=ANY(bank_ids))"
    if original.count(old_parameters) != 1 or original.count(old_history) != 1:
        raise RuntimeError("Unexpected foreign service valuation definition")
    execute(connection, original.replace(signature, "accounting.verify_first_foreign_service_value_for_post", 1)
            .replace(old_parameters, "requested jsonb, review jsonb, current_entry integer)")
            .replace(old_history, old_history + " AND e.id IS DISTINCT FROM current_entry"))
    execute(connection, Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    update_guards(connection)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Foreign service posting downgrade requires READ COMMITTED")
    op.execute("LOCK TABLE sales.service_performance, accounting.entry, accounting.line IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql(
        "SELECT 1 FROM sales.service_performance WHERE snapshot::jsonb ? 'foreign_valuation' LIMIT 1"
    ).first():
        raise RuntimeError("Cannot downgrade with recorded foreign service acts")
    update_guards(connection, restore=True)
    op.execute("""
        DROP TRIGGER require_foreign_service_performance ON accounting.entry;
        DROP FUNCTION sales.verify_first_foreign_service_posting(sales.service_performance);
        DROP FUNCTION sales.expected_first_foreign_service_ledger(jsonb,jsonb,text);
        DROP FUNCTION sales.foreign_service_ledger_line(text,text,numeric,jsonb,text,numeric,numeric,integer,date,text);
        DROP FUNCTION accounting.verify_first_foreign_service_value_for_post(integer,integer,date,jsonb,jsonb,integer);
    """)
