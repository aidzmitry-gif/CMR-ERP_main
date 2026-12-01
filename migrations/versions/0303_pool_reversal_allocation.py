"""Recalculate FIFO reversal amounts from the immutable ledger in PostgreSQL."""

from pathlib import Path

from alembic import op

revision = "0303"
down_revision = "0302"
branch_labels = None
depends_on = None

REPLAY = "accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb)"
DETAIL = "accounting.fifo_reversal_destinations(integer,date,integer,text,text,text,text,jsonb,integer)"
VERIFY = "accounting.verify_pool_expense_reversal(integer)"
STRUCTURE = "accounting.verify_pool_expense_reversal_structure(integer)"
CHECK_AT = "  IF jsonb_array_length(expected) IS DISTINCT FROM jsonb_array_length(r.basis->'lines') THEN"
CHECK = (
    "  PERFORM accounting.verify_fifo_reversal_amounts(r.organization_id,p.id,e.posting_date,target,r.basis->'lines');\n"
    + CHECK_AT
)

REPLAY_PARTS = (
    ("accounting.itemized_pool_destinations(", "accounting.fifo_reversal_destinations("),
    ("origin_shares jsonb)", "origin_shares jsonb, omitted_entry integer)"),
    (
        "l.category,l.cash,v.acquisition_line_id,v.acquisition_entry_id,",
        """l.category,l.cash,coalesce(v.acquisition_line_id,prior.source_line_id) AS acquisition_line_id,
                   coalesce(v.acquisition_entry_id,prior.source_entry_id) AS acquisition_entry_id,""",
    ),
    (
        "CASE WHEN l.quantity IS NOT NULL THEN true",
        "CASE WHEN l.quantity IS NOT NULL OR prior.source_line_id IS NOT NULL THEN true",
    ),
    (
        "LEFT JOIN accounting.late_pool_inventory_value_link v ON v.value_line_id=l.id",
        """LEFT JOIN accounting.late_pool_inventory_value_link v ON v.value_line_id=l.id
            LEFT JOIN LATERAL (
              SELECT (j.item->>'source_line_id')::integer AS source_line_id,
                     (j.item->>'source_entry_id')::integer AS source_entry_id
              FROM accounting.pool_expense_reversal r
              CROSS JOIN LATERAL jsonb_array_elements(r.basis->'lines') WITH ORDINALITY j(item,ord)
              WHERE e.operation='pool_expense_reversal' AND r.entry_id=e.id AND r.organization_id=org
                AND j.item->>'kind'='inventory' AND l.side='credit' AND l.quantity IS NULL
                AND j.ord=(SELECT count(*) FROM accounting.line prior_line
                           WHERE prior_line.entry_id=e.id AND prior_line.id<=l.id)
            ) prior ON true""",
    ),
    (
        "'after',(layer->>'after')::numeric+extra_cents));",
        "'after',(layer->>'after')::numeric+CASE WHEN ev.token=omitted_entry THEN 0 ELSE extra_cents END));",
    ),
    (
        "                    new_take := new_take+extra_cents;",
        """                    new_take := new_take+extra_cents;
                    IF extra_cents<>portion.book THEN
                        destinations := destinations||jsonb_build_object('kind',ev.kind,'identity',ev.identity,
                            'account',ev.destination_account,'dimensions',ev.dimensions,
                            'source_entry_id',portion.entry,'source_line_id',portion.line,
                            'shipment_credit_line_id',ev.line_id,
                            'delta_byn',(0.01*(extra_cents-portion.book))::numeric(20,2)::text);
                    END IF;""",
    ),
    (
        """        delta := new_take-stable_take;
            destinations := destinations||jsonb_build_object(""",
        """        delta := new_take-stable_take;
            IF method<>'fifo' THEN
            destinations := destinations||jsonb_build_object(""",
    ),
    (
        "'delta_byn',(delta*0.01)::numeric(20,2)::text);",
        "'delta_byn',(delta*0.01)::numeric(20,2)::text); END IF;",
    ),
)


def _patch(function, pairs, *, copy=False):
    changes = "\n".join(f"""
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected FIFO reversal replay definition for {function}';
        END IF;
        body := replace(body,$old${old}$old$,$new${new}$new$);
    """ for old, new in pairs)
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        {changes}
        {"body := replace(body,'CREATE OR REPLACE FUNCTION','CREATE FUNCTION');" if copy else ""}
        EXECUTE body;
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    _patch(REPLAY, REPLAY_PARTS, copy=True)
    _patch(VERIFY, [("accounting.verify_pool_expense_reversal(", "accounting.verify_pool_expense_reversal_structure(")],
           copy=True)
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _patch(VERIFY, [(CHECK_AT, CHECK)])


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    _patch(VERIFY, [(CHECK, CHECK_AT)])
    op.execute(f"""
      DROP FUNCTION accounting.verify_fifo_reversal_amounts(integer,integer,date,integer,jsonb);
      DROP FUNCTION accounting.compare_fifo_reversal_amounts(integer,integer,date,integer,jsonb);
      DROP FUNCTION accounting.fifo_reversal_return_shares(integer,integer,integer,date,integer,jsonb);
      DROP FUNCTION {STRUCTURE};
      DROP FUNCTION {DETAIL};
    """)
