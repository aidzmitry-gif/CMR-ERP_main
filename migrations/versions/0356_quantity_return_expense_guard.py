"""Reject exact itemized expense allocations whose zero-cost return is already sealed."""

from alembic import op

revision = "0356"
down_revision = "0355"
branch_labels = None
depends_on = None

REPLAY = "accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb)"
START = "BEGIN\n    IF EXISTS (\n        SELECT 1 FROM accounting.inventory_zero_value_disposal_receipt z"
GUARD = """BEGIN
    IF accounting.quantity_return_expense_conflict(org,before_entry,origin_shares) THEN
        RAISE EXCEPTION 'Itemized expense overlaps a registered zero-cost customer return';
    END IF;
    IF EXISTS (
        SELECT 1 FROM accounting.inventory_zero_value_disposal_receipt z"""


def _patch(old, new):
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef('{REPLAY}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected itemized inventory replay';
        END IF;
        EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    # A backdated expense cannot invalidate a different receipt already sealed
    # at registration. Historical expense replay still sees its original cutoff.
    op.execute("""
      CREATE FUNCTION accounting.quantity_return_expense_conflict(org integer, before_entry integer, shares jsonb)
      RETURNS boolean LANGUAGE sql STABLE AS $check$
        SELECT EXISTS (
          SELECT 1
          FROM accounting.shipment_return_accounting_receipt r
          JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=r.id
            AND l.accounting_entry_id=r.anchor_entry_id AND l.accounting_line_id IS NULL
          CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'quantity_origins') claim
          JOIN jsonb_array_elements(shares) s
            ON s->>'source_entry_id'=claim#>>'{origin,entry_id}'
            AND s->>'source_line_id'=claim#>>'{origin,line_id}'
          WHERE r.organization_id=org AND (before_entry IS NULL OR r.anchor_entry_id<before_entry)
            AND claim->'quality_line_id'=to_jsonb(l.quality_line_id)
            AND (s->>'amount_byn')::numeric>0
        )
      $check$;
    """)
    _patch(START, GUARD)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    _patch(GUARD, START)
    op.execute("DROP FUNCTION accounting.quantity_return_expense_conflict(integer,integer,jsonb)")
