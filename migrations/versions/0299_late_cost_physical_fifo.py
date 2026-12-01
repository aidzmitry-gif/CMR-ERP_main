"""Replay verified physical FIFO sales when registering late inventory charges."""
from alembic import op

revision = "0299"
down_revision = "0298"
branch_labels = None
depends_on = None

FUNCTION = "accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb)"
LEDGER_SELECT = "        )\n        SELECT l.token,l.posting_date,l.line_id,CASE"
PHYSICAL = """        ), physical AS MATERIALIZED (
            SELECT c.token,c.posting_date,c.line_id,c.dimensions->>'lot' AS lot,
                   d.account_code,d.dimensions::jsonb,o.destinations,
                   jsonb_build_array(jsonb_build_object('line',o.origin_line,'entry',o.origin_entry,
                       'qty',c.quantity,'book',c.amount*100)) AS portions
            FROM accounting.physical_fifo_expense_origins(org, ARRAY(
                SELECT DISTINCT l.token FROM ledger l JOIN accounting.entry e ON e.id=l.token
                WHERE l.side='credit' AND l.quantity>0 AND e.source LIKE 'wms:physical-shipment:%'
            )) o
            JOIN ledger c ON c.token=o.credit_entry AND c.line_id=o.credit_line
            CROSS JOIN LATERAL (SELECT * FROM accounting.line debit WHERE debit.entry_id=c.token
                AND debit.id<c.line_id ORDER BY debit.id DESC LIMIT 1) d
            WHERE d.side='debit' AND d.category='expense' AND d.quantity IS NULL AND d.currency='BYN'
                AND d.account_code ~ '^90[.]4([.]|$)' AND d.amount=c.amount
"""
RAW_CREDIT = "OR NOT EXISTS (SELECT 1 FROM dispositions d WHERE d.kind='entry' AND d.token=l.token)"
ORDER = "        ORDER BY posting_date,token,line_id"
PHYSICAL_ROWS = """        UNION ALL
        SELECT p.token,p.posting_date,p.line_id,CASE WHEN p.destinations=1 THEN 'entry' ELSE 'split' END,
               p.token,'fifo',p.account_code,p.dimensions,
               p.lot,p.portions,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL FROM physical p
"""


def _patch(reverse=False):
    for old, new in (
        (LEDGER_SELECT, PHYSICAL + LEDGER_SELECT),
        (RAW_CREDIT, RAW_CREDIT + "\n          AND NOT EXISTS (SELECT 1 FROM physical p WHERE p.line_id=l.line_id)"),
        (ORDER, PHYSICAL_ROWS + ORDER),
        ("IF accounting.round_itemized_cost(source_cents,portion.qty,available)<>portion.book THEN",
         """IF ev.kind='split' THEN
                        IF source_cents<>extra_cents OR portion.book>source_cents
                           OR (portion.qty=available AND portion.book<>source_cents) THEN
                            RAISE EXCEPTION 'Требуется расчёт по всем строкам себестоимости одной выдачи партии';
                        END IF;
                    ELSIF accounting.round_itemized_cost(source_cents,portion.qty,available)<>portion.book THEN"""),
        ("extra_cents := accounting.round_itemized_cost(extra_cents,portion.qty,available);",
         """extra_cents := CASE WHEN ev.kind='split' THEN portion.book
                          ELSE accounting.round_itemized_cost(extra_cents,portion.qty,available) END;"""),
        ("jsonb_build_object('kind',ev.kind,'identity',ev.identity",
         "jsonb_build_object('kind',CASE WHEN ev.kind='split' THEN 'entry' ELSE ev.kind END,'identity',ev.identity"),
    ):
        if reverse:
            old, new = new, old
        op.execute(f"""
            DO $change$
            DECLARE definition text := pg_get_functiondef('{FUNCTION}'::regprocedure);
            BEGIN
              IF cardinality(string_to_array(definition,$old${old}$old$)) <> 2 THEN
                RAISE EXCEPTION 'Unexpected itemized expense replay definition';
              END IF;
              EXECUTE replace(definition,$old${old}$old$,$new${new}$new$);
            END $change$
        """)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("""CREATE FUNCTION accounting.physical_fifo_expense_origins(org integer, entries integer[])
        RETURNS TABLE(credit_entry integer,credit_line integer,origin_entry integer,origin_line integer,destinations bigint)
        LANGUAGE sql STABLE AS $origins$
          SELECT o.*, (
            SELECT count(DISTINCT (m->>'expense_account',m->'expense_dimensions'))
            FROM jsonb_array_elements(r.snapshot::jsonb->'mapping') m
            JOIN jsonb_array_elements(r.snapshot::jsonb#>'{act,snapshot,lines}') a ON a->>'source'=m->>'line_source'
            WHERE m->>'account'=l.account_code AND m->>'lot'=l.dimensions->>'lot'
              AND a->>'sku_code'=l.dimensions->>'sku' AND a->>'warehouse'=l.dimensions->>'warehouse'
          ) FROM accounting.physical_fifo_origins(org,entries) o
          JOIN accounting.line l ON l.id=o.credit_line AND l.entry_id=o.credit_entry
          JOIN accounting.entry e ON e.id=o.credit_entry
          JOIN accounting.shipment_accounting_receipt r ON r.organization_id=org AND r.source=split_part(e.source,':part:',1)
        $origins$""")
        _patch()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""DO $$ BEGIN
      IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Physical late expense downgrade requires read committed isolation';
      END IF;
    END $$""")
    op.execute("LOCK TABLE accounting.late_pool_package IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM accounting.late_pool_package p
        CROSS JOIN LATERAL jsonb_array_elements(p.calculation::jsonb->'pools') pool
        CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') movement
        WHERE movement ? 'shipment_credit_line_id')
      THEN RAISE EXCEPTION 'Cannot downgrade with late expenses on physical FIFO sales'; END IF;
    END $$""")
    _patch(reverse=True)
    op.execute("DROP FUNCTION accounting.physical_fifo_expense_origins(integer,integer[])")
