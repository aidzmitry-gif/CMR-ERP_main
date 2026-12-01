"""Seal quantity-only BYN shipment debits in the existing accounting receipt."""

from alembic import op

revision = "0348"
down_revision = "0347"
branch_labels = None
depends_on = None

HISTORY = """
CREATE FUNCTION accounting.wms_shipment_quantity_history(target_org integer, target_account text)
RETURNS TABLE (
    shipment_receipt_id integer, entry_id integer, posting_date date, source text,
    act_digest text, origin_entry_id integer, origin_line_id integer,
    dimensions jsonb, quantity numeric
) LANGUAGE sql STABLE AS $quantity_history$
  SELECT r.id, e.id, e.posting_date, e.source::text, r.act_digest::text,
         (c#>>'{quantity_origin,entry_id}')::integer, (c#>>'{quantity_origin,line_id}')::integer,
         c->'inventory_dimensions', (c->>'issue_quantity')::numeric
  FROM accounting.shipment_accounting_receipt r
  JOIN accounting.entry e ON e.id=r.anchor_entry_id AND e.organization_id=r.organization_id
    AND e.source=r.source AND e.actor=r.actor AND e.operation='inventory_sale' AND e.source_version=1
  CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'costs') c
  WHERE r.organization_id=target_org AND r.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
    AND c->>'account'=target_account AND c ? 'quantity_origin'
    AND (c->>'issue_cost_byn')::numeric=0
$quantity_history$
"""

LEDGER_STREAM = """FOR movement IN SELECT l.*,e.posting_date,e.source,e.source_version,e.operation FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
      WHERE e.organization_id=r.organization_id AND l.account_code=bucket.account
        AND NOT(e.source=r.source OR starts_with(e.source,r.source||':part:'))
        AND (bucket.account ~ '^41([.]|$)' OR e.id<r.anchor_entry_id)
      ORDER BY e.posting_date,e.id,l.id"""

QUANTITY_STREAM = """FOR movement IN
      SELECT stream.* FROM (
        SELECT l.id, l.entry_id, l.side, l.amount, l.quantity, l.dimensions::jsonb AS dimensions,
               l.category, l.cash, l.currency, e.posting_date, e.source::text, e.source_version, e.operation,
               NULL::integer AS shipment_receipt_id, NULL::text AS act_digest,
               NULL::integer AS origin_entry_id, NULL::integer AS origin_line_id
        FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
        WHERE e.organization_id=r.organization_id AND l.account_code=bucket.account
          AND NOT(e.source=r.source OR starts_with(e.source,r.source||':part:'))
          AND (bucket.account ~ '^41([.]|$)' OR e.id<r.anchor_entry_id)
        UNION ALL
        SELECT NULL::integer, q.entry_id, 'credit', 0::numeric, q.quantity, q.dimensions,
               'asset', false, 'BYN', q.posting_date, q.source, 1, 'inventory_sale',
               q.shipment_receipt_id, q.act_digest, q.origin_entry_id, q.origin_line_id
        FROM accounting.wms_shipment_quantity_history(r.organization_id,bucket.account) q
        WHERE q.entry_id<r.anchor_entry_id
      ) stream ORDER BY stream.posting_date,stream.entry_id,coalesce(stream.id,stream.origin_line_id)"""


