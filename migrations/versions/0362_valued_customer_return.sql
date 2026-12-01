-- Use the original priced shipment, the exact WMS movement and its sealed journal.
CREATE FUNCTION accounting.valued_customer_return_basis(
    target_org integer, shipment_key integer, physical_source text, wms_line integer, incoming_movement integer
) RETURNS jsonb LANGUAGE sql STABLE AS $basis$
  WITH exact_slice AS (
    SELECT s.id AS receipt_id,s.anchor_entry_id,s.act_digest,c AS cost,p.quantity AS quantity,
           c->'return_quantity_origin' AS origin,s.snapshot::jsonb->'mapping' AS mapping,s.organization_id
    FROM accounting.shipment_accounting_receipt s
    JOIN accounting.entry e ON e.id=s.anchor_entry_id AND e.organization_id=s.organization_id
      AND e.operation='inventory_sale' AND e.source=s.source
    JOIN wms.physical_shipment_act a ON a.id=(s.snapshot#>>'{act,act_id}')::integer
      AND a.organization_id=s.organization_id AND a.digest=s.act_digest
      AND s.source='wms:physical-shipment:'||a.organization_id||':'||a.source_key
    CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c
    CROSS JOIN LATERAL accounting.quantity_return_act_slices(target_org,a.id,c->'return_quantity_origin') p
    WHERE s.organization_id=target_org AND s.id=shipment_key
      AND s.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
      AND s.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
      AND c#>>'{return_quantity_origin,kind}'='quantity_customer_return'
      AND (c->'return_quantity_origin') ? 'freight_value_line_id'
      AND c->>'method'='fifo' AND (c->>'issue_cost_byn')::numeric>0
      AND wms_line=(c#>>'{return_quantity_origin,receipt_line_id}')::integer
      AND incoming_movement=(c#>>'{return_quantity_origin,source_movement_id}')::integer
      AND (c#>>'{return_quantity_origin,freight_value_entry_id}')::integer<s.anchor_entry_id
      AND p.line_source=physical_source AND p.exact_origin IS TRUE
      AND c->'return_quantity_origin'=accounting.read_valued_return_source(target_org,
        (c#>>'{return_quantity_origin,admission_line_id}')::integer,a.operation_date,s.anchor_entry_id)
  ), grouped AS (
    SELECT m->>'expense_account' AS account,coalesce(m->'expense_dimensions','{}'::jsonb) AS dimensions,
           sum((m->>'quantity')::numeric) AS quantity,sum((m->>'cost_byn')::numeric) AS cost_byn
    FROM exact_slice x CROSS JOIN LATERAL jsonb_array_elements(x.mapping) m
    WHERE m->>'line_source'=physical_source AND m->>'account'=x.cost->>'account'
      AND m->>'lot'=x.cost#>>'{inventory_dimensions,lot}'
    GROUP BY 1,2
  ), totals AS (
    SELECT sum(g.quantity) AS quantity,sum(g.cost_byn) AS cost_byn,
           jsonb_agg(jsonb_build_object('account',g.account,'dimensions',g.dimensions,
                    'original_cents',(g.cost_byn*100)::numeric(20,0)::text,
                    'adjusted_cents',(g.cost_byn*100)::numeric(20,0)::text)
                    ORDER BY g.account COLLATE "C",accounting.financial_canonical(g.dimensions) COLLATE "C") AS groups
    FROM grouped g
    HAVING bool_and(g.quantity>0 AND g.cost_byn>=0 AND g.account ~ '^90[.]4([.]|$)'
                    AND jsonb_typeof(g.dimensions)='object') IS TRUE
  )
  SELECT jsonb_build_object('origin',x.origin,'act_digest',x.act_digest,'full_quantity',t.quantity::text,
      'original_cogs_byn',t.cost_byn::numeric(20,2)::text,'groups',t.groups)
  FROM exact_slice x CROSS JOIN totals t
  CROSS JOIN LATERAL (
      SELECT sum(l.quantity) AS quantity,sum(l.amount) AS amount
      FROM accounting.valued_return_credit_lines(x.organization_id,(x.origin->>'admission_line_id')::integer) v
      JOIN accounting.line l ON l.id=v.line_id AND l.entry_id=v.entry_id
      WHERE v.anchor_entry_id=x.anchor_entry_id
  ) ledger
  WHERE (SELECT count(*) FROM exact_slice)=1 AND t.quantity=x.quantity AND t.cost_byn>0
    AND ledger.quantity=(x.cost->>'issue_quantity')::numeric AND ledger.amount=(x.cost->>'issue_cost_byn')::numeric;
$basis$;

CREATE FUNCTION accounting.valued_customer_return_groups(
    target_org integer, shipment_key integer, physical_source text, inventory_code text,
    inventory_dimensions jsonb, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $groups$
DECLARE origin jsonb; proof jsonb;
BEGIN
  SELECT c->'return_quantity_origin' INTO STRICT origin
  FROM accounting.shipment_accounting_receipt s CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c
  JOIN accounting.entry e ON e.id=s.anchor_entry_id AND e.organization_id=s.organization_id
  WHERE s.organization_id=target_org AND s.id=shipment_key AND e.id<before_entry AND e.posting_date<=cutoff
    AND c->>'account'=inventory_code AND c->'inventory_dimensions'=inventory_dimensions;
  proof := accounting.valued_customer_return_basis(target_org,shipment_key,physical_source,
      (origin->>'receipt_line_id')::integer,(origin->>'source_movement_id')::integer);
  IF proof IS NULL THEN
    RAISE EXCEPTION 'Valued return lacks exact physical and ledger cost proof';
  END IF;
  IF EXISTS (
    SELECT 1 FROM accounting.late_pool_package p
    JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=p.organization_id
    CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'pools') pool
    CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') movement
    WHERE p.organization_id=target_org AND e.posting_date<=cutoff AND e.id<before_entry
      AND movement->>'kind'='shipment_split' AND (movement->>'receipt_id')::integer=shipment_key
      AND movement#>>'{baseline,layers,0,inventory_account}'=inventory_code
      AND movement#>'{baseline,layers,0,inventory_dimensions}'=inventory_dimensions
      AND jsonb_array_length(movement->'destinations')>0
  ) THEN RAISE EXCEPTION 'Valued return with subsequent expense requires verified cost replay'; END IF;
  RETURN proof;
END $groups$;
