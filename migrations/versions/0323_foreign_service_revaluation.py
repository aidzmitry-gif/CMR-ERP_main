"""Admit verified debt revaluations between foreign service acts."""
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0323"
down_revision = "0322"
branch_labels = None
depends_on = None

HISTORY = ("accounting.foreign_service_history(integer,sales.deal_document,sales.deal_document,"
           "date,jsonb,integer[],integer,text)")
VALUE = "accounting.verify_first_foreign_service_value_for_post(integer,integer,date,jsonb,jsonb,integer)"
BANK = "accounting.verify_foreign_bank_receipt(accounting.bank_import_receipt,accounting.entry,finance.bank_transaction)"
BANK_SPLIT = """      IF excess IS NOT NULL THEN
        IF settlement_before.original IS DISTINCT FROM settlement_nominal THEN"""
PATCHES = (
    (HISTORY, "    payments jsonb := '[]';", "    payments jsonb := '[]';\n    valuations jsonb := '[]';"),
    (HISTORY, "        SELECT * INTO bank FROM accounting.bank_import_receipt", """        IF entry.operation='fx_revaluation' AND entry.posting_date<=performed THEN
            valuations := valuations || jsonb_build_array(accounting.foreign_service_debt_revaluation(
                entry,inv.id,currency_code,buyer_account,expected_dims));
            CONTINUE;
        END IF;
        SELECT * INTO bank FROM accounting.bank_import_receipt"""),
    (HISTORY, "'acts',acts,'payments',payments,'reversals',reversals,",
     "'acts',acts,'payments',payments,'reversals',reversals,'valuations',valuations,"),
    (VALUE, "    IF review IS DISTINCT FROM expected THEN", """    IF jsonb_array_length(history->'valuations')>0 THEN
        expected := expected || jsonb_build_object('interim_revaluations',history->'valuations');
    END IF;
    IF review IS DISTINCT FROM expected THEN"""),
    (BANK, BANK_SPLIT, """      IF excess IS NULL AND s.direction='receipt'
         AND cmd->'settlement_dimensions'->>'settlement_document' ~ '^sales:document:[1-9][0-9]{0,9}$' THEN
        IF split_part(cmd->'settlement_dimensions'->>'settlement_document',':',3)::numeric<=2147483647 THEN
          PERFORM accounting.foreign_service_advance_state(r.organization_id,
            split_part(cmd->'settlement_dimensions'->>'settlement_document',':',3)::integer,e.posting_date,e.id);
        END IF;
      END IF;
""" + BANK_SPLIT),
)


def execute(connection, definition):
    connection.execute(sa.text(definition.replace(":", r"\:")))


def rewrite(connection, *, restore=False):
    for signature, first, second in reversed(PATCHES) if restore else PATCHES:
        definition = connection.exec_driver_sql(f"SELECT pg_get_functiondef('{signature}'::regprocedure)").scalar_one()
        old, new = (second, first) if restore else (first, second)
        if definition.count(old) != 1:
            raise RuntimeError(f"Unexpected definition of {signature}")
        execute(connection, definition.replace(old, new))


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        execute(connection, Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        rewrite(connection)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Foreign service revaluation downgrade requires READ COMMITTED")
    op.execute("LOCK TABLE accounting.bank_import_receipt, sales.service_performance IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1 FROM sales.service_performance WHERE snapshot::jsonb #> '{foreign_valuation,interim_revaluations}' IS NOT NULL
        UNION ALL
        SELECT 1 FROM accounting.bank_import_receipt b
        WHERE (b.snapshot::jsonb #> '{foreign_settlement,customer_advance,service_advance_state}' IS NOT NULL
           OR b.snapshot::jsonb #> '{foreign_settlement,excess_advance,service_advance_state}' IS NOT NULL)
          AND EXISTS (SELECT 1 FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
             WHERE e.organization_id=b.organization_id AND e.operation='fx_revaluation' AND e.id<b.entry_id
               AND l.dimensions->>'settlement_document'='sales:document:'||
                 coalesce(b.command->>'advance_invoice_id',b.command->>'excess_advance_invoice_id'))
        LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade with verified revaluation in foreign service history")
    rewrite(connection, restore=True)
    op.execute("DROP FUNCTION accounting.foreign_service_debt_revaluation(accounting.entry,integer,text,text,jsonb)")
