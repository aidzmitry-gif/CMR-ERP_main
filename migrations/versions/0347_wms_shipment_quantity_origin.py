"""Prove the exact procurement origin of a quantity-only WMS shipment bucket."""

from alembic import op

revision = "0347"
down_revision = "0346"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      CREATE FUNCTION accounting.wms_shipment_quantity_origin(
        target_org integer, target_act integer, debit_entry integer, debit_line integer,
        expected_quantity numeric
      ) RETURNS jsonb LANGUAGE sql STABLE AS $proof$
        WITH origin AS (
          SELECT e.id AS entry_id, l.id AS line_id, e.digest AS entry_digest, e.posting_date,
                 l.account_code, l.dimensions::jsonb AS dimensions, l.quantity AS received,
                 lead.receipt_id AS procurement_receipt_id, lead.version, rev.document::jsonb AS source_doc
          FROM accounting.entry e
          JOIN accounting.line l ON l.entry_id=e.id AND l.id=debit_line
          JOIN procurement.receipt_posting lead ON lead.entry_id=e.id AND lead.digest=e.digest
            AND lead.actor=e.actor AND e.source_version=lead.version
            AND e.source='procurement:receipt:'||lead.receipt_id
          JOIN procurement.receipt_document d ON d.id=lead.receipt_id AND d.organization_id=target_org
          JOIN procurement.receipt_revision rev ON rev.receipt_id=lead.receipt_id AND rev.version=lead.version
          WHERE e.id=debit_entry AND e.organization_id=target_org AND e.operation='inventory_purchase'
            AND l.side='debit' AND l.category='asset' AND NOT l.cash AND l.currency='BYN'
            AND l.amount>0 AND l.quantity>0 AND l.account_code ~ '^41([.]|$)'
        ), slices AS (
          SELECT a.id AS act_id, a.digest AS act_digest, a.source_key, s->>'qty' AS qty,
                 s->>'receipt_line_id' AS receipt_line_id, s->>'source_movement_id' AS source_movement_id,
                 p.source AS shipment_line_source, rl.receipt_id AS wms_receipt_id,
                 rl.id AS wms_receipt_line_id, rl.accepted_qty, o.*
          FROM origin o
          JOIN wms.physical_shipment_act a ON a.id=target_act AND a.organization_id=target_org
            AND a.operation_date>=o.posting_date
          CROSS JOIN LATERAL jsonb_array_elements(a.snapshot::jsonb->'lines') physical
          JOIN wms.physical_shipment_line p ON p.act_id=a.id AND p.source=physical->>'source'
            AND p.warehouse=o.dimensions->>'warehouse' AND p.sku_code=o.dimensions->>'sku'
          JOIN wms.stock_movement shipped ON shipped.id=p.movement_id AND shipped.organization_id=target_org
            AND shipped.kind='out' AND shipped.warehouse=p.warehouse AND shipped.sku_code=p.sku_code
            AND shipped.qty=p.qty
          CROSS JOIN LATERAL jsonb_array_elements(coalesce(physical->'origin_slices','[]')) s
          JOIN wms.receipt_line rl ON rl.id=(s->>'receipt_line_id')::integer
            AND rl.batch_ref=o.dimensions->>'lot' AND rl.sku_code=p.sku_code
        ), checked AS (
          SELECT s.*, EXISTS (
            SELECT 1
            FROM wms.stock_movement incoming
            JOIN wms.primary_receipt_binding b ON b.receipt_id=s.wms_receipt_id
              AND b.organization_id=target_org AND b.source_receipt_id=s.procurement_receipt_id
              AND b.source_version=s.version
            CROSS JOIN LATERAL jsonb_array_elements(b.line_bindings::jsonb) link
            WHERE incoming.id=s.source_movement_id::integer AND incoming.organization_id=target_org
              AND incoming.kind='in' AND incoming.receipt_line_id=s.wms_receipt_line_id
              AND incoming.warehouse=s.dimensions->>'warehouse' AND incoming.sku_code=s.dimensions->>'sku'
              AND incoming.batch_ref=s.dimensions->>'lot'
              AND incoming.qty=s.accepted_qty AND incoming.qty>0 AND incoming.qty<=s.received
              AND s.qty::numeric>0 AND s.qty::numeric<=incoming.qty
              AND (link->>'receipt_line_id')::integer=s.wms_receipt_line_id
              AND incoming.qty<=(link->>'quantity')::numeric
              AND (link->>'position')::integer BETWEEN 1 AND jsonb_array_length(s.source_doc->'items')
              AND link->>'source_line'='procurement:receipt:'||b.source_receipt_id||':'||
                    b.source_version||':'||(link->>'position')
              AND s.line_id=(
                SELECT line.id FROM accounting.line line WHERE line.entry_id=s.entry_id ORDER BY line.id
                OFFSET (
                  SELECT count(*)+count(*) FILTER (WHERE (item->>'vat_amount')::numeric>0)
                  FROM jsonb_array_elements(s.source_doc->'items') WITH ORDINALITY items(item,n)
                  WHERE n<(link->>'position')::integer
                ) LIMIT 1
              )
          ) AS matched
          FROM slices s
        )
        SELECT jsonb_build_object(
          'organization_id', target_org, 'act_id', act_id, 'act_digest', act_digest,
          'source_key', source_key, 'entry_id', entry_id, 'line_id', line_id, 'entry_digest', entry_digest,
          'procurement_receipt_id', procurement_receipt_id, 'procurement_version', version,
          'account', account_code, 'inventory_dimensions', dimensions,
          'quantity', sum(qty::numeric)::text
        )
        FROM checked
        GROUP BY act_id, act_digest, source_key, entry_id, line_id, entry_digest,
                 procurement_receipt_id, version, account_code, dimensions, received
        HAVING bool_and(matched) AND expected_quantity>0 AND expected_quantity<=received
          AND sum(qty::numeric)=expected_quantity
          AND count(*)=count(DISTINCT (shipment_line_source, receipt_line_id, source_movement_id))
      $proof$;
    """)


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP FUNCTION accounting.wms_shipment_quantity_origin(integer,integer,integer,integer,numeric)")