def _patches():
    yield LEDGER_STREAM, QUANTITY_STREAM
    yield "      IF NOT value_only THEN qty:=", """      IF movement.shipment_receipt_id IS NOT NULL AND
         (qty<=0 OR movement.quantity<=0 OR movement.quantity>qty OR
          CASE WHEN movement.quantity=qty THEN amount ELSE round(amount*movement.quantity/nullif(qty,0),2) END<>0)
      THEN RAISE EXCEPTION 'Stored shipment quantity credit differs from ledger history'; END IF;
      IF NOT value_only THEN qty:="""
    yield """      history:=history||jsonb_build_array(jsonb_build_object('entry_id',movement.entry_id,'line_id',movement.id,
        'source',movement.source,'source_version',movement.source_version,'side',movement.side,
        'quantity',movement.quantity::text,'amount_byn',movement.amount::text));""", """      IF movement.shipment_receipt_id IS NOT NULL THEN
        history:=history||jsonb_build_array(jsonb_build_object(
          'shipment_receipt_id',movement.shipment_receipt_id,'entry_id',movement.entry_id,'line_id',NULL,
          'source',movement.source,'source_version',movement.source_version,'act_digest',movement.act_digest,
          'side','credit','quantity',movement.quantity::numeric(22,6)::text,'amount_byn','0.00',
          'source_entry_id',movement.origin_entry_id,'source_line_id',movement.origin_line_id));
      ELSE
        history:=history||jsonb_build_array(jsonb_build_object('entry_id',movement.entry_id,'line_id',movement.id,
          'source',movement.source,'source_version',movement.source_version,'side',movement.side,
          'quantity',movement.quantity::text,'amount_byn',movement.amount::text));
      END IF;"""
    yield "    IF issue_cost<=0 OR bucket.mapped_cost", """    IF issue_cost=0 THEN
      IF r.command->>'vat_rounding' IS DISTINCT FROM 'frozen_invoice_cumulative_gross_v1'
         OR jsonb_typeof(cost->'quantity_origin') IS DISTINCT FROM 'object'
         OR cost#>'{quantity_origin,inventory_dimensions}' IS DISTINCT FROM dims
         OR cost#>>'{quantity_origin,account}' IS DISTINCT FROM bucket.account
         OR cost#>>'{quantity_origin,act_digest}' IS DISTINCT FROM r.act_digest
         OR cost->'quantity_origin' IS DISTINCT FROM accounting.wms_shipment_quantity_origin(
             r.organization_id,(r.snapshot#>>'{act,act_id}')::integer,
             (cost#>>'{quantity_origin,entry_id}')::integer,(cost#>>'{quantity_origin,line_id}')::integer,
             bucket.quantity) THEN
        RAISE EXCEPTION 'Shipment zero-cost quantity requires its verified WMS origin';
      END IF;
    ELSIF cost ? 'quantity_origin' THEN
      RAISE EXCEPTION 'A monetary shipment bucket cannot also register a quantity credit';
    END IF;
    IF issue_cost<0 OR bucket.mapped_cost"""
    yield "(SELECT jsonb_agg(h->'line_id' ORDER BY i) FROM jsonb_array_elements(history) WITH ORDINALITY rows(h,i))", """(SELECT jsonb_agg(h->'line_id' ORDER BY i)
           FROM jsonb_array_elements(history) WITH ORDINALITY rows(h,i) WHERE NOT (h ? 'shipment_receipt_id'))"""
    yield """    expected:=expected||jsonb_build_array(jsonb_build_object('account',bucket.account,'side','credit',
      'amount',issue_cost,'quantity',bucket.quantity,'dimensions',dims));""", """    IF issue_cost>0 THEN
      expected:=expected||jsonb_build_array(jsonb_build_object('account',bucket.account,'side','credit',
        'amount',issue_cost,'quantity',bucket.quantity,'dimensions',dims));
    END IF;"""


def _apply(*, reverse=False):
    patches = list(_patches())
    for old, new in reversed(patches) if reverse else patches:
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
          END $patch$
        """)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(HISTORY)
        _apply()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("LOCK TABLE accounting.shipment_accounting_receipt IN ACCESS EXCLUSIVE MODE")
    op.execute("""
      DO $$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.shipment_accounting_receipt r,
                        jsonb_array_elements(r.snapshot::jsonb->'costs') c
          WHERE c ? 'quantity_origin'
        ) THEN RAISE EXCEPTION 'Cannot downgrade with sealed shipment quantity credits'; END IF;
      END $$
    """)
    _apply(reverse=True)
    op.execute("DROP FUNCTION accounting.wms_shipment_quantity_history(integer,text)")
