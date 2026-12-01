"""Verify a BYN shipment of a FIFO lot against its unique physical and accounting origin."""
from alembic import op

revision = "0298"
down_revision = "0297"
branch_labels = None
depends_on = None


def _patches():
    yield "policy.inventory_method<>'specific'", "policy.inventory_method NOT IN ('specific','fifo')"
    yield "IF value_only THEN\n        IF movement.operation", """IF value_only AND policy.inventory_method='fifo'
         AND EXISTS (SELECT 1 FROM accounting.late_pool_package pkg WHERE pkg.late_entry_id=movement.entry_id
                     AND pkg.organization_id=r.organization_id) THEN
        IF movement.operation<>'inventory_late_cost' OR movement.side<>'debit' OR movement.amount<=0 OR qty<=0
           OR NOT EXISTS (SELECT 1 FROM accounting.late_pool_inventory_value_link v
                         WHERE v.value_entry_id=movement.entry_id AND v.value_line_id=movement.id
                           AND v.acquisition_entry_id=(cost#>>'{inventory_layers,0,source_entry_id}')::integer
                           AND v.acquisition_line_id=(cost#>>'{inventory_layers,0,source_line_id}')::integer)
        THEN RAISE EXCEPTION 'FIFO value adjustment lacks its verified acquisition'; END IF;
        PERFORM accounting.verify_late_pool_package(pkg.id) FROM accounting.late_pool_package pkg
          WHERE pkg.late_entry_id=movement.entry_id AND pkg.organization_id=r.organization_id;
      ELSIF value_only THEN
        IF movement.operation"""
    yield "qty:=0; amount:=0; dims:=NULL;", """IF policy.inventory_method='fifo' THEN
      IF cost->>'method' IS DISTINCT FROM 'fifo' OR cost->'source_allocation_version' IS DISTINCT FROM '1'::jsonb
         OR jsonb_typeof(cost->'inventory_layers') IS DISTINCT FROM 'array'
         OR jsonb_array_length(cost->'inventory_layers')<>1 THEN
        RAISE EXCEPTION 'FIFO shipment requires one verified origin per physical lot';
      END IF;
    END IF;
    qty:=0; amount:=0; dims:=NULL;"""
    yield "IF adjusted THEN RAISE EXCEPTION", """IF policy.inventory_method='fifo' AND (
          acquisition_qty IS NOT NULL OR movement.operation NOT IN ('inventory_purchase','customer_return')
          OR (cost#>>'{inventory_layers,0,source_entry_id}')::integer IS DISTINCT FROM movement.entry_id
          OR (cost#>>'{inventory_layers,0,source_line_id}')::integer IS DISTINCT FROM movement.id
      ) THEN RAISE EXCEPTION 'FIFO shipment acquisition differs from the physical lot'; END IF;
      IF adjusted THEN RAISE EXCEPTION"""
    yield "OR cost->'evidence' IS DISTINCT FROM history", """OR (CASE WHEN policy.inventory_method='fifo' THEN
        cost->'physical_fifo_history' IS DISTINCT FROM
          (SELECT jsonb_agg(h->'line_id' ORDER BY i) FROM jsonb_array_elements(history) WITH ORDINALITY rows(h,i))
        OR (cost#>>'{inventory_layers,0,amount_byn}')::numeric IS DISTINCT FROM issue_cost
        OR (cost#>>'{inventory_layers,0,quantity}')::numeric IS DISTINCT FROM bucket.quantity
        OR cost#>'{inventory_layers,0,dimensions}' IS DISTINCT FROM dims
        OR cost#>>'{inventory_layers,0,lot}' IS DISTINCT FROM bucket.lot
        ELSE cost->'evidence' IS DISTINCT FROM history END)"""
    yield "cumulative:=cumulative+(allocation->>'quantity')::numeric;", """IF policy.inventory_method='fifo' AND
        (SELECT sum((m->>'quantity')::numeric) FROM jsonb_array_elements(r.snapshot::jsonb->'mapping') m
         WHERE m->>'line_source'=allocation->>'line_source' AND m->>'account'=bucket.account
           AND m->>'lot'=bucket.lot) IS DISTINCT FROM (
          SELECT sum((s->>'qty')::numeric) FROM jsonb_array_elements(r.snapshot::jsonb#>'{act,snapshot,lines}') p
          CROSS JOIN LATERAL jsonb_array_elements(p->'origin_slices') s
          JOIN wms.receipt_line rl ON rl.id=(s->>'receipt_line_id')::integer
          WHERE p->>'source'=allocation->>'line_source' AND rl.batch_ref=bucket.lot AND rl.sku_code=bucket.sku_code
          AND (EXISTS (
            SELECT 1 FROM wms.primary_receipt_binding b JOIN procurement.receipt_posting rp
              ON rp.receipt_id=b.source_receipt_id AND rp.version=b.source_version
            JOIN procurement.receipt_revision rr ON rr.receipt_id=rp.receipt_id AND rr.version=rp.version
            CROSS JOIN LATERAL jsonb_array_elements(b.line_bindings::jsonb) link
            WHERE b.organization_id=r.organization_id AND b.receipt_id=rl.receipt_id
              AND (link->>'receipt_line_id')::integer=rl.id
              AND link->>'source_line'=concat('procurement:receipt:',rp.receipt_id,':',rp.version,':',link->>'position')
              AND rp.entry_id=(cost#>>'{inventory_layers,0,source_entry_id}')::integer
              AND (link->>'position')::integer BETWEEN 1 AND jsonb_array_length(rr.document::jsonb->'items')
              AND (cost#>>'{inventory_layers,0,source_line_id}')::integer=(
                SELECT l.id FROM accounting.line l WHERE l.entry_id=rp.entry_id ORDER BY l.id
                OFFSET (SELECT count(*)+count(*) FILTER (WHERE (item->>'vat_amount')::numeric>0)
                  FROM jsonb_array_elements(rr.document::jsonb->'items') WITH ORDINALITY items(item,n)
                  WHERE n<(link->>'position')::integer) LIMIT 1))
          OR EXISTS (
            SELECT 1 FROM wms.shipment_return_stock_admission_line al
            JOIN wms.shipment_return_stock_admission a ON a.id=al.admission_id
            WHERE a.organization_id=r.organization_id AND al.receipt_line_id=rl.id
              AND al.source_movement_id=(s->>'source_movement_id')::integer
              AND al.accounting_line_id=(cost#>>'{inventory_layers,0,source_line_id}')::integer))
        ) THEN RAISE EXCEPTION 'FIFO shipment differs from confirmed WMS origins'; END IF;
      cumulative:=cumulative+(allocation->>'quantity')::numeric;"""


