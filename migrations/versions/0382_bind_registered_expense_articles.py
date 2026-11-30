"""Verify a registered primary row's saved article when the expense is posted."""

from alembic import op

revision = "0382"
down_revision = "0381"
branch_labels = None
depends_on = None

ORDER_SHARE_CHECK = (
    "    IF EXISTS (\n"
    "        WITH expected AS (\n"
    "            SELECT s.line,part->>'article_id' AS article,"
)
ARTICLE_CHECK = """    IF EXISTS (
        SELECT 1
        FROM jsonb_to_recordset(costs) AS c(account text,dimensions jsonb)
        WHERE c.account !~ '^18([.]|$)'
          AND (doc #> '{registration,expense_articles_by_line}') ? (c.dimensions->>'expense_source_line')
          AND (
              c.dimensions->>'expense_article_id' IS DISTINCT FROM
                  (doc #> '{registration,expense_articles_by_line}') ->> (c.dimensions->>'expense_source_line')
              OR c.dimensions ?| ARRAY['sales_document_id','deal_id']
          )
    ) THEN
        RETURN 'Статья расхода и связь с заказом должны соответствовать сохранённой строке акта';
    END IF;
"""


def _change(reverse: bool = False) -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    before, after = ORDER_SHARE_CHECK, ARTICLE_CHECK + ORDER_SHARE_CHECK
    if reverse:
        before, after = after, before
    op.execute(f"""
        DO $change$
        DECLARE definition text := pg_get_functiondef(
            'accounting.period_expense_rows_issue(integer,jsonb,jsonb,date)'::regprocedure
        );
        BEGIN
            IF cardinality(string_to_array(definition,$before${before}$before$)) <> 2 THEN
                RAISE EXCEPTION 'Unexpected registered expense classification SQL definition';
            END IF;
            EXECUTE replace(definition,$before${before}$before$,$after${after}$after$);
        END $change$;
    """)


def upgrade() -> None:
    _change()


def downgrade() -> None:
    _change(reverse=True)
