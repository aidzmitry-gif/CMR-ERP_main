"""Bind automatic service allocations to the supplier act and customer documents."""
from alembic import op

revision = "0300"
down_revision = "0299"
branch_labels = None
depends_on = None

DDL = r"""
CREATE FUNCTION procurement.expense_period_shares(doc jsonb, line text) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $shares$
    SELECT coalesce(sum((part->>'amount')::numeric),0)
    FROM jsonb_array_elements(coalesce(doc->'registration'->'period_allocations_by_line'->line,'[]'::jsonb)) part
$shares$;

CREATE FUNCTION procurement.expense_period_shares_valid(doc jsonb) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE AS $valid$
DECLARE splits jsonb := doc #> '{registration,period_allocations_by_line}';
BEGIN
    IF splits IS NULL THEN RETURN true; END IF;
    IF doc->>'currency' IS DISTINCT FROM 'BYN' OR jsonb_typeof(splits) IS DISTINCT FROM 'object'
       OR splits='{}'::jsonb OR jsonb_typeof(doc->'expense_lines') IS DISTINCT FROM 'array'
    THEN RETURN false; END IF;

    IF EXISTS (
        SELECT 1 FROM jsonb_each(splits) AS s(line,parts)
        WHERE jsonb_typeof(s.parts) IS DISTINCT FROM 'array' OR
            CASE WHEN jsonb_typeof(s.parts)='array' THEN jsonb_array_length(s.parts) NOT BETWEEN 1 AND 100 END
            OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(doc->'expense_lines') r
                                      WHERE r->>'line_number'=s.line)
            OR coalesce(doc #> '{registration,expense_articles_by_line}','{}'::jsonb) ? s.line
    ) THEN RETURN false; END IF;

    IF (SELECT sum(jsonb_array_length(parts)) FROM jsonb_each(splits) AS s(line,parts))>800 OR EXISTS (
        SELECT 1 FROM jsonb_each(splits) AS s(line,parts)
        CROSS JOIN LATERAL jsonb_array_elements(s.parts) AS part
        WHERE jsonb_typeof(part) IS DISTINCT FROM 'object'
          OR part-ARRAY['amount','article_id','sales_document_id'] <> '{}'::jsonb
          OR jsonb_typeof(part->'amount') IS DISTINCT FROM 'string'
          OR coalesce(part->>'amount','') !~ '^[0-9]{1,18}([.][0-9]{1,2})?$'
          OR (part->>'amount')::numeric<=0
          OR jsonb_typeof(part->'article_id') IS DISTINCT FROM 'number'
          OR coalesce(part->>'article_id','') !~ '^[1-9][0-9]{0,9}$'
          OR (part ? 'sales_document_id' AND (
                jsonb_typeof(part->'sales_document_id') IS DISTINCT FROM 'number'
                OR coalesce(part->>'sales_document_id','') !~ '^[1-9][0-9]{0,9}$'))
    ) THEN RETURN false; END IF;

    RETURN NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements(doc->'expense_lines') r
        WHERE splits ? (r->>'line_number')
          AND CASE WHEN r ? 'inventory_allocation' THEN
                procurement.expense_period_shares(doc,r->>'line_number') >= (r->>'net_amount')::numeric
              ELSE procurement.expense_period_shares(doc,r->>'line_number') <> (r->>'net_amount')::numeric
              END
    );
END $valid$;
"""

BALANCE = """CASE WHEN r.inventory_allocation IS NULL THEN r.net_amount ELSE 0 END"""
ALLOCATION_MATCH = """    IF EXISTS (
        WITH expected AS (
            SELECT s.line,part->>'article_id' AS article,part->>'sales_document_id' AS customer_doc,
                   (part->>'amount')::numeric AS amount
            FROM jsonb_each(coalesce(doc #> '{registration,period_allocations_by_line}','{}'::jsonb)) AS s(line,parts)
            CROSS JOIN LATERAL jsonb_array_elements(s.parts) AS part
        ), actual AS (
            SELECT c.dimensions->>'expense_source_line',c.dimensions->>'expense_article_id',
                   c.dimensions->>'sales_document_id',c.amount_byn
            FROM jsonb_to_recordset(costs) AS c(account text,amount_byn numeric,dimensions jsonb)
            WHERE c.account !~ '^18([.]|$)'
              AND (doc #> '{registration,period_allocations_by_line}') ? (c.dimensions->>'expense_source_line')
        )
        (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
        UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
    ) THEN
        RETURN 'Order and article allocations must match the registered source line';
    END IF;
"""


def _patches():
    primary = "procurement.period_expense_primary_rows_valid(jsonb)"
    source = "procurement.inventory_expense_rows_valid(jsonb)"
    plan = "accounting.itemized_inventory_plan(integer,integer,integer)"
    classify = "accounting.period_expense_rows_issue(integer,jsonb,jsonb,date)"
    validation = "    IF doc->>'expense_scope'='period' AND EXISTS ("
    return (
        (primary, validation,
         "    IF NOT procurement.expense_period_shares_valid(doc) THEN RETURN false; END IF;\n" + validation),
        (source, "s.total IS DISTINCT FROM (r.line->>'net_amount')::numeric",
         """s.total IS DISTINCT FROM (r.line->>'net_amount')::numeric
               - procurement.expense_period_shares(doc,r.line->>'line_number')"""),
        (plan, "(r.line->>'net_amount')::numeric*100 AS cents",
         """((r.line->>'net_amount')::numeric
               - procurement.expense_period_shares(s.doc,r.line->>'line_number'))*100 AS cents"""),
        (classify, BALANCE,
         """CASE WHEN r.inventory_allocation IS NULL THEN r.net_amount
                         ELSE procurement.expense_period_shares(doc,r.line_number::text) END"""),
        (classify, "    RETURN NULL;\nEND", ALLOCATION_MATCH + "    RETURN NULL;\nEND"),
    )


def _patch(reverse=False):
    for name, before, after in _patches():
        if reverse:
            before, after = after, before
        op.execute(f"""
            DO $change$
            DECLARE definition text := pg_get_functiondef('{name}'::regprocedure);
            BEGIN
                IF cardinality(string_to_array(definition,$before${before}$before$))<>2 THEN
                    RAISE EXCEPTION 'Unexpected supplier allocation SQL definition';
                END IF;
                EXECUTE replace(definition,$before${before}$before$,$after${after}$after$);
            END $change$;
        """)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(DDL)
        _patch()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""DO $$ BEGIN
        IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'Expense share downgrade requires read committed isolation';
        END IF;
    END $$""")
    op.execute("LOCK TABLE procurement.additional_expense_revision IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM procurement.additional_expense_revision
                   WHERE document #> '{registration,period_allocations_by_line}' IS NOT NULL) THEN
            RAISE EXCEPTION 'Cannot downgrade with registered customer expense shares';
        END IF;
    END $$""")
    _patch(reverse=True)
    op.execute("DROP FUNCTION procurement.expense_period_shares_valid(jsonb), procurement.expense_period_shares(jsonb,text)")
