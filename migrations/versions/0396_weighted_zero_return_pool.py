"""Include authenticated zero-cost return stock in weighted shipment pools."""

from pathlib import Path

from alembic import op

revision = "0396"
down_revision = "0395"
branch_labels = None
depends_on = None

WEIGHTED_VERIFIER = "accounting.validate_weighted_shipment_costs(integer)"
POOL_BALANCE_GUARD = "    IF pool_quantity<=0 OR pool_value<0 OR pool.issue_quantity>pool_quantity THEN"
POOL_WITH_RETURN_EVENTS = """    SELECT pool_quantity + coalesce(sum(CASE event.side
        WHEN 'debit' THEN event.quantity WHEN 'credit' THEN -event.quantity END),0)
      INTO pool_quantity
    FROM accounting.weighted_zero_return_events(
        r.organization_id,pool.account,pool.warehouse,pool.sku_code,posting_day,r.anchor_entry_id) event;
    IF pool_quantity<=0 OR pool_value<0 OR pool.issue_quantity>pool_quantity THEN"""


def _patch(function: str, before: str, after: str) -> None:
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${before}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected weighted verifier definition: {function}';
        END IF;
        EXECUTE replace(body,$old${before}$old$,$new${after}$new$);
      END $patch$;
    """)


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _patch(WEIGHTED_VERIFIER, POOL_BALANCE_GUARD, POOL_WITH_RETURN_EVENTS)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.shipment_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      LOCK TABLE accounting.quantity_return_fifo_source IN SHARE MODE;
      DO $$ BEGIN
        IF EXISTS (
          SELECT 1
          FROM accounting.quantity_return_fifo_source q
          JOIN wms.shipment_return_stock_admission_line al ON al.id=q.admission_line_id
          JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id
          JOIN accounting.shipment_return_accounting_receipt returned
            ON returned.id=a.accounting_receipt_id AND returned.organization_id=a.organization_id
          CROSS JOIN LATERAL jsonb_array_elements(returned.snapshot::jsonb->'quantity_origins') claim
          JOIN accounting.shipment_accounting_receipt sale ON sale.organization_id=a.organization_id
            AND sale.anchor_entry_id>q.registration_token
          CROSS JOIN LATERAL jsonb_array_elements(sale.snapshot::jsonb->'costs') cost
          WHERE claim->'quality_line_id'=to_jsonb(al.quality_line_id)
            AND claim#>'{origin,weighted_receipt_slice}'='true'::jsonb
            AND a.status='admitted' AND (sale.command->>'posting_date')::date>=a.admitted_on
            AND cost->>'method'='weighted_average'
            AND cost->>'account'=claim#>>'{origin,account}'
            AND cost#>>'{inventory_dimensions,warehouse}'=al.warehouse
            AND cost#>>'{inventory_dimensions,sku}'=al.sku_code
        ) THEN RAISE EXCEPTION 'Cannot downgrade weighted shipments that use zero-cost return quantity'; END IF;
      END $$;
    """)
    _patch(WEIGHTED_VERIFIER, POOL_WITH_RETURN_EVENTS, POOL_BALANCE_GUARD)
    op.execute("DROP FUNCTION accounting.weighted_zero_return_events(integer,text,text,text,date,integer)")
