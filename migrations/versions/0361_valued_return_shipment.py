"""Issue valued return lots with the existing WMS/ledger shipment transaction."""

from pathlib import Path

from alembic import op

revision = "0361"
down_revision = "0360"
branch_labels = None
depends_on = None

COST = "accounting.quantity_return_shipment_cost(integer,integer,integer,numeric,integer)"
BUCKET = "accounting.validate_quantity_return_shipment_bucket(integer,jsonb,numeric,numeric,text)"
SHIPMENT = "accounting.validate_shipment_costs(integer)"
REPORT_SOURCE = "accounting.read_quantity_return_reporting_source(integer,integer,date,integer)"
REPORT = "accounting.quantity_inventory_report_events(integer,date,text,text,text)"
POOL = "accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb)"

SOURCE = "    origin := accounting.read_quantity_return_fifo_source(target_org,target_admission_line,a.operation_date,before_token);"
FUTURE_VALUE = """    IF EXISTS (
        SELECT 1 FROM accounting.return_freight_value_link v
        JOIN accounting.late_pool_package freight_package
          ON freight_package.id=v.package_id AND freight_package.organization_id=target_org
        JOIN accounting.entry e ON e.id=freight_package.late_entry_id AND e.organization_id=freight_package.organization_id
        WHERE v.admission_line_id=target_admission_line AND e.posting_date>a.operation_date
          AND (before_token IS NULL OR e.id<before_token)
    ) THEN RETURN NULL; END IF;
"""
FALLBACK = """
    IF origin IS NULL THEN
        RETURN accounting.valued_return_shipment_cost(target_org,target_act,target_admission_line,requested_qty,before_token);
    END IF;"""
ZERO_COST = "       OR mapped_cost IS DISTINCT FROM 0"
VALUE_COST = "       OR mapped_cost IS DISTINCT FROM (expected->>'issue_cost_byn')::numeric"
ZERO_MAPPING = "WHERE mapped.quantity IS DISTINCT FROM s.quantity OR mapped.all_zero IS DISTINCT FROM true"
VALUE_MAPPING = """WHERE mapped.quantity IS DISTINCT FROM s.quantity
           OR (mapped_cost=0 AND mapped.all_zero IS DISTINCT FROM true)"""
END_MAPPING = "    ) THEN RAISE EXCEPTION 'Return shipment mapping differs from its exact WMS slices'; END IF;"
CHECK_VALUE_MAPPING = """
    IF origin ? 'freight_value_line_id' THEN
        PERFORM accounting.verify_valued_return_mapping(receipt_key,origin,issued_qty,mapped_cost);
    END IF;"""
CONTINUE = """        r.id, cost, bucket.quantity, bucket.mapped_cost, policy.inventory_method
      );
      CONTINUE;"""
EXPECT_CREDIT = """        r.id, cost, bucket.quantity, bucket.mapped_cost, policy.inventory_method
      );
      IF bucket.mapped_cost>0 THEN
        expected:=expected||jsonb_build_array(jsonb_build_object('account',bucket.account,
          'side','credit','amount',bucket.mapped_cost,'quantity',bucket.quantity,'dimensions',cost->'inventory_dimensions'));
      END IF;
      CONTINUE;"""
REPORT_LOT = "          AND l.dimensions->>'lot'=basis.lot"
REPORT_ALLOW_CREDIT = """
          AND NOT EXISTS (SELECT 1 FROM accounting.valued_return_credit_lines(target_org,basis.admission_line_id) c
                          WHERE c.entry_id=e.id AND c.line_id=l.id)"""
REPORT_HISTORY = "        WHERE h.posting_date<=through_date"
REPORT_SKIP_CREDIT = """
          AND NOT EXISTS (SELECT 1 FROM accounting.valued_return_credit_lines(org,a.id) c
                          WHERE c.anchor_entry_id=h.entry_id)"""
POOL_FILTER = "              AND NOT EXISTS (SELECT 1 FROM accounting.return_freight_value_link t WHERE t.value_line_id=l.id)"
POOL_SKIP_CREDIT = """
              AND NOT EXISTS (SELECT 1 FROM accounting.valued_return_credit_lines(org,NULL) c WHERE c.line_id=l.id)"""


def _patch(*, reverse=False):
    for function, edits in (
        (COST, [(SOURCE, FUTURE_VALUE + SOURCE + FALLBACK)]),
        (BUCKET, [(ZERO_COST, VALUE_COST), (ZERO_MAPPING, VALUE_MAPPING), (END_MAPPING, END_MAPPING + CHECK_VALUE_MAPPING)]),
        (SHIPMENT, [(CONTINUE, EXPECT_CREDIT)]),
        (REPORT_SOURCE, [(REPORT_LOT, REPORT_LOT + REPORT_ALLOW_CREDIT)]),
        (REPORT, [(REPORT_HISTORY, REPORT_HISTORY + REPORT_SKIP_CREDIT)]),
        (POOL, [(POOL_FILTER, POOL_FILTER + POOL_SKIP_CREDIT)]),
    ):
        if reverse:
            edits = [(new, old) for old, new in reversed(edits)]
        changes = "\n".join(f"""
          IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
              RAISE EXCEPTION 'Unexpected valued return anchor in {function}';
          END IF;
          body := replace(body,$old${old}$old$,$new${new}$new$);
        """ for old, new in edits)
        op.execute(f"""
          DO $edit$
          DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
          BEGIN
            {changes}
            EXECUTE body;
          END $edit$;
        """)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        _patch()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.shipment_accounting_receipt IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM accounting.shipment_accounting_receipt r
                     CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'costs') c
                     WHERE (c->'return_quantity_origin') ? 'freight_value_line_id')
          THEN RAISE EXCEPTION 'Cannot downgrade with valued return shipments'; END IF;
        END $$;
    """)
    _patch(reverse=True)
    op.execute("""
        DROP FUNCTION accounting.verify_valued_return_mapping(integer,jsonb,numeric,numeric);
        DROP FUNCTION accounting.valued_return_shipment_cost(integer,integer,integer,numeric,integer);
        DROP FUNCTION accounting.read_valued_return_source(integer,integer,date,integer);
        DROP FUNCTION accounting.valued_return_credit_lines(integer,integer);
    """)
