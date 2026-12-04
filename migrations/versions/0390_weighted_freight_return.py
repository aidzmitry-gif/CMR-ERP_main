"""Verify return costs after freight on receipt-bound weighted shipments."""

from pathlib import Path

from alembic import op

revision = "0390"
down_revision = "0389"
branch_labels = None
depends_on = None

JOURNAL = "accounting.verify_split_return_journal(integer)"
GROUPS = "accounting.shipment_return_split_groups(integer,integer,text,text,jsonb,date,integer)"
SOURCES = "integer,integer,text,text,jsonb,date,integer"
RETURN_SPLIT = "  IF NOT r.snapshot::jsonb ? 'split_cogs' THEN"
HOLD = """  IF EXISTS (
    SELECT 1 FROM accounting.late_pool_package package
    JOIN accounting.entry posted ON posted.id=package.late_entry_id AND posted.organization_id=r.organization_id
    CROSS JOIN LATERAL jsonb_array_elements(package.calculation::jsonb->'destinations') destination
    WHERE package.organization_id=r.organization_id AND posted.id<r.anchor_entry_id
      AND posted.posting_date<=r.posting_date AND destination->>'kind'='weighted_shipment'
      AND destination->'identity'=to_jsonb(r.shipment_receipt_id) AND (destination->>'delta_byn')::numeric<>0
  ) THEN RAISE EXCEPTION 'Weighted shipment return requires verified late freight allocation'; END IF;
"""
FIFO_SCOPE = "AND c.value->'inventory_dimensions'->>'sku'=returned.sku_code AND c.value->>'method'='fifo';"
VALUED_SCOPE = FIFO_SCOPE.replace("c.value->>'method'='fifo'", "c.value->>'method' IN ('fifo','weighted_average')")
FIFO_GROUPS = "  IF cost->>'method' IS DISTINCT FROM 'fifo' THEN RETURN NULL; END IF;"
WEIGHTED_GROUPS = """  IF cost->>'method'='weighted_average' THEN
    RETURN accounting.weighted_freight_return_groups(org,shipment_id,line_source,inventory_code,
      inventory_dimensions,cutoff,before_entry);
  END IF;
"""


def _edit(function, old, new, *, matches=1):
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${old}$old$))<>{matches + 1} THEN
          RAISE EXCEPTION 'Unexpected weighted freight return verifier: {function}';
        END IF;
        EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    op.execute("""
      CREATE FUNCTION accounting.weighted_freight_return_groups(
        org integer, shipment_id integer, line_source text, inventory_code text,
        inventory_dimensions jsonb, cutoff date, before_entry integer
      ) RETURNS jsonb LANGUAGE plpgsql AS $groups$
      DECLARE sources jsonb; source_count integer; output jsonb; valid boolean;
      BEGIN
        sources := accounting.weighted_freight_return_sources(org,shipment_id,line_source,inventory_code,
          inventory_dimensions,cutoff,before_entry);
        source_count := jsonb_array_length(sources);
        IF source_count=0 THEN RETURN NULL; END IF;
        WITH parts AS (
          SELECT part.value->>'account' AS account,part.value->'dimensions' AS dimensions,
            expense.position AS expense_no,part.position AS part_no,
            (part.value->>'quantity')::numeric AS quantity,(part.value->>'original_byn')::numeric*100 AS original,
            (part.value->>'delta_byn')::numeric*100 AS delta
          FROM jsonb_array_elements(sources) WITH ORDINALITY expense(value,position)
          CROSS JOIN LATERAL jsonb_array_elements(expense.value->'parts') WITH ORDINALITY part(value,position)
        ), totals AS (
          SELECT account,dimensions,min(part_no) FILTER (WHERE expense_no=1) AS position,
            min(quantity) AS quantity,min(original) AS original,min(original)+sum(delta) AS adjusted,
            count(*)=source_count AND count(DISTINCT expense_no)=source_count AND count(DISTINCT part_no)=1
              AND min(quantity)=max(quantity) AND min(original)=max(original) AS same_basis
          FROM parts GROUP BY account,dimensions
        )
        SELECT bool_and(same_basis AND adjusted>=0 AND original>=0
                        AND adjusted=trunc(adjusted) AND original=trunc(original)),
          jsonb_build_object('full_quantity',sum(quantity)::text,'groups',jsonb_agg(
            jsonb_build_object('account',account,'dimensions',dimensions,'original_cents',trunc(original)::text,
              'adjusted_cents',trunc(adjusted)::text) ORDER BY position))
        INTO valid,output FROM totals;
        IF valid IS NOT TRUE THEN
          RAISE EXCEPTION 'Weighted freight returns require one consistent analytical cost basis';
        END IF;
        RETURN output;
      END
      $groups$;
    """)
    _edit(GROUPS, FIFO_GROUPS, WEIGHTED_GROUPS + FIFO_GROUPS)
    _edit(JOURNAL, HOLD + RETURN_SPLIT, RETURN_SPLIT)
    _edit(JOURNAL, FIFO_SCOPE, VALUED_SCOPE, matches=2)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $isolation$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Weighted freight return downgrade requires read committed isolation';
        END IF;
      END $isolation$;
      LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.shipment_return_accounting_receipt r
          JOIN accounting.shipment_accounting_receipt s ON s.id=r.shipment_receipt_id
          WHERE r.snapshot::jsonb ? 'split_cogs'
            AND s.snapshot::jsonb @? '$.costs[*] ? (@.method == "weighted_average")'
        ) THEN RAISE EXCEPTION 'Cannot downgrade posted weighted freight return history'; END IF;
      END $guard$;
    """)
    _edit(JOURNAL, VALUED_SCOPE, FIFO_SCOPE, matches=2)
    _edit(JOURNAL, RETURN_SPLIT, HOLD + RETURN_SPLIT)
    _edit(GROUPS, WEIGHTED_GROUPS + FIFO_GROUPS, FIFO_GROUPS)
    op.execute(f"DROP FUNCTION accounting.weighted_freight_return_groups({SOURCES})")
    op.execute(f"DROP FUNCTION accounting.weighted_freight_return_sources({SOURCES})")
