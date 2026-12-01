"""Replay an analytical FIFO split from the acquisition through the whole issue."""

from alembic import op

revision = "0305"
down_revision = "0304"
branch_labels = None
depends_on = None

REPLAY = "accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb)"

DECLARATION = "    before_total numeric; after_total numeric; pool_qty numeric;"
SPLIT_STATE = """
    split_state jsonb := '{}'; split_key text; split_basis jsonb; split_cents numeric;
    split_quantity numeric; split_destinations jsonb;"""

SOURCE = """                       'qty',c.quantity,'book',c.amount*100)) AS portions"""
SPLIT_SOURCE = """                       'qty',c.quantity,'book',c.amount*100,'split_receipt',r.id,
                       'stock_dimensions',c.dimensions)) AS portions"""
LEDGER = """            JOIN ledger c ON c.token=o.credit_entry AND c.line_id=o.credit_line"""
SPLIT_LEDGER = LEDGER + """
            JOIN accounting.entry se ON se.id=c.token
            JOIN accounting.shipment_accounting_receipt r ON r.organization_id=org
                AND r.source=split_part(se.source,':part:',1)"""

EVENT = """        ELSE
            IF ev.valuation_method IS DISTINCT FROM method THEN"""
SPLIT_EVENT = """        ELSE
            IF ev.kind='split' THEN
                IF method IS DISTINCT FROM 'fifo' THEN
                    RAISE EXCEPTION 'Itemized cost history differs from the selected valuation method';
                END IF;
                split_key := jsonb_build_array(ev.portions#>'{0,split_receipt}',
                                               ev.portions#>'{0,stock_dimensions}')::text;
                IF (split_state->>split_key)::boolean THEN CONTINUE; END IF;
            END IF;
            IF ev.kind='split' AND NOT split_state ? split_key THEN
                SELECT (s.ord-1)::integer,s.value INTO STRICT idx,layer
                FROM jsonb_array_elements(layers) WITH ORDINALITY AS s(value,ord)
                WHERE (s.value->>'qty')::numeric>0 AND s.value#>>'{dimensions,lot}'=ev.lot
                ORDER BY s.ord LIMIT 1;
                IF layer->'entry' IS DISTINCT FROM ev.portions#>'{0,entry}'
                   OR layer->'line' IS DISTINCT FROM ev.portions#>'{0,line}'
                   OR layer->'dimensions' IS DISTINCT FROM ev.portions#>'{0,stock_dimensions}' THEN
                    RAISE EXCEPTION 'FIFO split replay differs from the selected acquisition';
                END IF;
                source_cents := (layer->>'before')::numeric;
                extra_cents := (layer->>'after')::numeric;
                SELECT cost INTO STRICT split_basis
                FROM accounting.shipment_accounting_receipt r
                CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'costs') cost
                WHERE r.id=(ev.portions#>>'{0,split_receipt}')::integer AND r.organization_id=org
                  AND cost->>'account'=inventory_code AND cost->'inventory_dimensions'=layer->'dimensions'
                  AND cost->>'method'='fifo' AND cost ? 'physical_fifo_history';
                split_quantity := (split_basis->>'issue_quantity')::numeric;
                available := (layer->>'qty')::numeric;
                IF split_quantity IS NULL OR split_quantity<=0 OR split_quantity>available THEN
                    RAISE EXCEPTION 'FIFO split replay exceeds its available acquisition';
                END IF;
                stable_take := accounting.round_itemized_cost(source_cents,split_quantity,available);
                split_cents := accounting.round_itemized_cost(extra_cents,split_quantity,available);
                split_destinations := accounting.fifo_shipment_split_delta(org,
                    (ev.portions#>>'{0,split_receipt}')::integer,inventory_code,layer->'dimensions',
                    cutoff,before_entry,stable_take,split_cents);
                split_state := jsonb_set(split_state,ARRAY[split_key],to_jsonb(source_cents<>extra_cents));
                IF source_cents<>extra_cents THEN
                    SELECT destinations||coalesce(jsonb_agg(value||jsonb_build_object(
                        'kind','shipment_split','identity',ev.portions#>'{0,split_receipt}')),'[]'::jsonb)
                    INTO destinations FROM jsonb_array_elements(split_destinations);
                    layers := jsonb_set(layers,ARRAY[idx::text],layer||jsonb_build_object(
                        'qty',available-split_quantity,'before',source_cents-stable_take,
                        'after',extra_cents-split_cents));
                    CONTINUE;
                END IF;
            END IF;
            IF ev.valuation_method IS DISTINCT FROM method THEN"""


def _patch(*, reverse=False):
    patches = (
        (DECLARATION, DECLARATION + SPLIT_STATE),
        (SOURCE, SPLIT_SOURCE),
        (LEDGER, SPLIT_LEDGER),
        (EVENT, SPLIT_EVENT),
    )
    if reverse:
        patches = ((new, old) for old, new in reversed(patches))
    changes = "\n".join(f"""
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected FIFO pool replay definition';
        END IF;
        body := replace(body,$old${old}$old$,$new${new}$new$);
    """ for old, new in patches)
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef('{REPLAY}'::regprocedure);
      BEGIN
        {changes}
        EXECUTE body;
      END $patch$
    """)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        _patch()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""DO $$ BEGIN
      IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'FIFO split pool downgrade requires read committed isolation';
      END IF;
    END $$""")
    op.execute("LOCK TABLE accounting.late_pool_package IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM accounting.late_pool_package p
        CROSS JOIN LATERAL jsonb_array_elements(p.calculation::jsonb->'pools') pool
        CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') movement
        WHERE movement->>'kind'='shipment_split') THEN
        RAISE EXCEPTION 'Cannot downgrade with FIFO split pool postings';
      END IF;
    END $$""")
    _patch(reverse=True)
