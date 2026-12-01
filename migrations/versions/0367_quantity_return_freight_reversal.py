"""Undo the first value-only freight on an admitted quantity return."""

from pathlib import Path

from alembic import op

revision = "0367"
down_revision = "0366"
branch_labels = None
depends_on = None

SUPPORTED = "accounting.monetary_freight_reversal_supported(jsonb)"
BASIS = "accounting.monetary_freight_reversal_lines(integer,integer,date,integer)"
STRICT = "accounting.read_quantity_return_fifo_source(integer,integer,date,integer)"
REPORT = "accounting.read_quantity_return_reporting_source(integer,integer,date,integer)"
VALUED = "accounting.read_valued_return_source(integer,integer,date,integer)"
COST = "accounting.quantity_return_shipment_cost(integer,integer,integer,numeric,integer)"
POOL = "accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb)"
RETURN = "accounting.verify_quantity_return_package(integer)"

TYPED_MARKER = "SELECT calculation @? '$.destinations[*].monetary_admission_line_id'"
VIRTUAL_MARKER = """SELECT (calculation @? '$.destinations[*].monetary_admission_line_id'
          OR calculation @? '$.destinations[*] ? (@.kind == "return_inventory")')"""
KINDS = "NOT IN ('inventory','shipment_split','entry')"
STOCK_HEAD = "  FOR destination IN SELECT value FROM jsonb_array_elements(p.calculation->'destinations')"
VIRTUAL_STOCK = STOCK_HEAD + """
                     WHERE value->>'kind'='return_inventory'
  LOOP
    PERFORM accounting.assert_quantity_return_freight_stock(org,p.id,expense.id,destination,cutoff,before_entry);
  END LOOP;
""" + STOCK_HEAD
INVENTORY_KIND = "'kind',CASE WHEN link.value_line_id IS NOT NULL THEN 'inventory'"
VIRTUAL_KIND = """'kind',CASE WHEN typed.value_line_id IS NOT NULL THEN 'return_inventory'
                  WHEN link.value_line_id IS NOT NULL THEN 'inventory'"""
LINE_END = "'amount_byn',l.amount::numeric(20,2)::text\n  ) ORDER BY l.id)"
VIRTUAL_LINE = """'amount_byn',l.amount::numeric(20,2)::text
  ) || CASE WHEN typed.value_line_id IS NOT NULL THEN jsonb_build_object('admission_line_id',typed.admission_line_id)
       ELSE '{}'::jsonb END ORDER BY l.id)"""
LINK_END = "  LEFT JOIN accounting.late_pool_inventory_value_link link ON link.package_id=p.id AND link.value_line_id=l.id"
TYPED_LINK = LINK_END + """
  LEFT JOIN accounting.return_freight_value_link typed ON typed.package_id=p.id AND typed.value_line_id=l.id"""

LOT = "          AND l.dimensions->>'lot'=basis.lot"
SCOPED_REVERSAL = """SELECT 1 FROM accounting.quantity_return_freight_reversal_evidence undo
            WHERE undo.organization_id=target_org AND undo.admission_line_id=basis.admission_line_id
              AND undo.reversal_date<=as_of_date AND (before_token IS NULL OR undo.reversal_entry_id<before_token)"""
ZERO_LOT = LOT + f"""
          AND NOT EXISTS (
            {SCOPED_REVERSAL}
              AND l.id IN (undo.value_line_id,undo.reversal_line_id)
          )"""
REPORT_LOT = LOT + f"""
          AND NOT EXISTS (
            {SCOPED_REVERSAL}
              AND l.id=undo.reversal_line_id
          )"""
ACTIVE_COUNT = """      AND 1=(SELECT count(*) FROM accounting.return_freight_value_link x WHERE x.admission_line_id=admission);"""
ACTIVE_LINE = """      AND l.id=(SELECT min(active.value_line_id)
                FROM accounting.active_quantity_return_freight(org,admission,on_date,before_token) active
                HAVING count(*)=1);"""