def _apply(reverse=False):
    if op.get_context().dialect.name != "postgresql":
        return
    for old, new in _patches():
        if reverse:
            old, new = new, old
        op.execute(f"""
            DO $patch$
            DECLARE definition text := pg_get_functiondef('accounting.validate_shipment_costs(integer)'::regprocedure);
            BEGIN
              IF cardinality(string_to_array(definition,$before${old}$before$)) <> 2 THEN
                RAISE EXCEPTION 'Unexpected shipment cost validator';
              END IF;
              EXECUTE replace(definition,$before${old}$before$,$after${new}$after$);
            END $patch$;
        """)


def upgrade():
    _apply()
    if op.get_context().dialect.name == "postgresql":
        op.execute("""
        CREATE FUNCTION accounting.physical_fifo_origins(org integer, entries integer[])
        RETURNS TABLE(credit_entry integer, credit_line integer, origin_entry integer, origin_line integer)
        LANGUAGE sql STABLE AS $$
          SELECT e.id,l.id,(c#>>'{inventory_layers,0,source_entry_id}')::integer,
                           (c#>>'{inventory_layers,0,source_line_id}')::integer
          FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
          JOIN accounting.shipment_accounting_receipt r ON r.organization_id=e.organization_id
            AND r.source=split_part(e.source,':part:',1)
          CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'costs') c
          WHERE e.organization_id=org AND e.id=ANY(entries) AND e.operation='inventory_sale'
            AND r.snapshot::jsonb->'pages' @> jsonb_build_array(jsonb_build_object('entry_id',e.id))
            AND c->>'method'='fifo' AND c ? 'physical_fifo_history' AND l.side='credit'
            AND l.quantity>0 AND l.account_code=c->>'account' AND l.dimensions::jsonb=c->'inventory_dimensions'
        $$""")


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("""DO $$ BEGIN
          IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'FIFO shipment downgrade requires read committed isolation';
          END IF;
        END $$""")
        op.execute("LOCK TABLE accounting.shipment_accounting_receipt IN ACCESS EXCLUSIVE MODE")
        op.execute("""DO $$ BEGIN
          IF EXISTS (SELECT 1 FROM accounting.shipment_accounting_receipt r,
                     jsonb_array_elements(r.snapshot::jsonb->'costs') c WHERE c ? 'physical_fifo_history')
          THEN RAISE EXCEPTION 'Cannot downgrade with verified FIFO physical shipments'; END IF;
        END $$""")
    _apply(reverse=True)
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP FUNCTION accounting.physical_fifo_origins(integer,integer[])")
