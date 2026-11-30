"""Verify the shared advance when services follow physical fulfillment."""
from importlib import import_module
from pathlib import Path

from alembic import op

revision = "0324"
down_revision = "0323"
branch_labels = None
depends_on = None

HISTORY = ("accounting.foreign_service_history(integer,sales.deal_document,sales.deal_document,"
           "date,jsonb,integer[],integer,text)")
VALUE = "accounting.verify_first_foreign_service_value_for_post(integer,integer,date,jsonb,jsonb,integer)"
POST = "sales.verify_first_foreign_service_posting(sales.service_performance)"
STATE = "accounting.foreign_service_advance_state(integer,integer,date,integer)"
PATCHES = (
    (HISTORY, "    admitted integer[] := advance_ids;\nBEGIN", """    admitted integer[] := advance_ids;
    shipment jsonb;
BEGIN
    shipment := accounting.foreign_service_shipment_history(org,inv,agreement,performed,sources,current_entry);
    acts := shipment->'acts';
    advance_used := (shipment->>'advance_used')::numeric;
    advance_book_used := (shipment->>'advance_book_used')::numeric;
    admitted := admitted || ARRAY(SELECT value::integer FROM jsonb_array_elements_text(shipment->'entry_ids'));"""),
    (HISTORY, "IF previous.posting_date>performed",
     "IF previous.entry_id<=(shipment->>'last_anchor')::integer OR previous.posting_date>performed"),
    (HISTORY, "'acts',acts,'payments',payments,",
     "'goods_gross',shipment->'goods_gross','goods_complete',shipment->'goods_complete','acts',acts,'payments',payments,"),
    (VALUE, """    IF EXISTS (SELECT 1 FROM wms.physical_shipment_act WHERE organization_id=org AND document_id=invoice_key) THEN
        RAISE check_violation USING MESSAGE = 'First foreign service valuation cannot reuse earlier fulfillment';
    END IF;
    SELECT * INTO policy FROM accounting.policy WHERE organization_id=org""",
     "    SELECT * INTO policy FROM accounting.policy WHERE organization_id=org"),
    (VALUE, "    native_in := native_in-(history->>'advance_used')::numeric;",
     """    IF current_entry IS NOT NULL AND (history->>'goods_complete')::boolean IS NOT TRUE THEN
        RAISE check_violation USING MESSAGE = 'Mixed invoice requires completed stock fulfillment before service posting';
    END IF;
    native_in := native_in-(history->>'advance_used')::numeric;"""),
    (POST, """       OR EXISTS (SELECT 1 FROM jsonb_array_elements(inv.snapshot_json::jsonb->'lines') l
           WHERE l->>'line_kind' IS DISTINCT FROM 'service' OR l ? 'sku_code')
       OR jsonb_typeof(value) IS DISTINCT FROM 'object'""",
     "       OR jsonb_typeof(value) IS DISTINCT FROM 'object'"),
    (STATE, """    IF NOT EXISTS (SELECT 1 FROM sales.service_performance
        WHERE organization_id=org AND document_id=invoice_key AND snapshot->'result'->>'currency' IN ('USD','EUR')) THEN
        RETURN NULL;
    END IF;
    SELECT * INTO STRICT inv FROM sales.deal_document WHERE id=invoice_key;""",
     """    SELECT * INTO inv FROM sales.deal_document WHERE id=invoice_key;
    IF NOT EXISTS (SELECT 1 FROM sales.service_performance
        WHERE organization_id=org AND document_id=invoice_key AND snapshot->'result'->>'currency' IN ('USD','EUR'))
       AND NOT (coalesce(inv.snapshot_json->>'currency','') IN ('USD','EUR')
         AND EXISTS (SELECT 1 FROM jsonb_array_elements(inv.snapshot_json::jsonb->'lines') line
                     WHERE line->>'line_kind'='service')
         AND EXISTS (SELECT 1 FROM wms.physical_shipment_act WHERE organization_id=org AND document_id=invoice_key))
    THEN
        RETURN NULL;
    END IF;"""),
    (STATE, """    IF EXISTS (SELECT 1 FROM jsonb_array_elements(inv.snapshot_json::jsonb->'lines') line
              WHERE line->>'line_kind' IS DISTINCT FROM 'service')
       OR EXISTS (SELECT 1 FROM wms.physical_shipment_act WHERE organization_id=org AND document_id=invoice_key)
       OR NOT policy.normative_verified THEN
        RAISE check_violation USING MESSAGE = 'Foreign service advance requires an exact service-only invoice and approved policy';
""", """    IF policy.normative_verified IS NOT TRUE THEN
        RAISE check_violation USING MESSAGE = 'Foreign service advance requires an approved policy';
"""),
    (STATE, "    capacity := inv.amount-fulfilled-advance;",
     "    capacity := inv.amount-fulfilled-(history->>'goods_gross')::numeric-advance;"),
    (STATE, "'remaining',round(capacity,2)::text,",
     "'remaining',CASE WHEN (history->>'goods_complete')::boolean THEN round(capacity,2)::text ELSE '0.00' END,"),
)


def rewrite(connection, *, restore=False):
    execute = import_module("migrations.versions.0323_foreign_service_revaluation").execute
    for signature in dict.fromkeys(signature for signature, _, _ in PATCHES):
        definition = connection.exec_driver_sql(f"SELECT pg_get_functiondef('{signature}'::regprocedure)").scalar_one()
        for target, first, second in reversed(PATCHES) if restore else PATCHES:
            if target != signature:
                continue
            old, new = (second, first) if restore else (first, second)
            if definition.count(old) != 1:
                raise RuntimeError(f"Unexpected definition of {signature}")
            definition = definition.replace(old, new)
        execute(connection, definition)


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        execute = import_module("migrations.versions.0323_foreign_service_revaluation").execute
        execute(connection, Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        rewrite(connection)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Mixed foreign fulfillment downgrade requires READ COMMITTED")
    op.execute("LOCK TABLE accounting.bank_import_receipt, sales.service_performance IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1 FROM sales.service_performance
        WHERE jsonb_path_exists(snapshot::jsonb,'$.foreign_valuation.earlier_acts[*] ? (@.kind == "shipment")')
        UNION ALL
        SELECT 1 FROM accounting.bank_import_receipt b JOIN wms.physical_shipment_act a
          ON a.organization_id=b.organization_id
          AND a.document_id::text=coalesce(b.command->>'advance_invoice_id',b.command->>'excess_advance_invoice_id')
        WHERE b.snapshot::jsonb #> '{foreign_settlement,customer_advance,service_advance_state}' IS NOT NULL
           OR b.snapshot::jsonb #> '{foreign_settlement,excess_advance,service_advance_state}' IS NOT NULL
        LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade with posted mixed foreign fulfillment")
    rewrite(connection, restore=True)
    op.execute("DROP FUNCTION accounting.foreign_service_shipment_history(integer,sales.deal_document,"
               "sales.deal_document,date,jsonb,integer)")