COST_SOURCE = "    origin := accounting.read_quantity_return_fifo_source(target_org,target_admission_line,a.operation_date,before_token);"
FUTURE_REVERSAL = """    IF EXISTS (
        SELECT 1 FROM accounting.quantity_return_freight_reversal_evidence undo
        WHERE undo.organization_id=target_org AND undo.admission_line_id=target_admission_line
          AND undo.reversal_date>a.operation_date AND (before_token IS NULL OR undo.reversal_entry_id<before_token)
    ) THEN RETURN NULL; END IF;
""" + COST_SOURCE
POOL_FILTER = "              AND NOT EXISTS (SELECT 1 FROM accounting.return_freight_value_link t WHERE t.value_line_id=l.id)"
EXCLUDE_CREDIT = POOL_FILTER + """
              AND NOT EXISTS (SELECT 1 FROM accounting.quantity_return_freight_reversal_evidence undo
                              WHERE undo.organization_id=org AND undo.reversal_line_id=l.id)"""
RETURN_GUARD = """        AND d->'inventory_dimensions'=proof->'inventory_dimensions'
    ) THEN RAISE EXCEPTION 'Quantity return still carries an active routed freight expense'; END IF;"""
ACTIVE_RETURN_GUARD = """        AND d->'inventory_dimensions'=proof->'inventory_dimensions'
        AND NOT EXISTS (
          SELECT 1 FROM accounting.pool_expense_reversal r
          JOIN accounting.entry undo ON undo.id=r.entry_id AND undo.organization_id=header.organization_id
          WHERE r.organization_id=header.organization_id AND r.original_entry_id=e.id
            AND undo.id<header.anchor_entry_id AND undo.posting_date<=header.posting_date
        )
    ) THEN RAISE EXCEPTION 'Quantity return still carries an active routed freight expense'; END IF;"""


def _patch(*, reverse=False):
    edits = (
        (SUPPORTED, [(TYPED_MARKER, VIRTUAL_MARKER), (KINDS, "NOT IN ('inventory','shipment_split','entry','return_inventory')")]),
        (BASIS, [(STOCK_HEAD, VIRTUAL_STOCK), (INVENTORY_KIND, VIRTUAL_KIND), (LINE_END, VIRTUAL_LINE), (LINK_END, TYPED_LINK)]),
        (STRICT, [(LOT, ZERO_LOT)]), (REPORT, [(LOT, REPORT_LOT)]), (VALUED, [(ACTIVE_COUNT, ACTIVE_LINE)]),
        (COST, [(COST_SOURCE, FUTURE_REVERSAL)]), (POOL, [(POOL_FILTER, EXCLUDE_CREDIT)]),
        (RETURN, [(RETURN_GUARD, ACTIVE_RETURN_GUARD)]),
    )
    for function, pairs in edits:
        if reverse:
            pairs = [(new, old) for old, new in reversed(pairs)]
        changes = "\n".join(f"""
            IF cardinality(string_to_array(definition,$old${old}$old$))<>2 THEN
              RAISE EXCEPTION 'Unexpected quantity return reversal anchor in {function}';
            END IF;
            definition := replace(definition,$old${old}$old$,$new${new}$new$);
        """ for old, new in pairs)
        op.execute(f"""
          DO $patch$
          DECLARE definition text := pg_get_functiondef('{function}'::regprocedure);
          BEGIN
            {changes}
            EXECUTE definition;
          END $patch$;
        """)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        _patch()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $guard$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Quantity return reversal downgrade requires read committed isolation';
        END IF;
      END $guard$;
      LOCK TABLE accounting.pool_expense_reversal IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.quantity_return_freight_reversal_evidence)
        THEN RAISE EXCEPTION 'Cannot downgrade with quantity return freight reversals'; END IF;
      END $guard$;
    """)
    _patch(reverse=True)
    op.execute("DROP FUNCTION accounting.assert_quantity_return_freight_stock(integer,integer,integer,jsonb,date,integer)")
    op.execute("DROP FUNCTION accounting.active_quantity_return_freight(integer,integer,date,integer)")
    op.execute("DROP VIEW accounting.quantity_return_freight_reversal_evidence")
