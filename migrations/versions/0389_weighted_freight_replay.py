"""Revalue receipt-bound weighted shipments for itemized late freight."""

from pathlib import Path

from alembic import op

revision = "0389"
down_revision = "0388"
branch_labels = None
depends_on = None

REPLAY = "accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb)"
SHIPMENT = "accounting.validate_weighted_shipment_costs(integer)"
RETURN = "accounting.verify_split_return_journal(integer)"
REPLAY_ORDER = "        ORDER BY posting_date,token,line_id"
WEIGHTED_ROWS = """        UNION ALL
        SELECT w.anchor_entry_id,w.posting_date,NULL,'weighted_shipment',
            (w.evidence->>'receipt_id')::integer,'weighted_average',NULL,NULL,'',w.evidence,
            NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL FROM weighted w
"""
LEDGER_SELECT = "        )\n        SELECT l.token,l.posting_date,l.line_id,CASE"
WEIGHTED_CTE = """        ), weighted AS MATERIALIZED (
            SELECT * FROM accounting.weighted_physical_expense_groups(org,inventory_code,site,product,cutoff,before_entry)
            WHERE method='weighted_average'
"""
PHYSICAL_FILTER = "AND NOT EXISTS (SELECT 1 FROM physical p WHERE p.line_id=l.line_id)"
WEIGHTED_FILTER = """
          AND NOT EXISTS (
              SELECT 1 FROM weighted w CROSS JOIN LATERAL jsonb_array_elements(w.evidence->'credits') credit
              WHERE credit->'entry_id'=to_jsonb(l.token) AND credit->'line_id'=to_jsonb(l.line_id)
          )"""
VALUE_EVENT = "        ELSIF ev.kind='value' THEN"
WEIGHTED_EVENT = """        ELSIF ev.kind='weighted_shipment' THEN
            weighted_projection := accounting.project_weighted_freight_shipment(layers,ev.portions);
            layers := weighted_projection->'layers';
            destinations := destinations||(weighted_projection->'destinations');
"""
POOL_DECLARATION = "    before_total numeric; after_total numeric; pool_qty numeric;"
STOCK_ONLY = "      AND l.quantity IS NOT NULL;\n    IF pool_quantity"
WITH_VERIFIED_VALUE = """      AND (l.quantity IS NOT NULL OR accounting.verified_weighted_freight_value(r.organization_id,e.id,l.id));
    IF pool_quantity"""
RETURN_HISTORY = "         AND NOT (\n           e.operation='customer_return'"
FREIGHT_HISTORY = "         AND NOT accounting.verified_weighted_freight_value(r.organization_id,e.id,l.id)\n"
RETURN_SPLIT = "  IF NOT r.snapshot::jsonb ? 'split_cogs' THEN"
WEIGHTED_RETURN = """  IF EXISTS (
    SELECT 1 FROM accounting.late_pool_package package
    JOIN accounting.entry posted ON posted.id=package.late_entry_id AND posted.organization_id=r.organization_id
    CROSS JOIN LATERAL jsonb_array_elements(package.calculation::jsonb->'destinations') destination
    WHERE package.organization_id=r.organization_id AND posted.id<r.anchor_entry_id
      AND posted.posting_date<=r.posting_date AND destination->>'kind'='weighted_shipment'
      AND destination->'identity'=to_jsonb(r.shipment_receipt_id) AND (destination->>'delta_byn')::numeric<>0
  ) THEN RAISE EXCEPTION 'Weighted shipment return requires verified late freight allocation'; END IF;
"""


def _edit(function, pairs):
    changes = "\n".join(f"""
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected weighted freight definition: {function}';
        END IF;
        body := replace(body,$old${old}$old$,$new${new}$new$);
    """ for old, new in pairs)
    op.execute(f"""
        DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
        BEGIN
          {changes}
          EXECUTE body;
        END $patch$;
    """)


def _patch(*, reverse=False):
    replay_changes = (
        (POOL_DECLARATION, POOL_DECLARATION + " weighted_projection jsonb;"),
        (LEDGER_SELECT, WEIGHTED_CTE + LEDGER_SELECT),
        (PHYSICAL_FILTER, PHYSICAL_FILTER + WEIGHTED_FILTER),
        (REPLAY_ORDER, WEIGHTED_ROWS + REPLAY_ORDER),
        (VALUE_EVENT, WEIGHTED_EVENT + VALUE_EVENT),
    )
    shipment_changes = ((RETURN_HISTORY, FREIGHT_HISTORY + RETURN_HISTORY), (STOCK_ONLY, WITH_VERIFIED_VALUE))
    return_changes = ((RETURN_SPLIT, WEIGHTED_RETURN + RETURN_SPLIT),)
    for function, pairs in ((REPLAY, replay_changes), (SHIPMENT, shipment_changes), (RETURN, return_changes)):
        _edit(function, tuple((new, old) for old, new in reversed(pairs)) if reverse else pairs)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        _patch()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        DO $isolation$ BEGIN
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Weighted freight downgrade requires read committed isolation';
          END IF;
        END $isolation$;
        LOCK TABLE accounting.late_pool_package, accounting.shipment_accounting_receipt IN SHARE MODE;
        DO $guard$ BEGIN
          IF EXISTS (SELECT 1 FROM accounting.late_pool_package p
            WHERE p.calculation::jsonb @? '$.pools[*].movements[*] ? (@.kind == "weighted_shipment")')
          OR EXISTS (
            SELECT 1 FROM accounting.shipment_accounting_receipt r
            CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'costs') c
            JOIN accounting.entry e ON e.organization_id=r.organization_id AND e.id<r.anchor_entry_id
                AND e.operation='inventory_late_cost' AND e.rule_version='late-cost-pool-v3'
            JOIN accounting.line l ON l.entry_id=e.id AND l.account_code=c->>'account'
                AND l.dimensions->>'warehouse'=c#>>'{inventory_dimensions,warehouse}'
                AND l.dimensions->>'sku'=c#>>'{inventory_dimensions,sku}' AND l.quantity IS NULL
            WHERE c->>'method'='weighted_average'
          ) THEN RAISE EXCEPTION 'Cannot downgrade posted weighted freight history'; END IF;
        END $guard$;
    """)
    _patch(reverse=True)
    op.execute("""
        DROP FUNCTION accounting.verified_weighted_freight_value(integer,integer,integer);
        DROP FUNCTION accounting.project_weighted_freight_shipment(jsonb,jsonb);
        DROP FUNCTION accounting.weighted_physical_expense_groups(integer,text,text,text,date,integer);
    """)
