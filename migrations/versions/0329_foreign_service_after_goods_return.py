"""Bind completed warehouse returns to subsequent foreign service acts."""

from importlib import import_module
from pathlib import Path

from alembic import op

revision = "0329"
down_revision = "0328"
branch_labels = None
depends_on = None

STOCK = ("accounting.foreign_service_shipment_history(integer,sales.deal_document,sales.deal_document,"
         "date,jsonb,integer)")
HISTORY = ("accounting.foreign_service_history(integer,sales.deal_document,sales.deal_document,"
           "date,jsonb,integer[],integer,text)")
VALUE = "accounting.verify_first_foreign_service_value_for_post(integer,integer,date,jsonb,jsonb,integer)"
RETURN_HISTORY = ("accounting.foreign_service_return_history(wms.physical_shipment_act,"
                  "accounting.shipment_accounting_receipt,text,date,integer,integer)")
PATCHES = (
    (STOCK, "    goods_complete boolean;", """    goods_complete boolean;
    return_facts jsonb := '[]';
    return_history jsonb;
    last_shipment_page integer;"""),
    (STOCK, """                AND c.source=source_ref AND c.version=1 AND c.entry_id=saved.anchor_entry_id)
           OR EXISTS (SELECT 1 FROM wms.shipment_return_intake r WHERE r.organization_id=org AND r.act_id=step.id)
        THEN""", """                AND c.source=source_ref AND c.version=1 AND c.entry_id=saved.anchor_entry_id)
        THEN"""),
    (STOCK, "        page_index := 0;", "        page_index := 0;\n        last_shipment_page := anchor;"),
    (STOCK, "            page_ids := array_append(page_ids,posted.id);", """            page_ids := array_append(page_ids,posted.id);
            last_shipment_page := greatest(last_shipment_page,posted.id);"""),
    (STOCK, "        goods_gross := goods_gross+(value->'totals'->>'gross')::numeric;", """        goods_gross := goods_gross+(value->'totals'->>'gross')::numeric;
        return_history := accounting.foreign_service_return_history(
            step,saved,value->>'currency',performed,current_entry,last_shipment_page);
        return_facts := return_facts || (return_history->'facts');
        page_ids := page_ids || ARRAY(SELECT row::integer FROM jsonb_array_elements_text(return_history->'entry_ids') row);"""),
    (STOCK, "'goods_complete',goods_complete);", """'goods_complete',goods_complete,
        'returns',(SELECT coalesce(jsonb_agg(row ORDER BY (row->>'entry_id')::integer),'[]')
                   FROM jsonb_array_elements(return_facts) row));"""),
    (HISTORY, "'goods_gross',shipment->'goods_gross','goods_complete',shipment->'goods_complete',",
     "'goods_gross',shipment->'goods_gross','goods_complete',shipment->'goods_complete','returns',shipment->'returns',"),
    (VALUE, "    IF review IS DISTINCT FROM expected THEN", """    IF jsonb_array_length(history->'returns')>0 THEN
        expected := expected || jsonb_build_object('interim_returns',history->'returns');
    END IF;
    IF review IS DISTINCT FROM expected THEN"""),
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
                raise RuntimeError(f"Unexpected definition of {signature}: {old}")
            definition = definition.replace(old, new)
        execute(connection, definition)


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    import_module("migrations.versions.0323_foreign_service_revaluation").execute(
        connection, Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    )
    rewrite(connection)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Return history downgrade requires READ COMMITTED")
    op.execute("LOCK TABLE accounting.bank_import_receipt, sales.service_performance IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1 FROM sales.service_performance
        WHERE snapshot::jsonb #> '{foreign_valuation,interim_returns}' IS NOT NULL
        UNION ALL
        SELECT 1 FROM accounting.bank_import_receipt b
        JOIN accounting.shipment_return_accounting_receipt r
          ON r.organization_id=b.organization_id AND r.anchor_entry_id<b.entry_id
        JOIN accounting.shipment_accounting_receipt s ON s.id=r.shipment_receipt_id
        WHERE s.command->>'format'='fx-shipment-v1'
          AND (s.snapshot #>> '{fx_basis,valuation,invoice_id}' IN (
                b.command->>'advance_invoice_id',b.command->>'excess_advance_invoice_id')
              OR b.command #>> '{settlement_dimensions,settlement_document}' =
                 'sales:document:' || (s.snapshot #>> '{fx_basis,valuation,invoice_id}'))
        LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade with foreign service or bank entries depending on a goods return")
    rewrite(connection, restore=True)
    op.execute(f"DROP FUNCTION {RETURN_HISTORY}")
