CREATE FUNCTION accounting.quantity_return_act_slices(target_org integer, target_act integer, origin jsonb)
RETURNS TABLE (line_source text, quantity numeric, exact_origin boolean)
LANGUAGE sql STABLE AS $slices$
    SELECT p.source::text, (s->>'qty')::numeric,
           rl.id=(origin->>'receipt_line_id')::integer
           AND (s->>'source_movement_id')::integer=(origin->>'source_movement_id')::integer
           AND (s->>'qty')::numeric>0
    FROM wms.physical_shipment_act a
    CROSS JOIN LATERAL jsonb_array_elements(a.snapshot::jsonb->'lines') physical
    JOIN wms.physical_shipment_line p ON p.act_id=a.id AND p.source=physical->>'source'
      AND p.warehouse=origin#>>'{inventory_dimensions,warehouse}'
      AND p.sku_code=origin#>>'{inventory_dimensions,sku}'
    JOIN wms.stock_movement shipped ON shipped.id=p.movement_id AND shipped.organization_id=target_org
      AND shipped.kind='out' AND shipped.warehouse=p.warehouse AND shipped.sku_code=p.sku_code AND shipped.qty=p.qty
    CROSS JOIN LATERAL jsonb_array_elements(physical->'origin_slices') s
    JOIN wms.receipt_line rl ON rl.id=(s->>'receipt_line_id')::integer
      AND rl.batch_ref=origin#>>'{inventory_dimensions,lot}' AND rl.sku_code=p.sku_code
    WHERE a.id=target_act AND a.organization_id=target_org;
$slices$;

CREATE FUNCTION accounting.quantity_return_shipment_credit_history(
    target_org integer, target_admission_line integer, before_token integer
) RETURNS TABLE (entry_id integer, posting_date date, quantity numeric, act_id integer, act_digest text)
LANGUAGE sql STABLE AS $history$
    SELECT r.anchor_entry_id, e.posting_date, (c->>'issue_quantity')::numeric,
           (r.snapshot#>>'{act,act_id}')::integer, r.act_digest::text
    FROM accounting.shipment_accounting_receipt r
    JOIN accounting.entry e ON e.id=r.anchor_entry_id AND e.organization_id=r.organization_id
      AND e.source=r.source AND e.operation='inventory_sale'
    CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'costs') c
    WHERE r.organization_id=target_org AND r.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
      AND c#>>'{return_quantity_origin,kind}'='quantity_customer_return'
      AND (c#>>'{return_quantity_origin,admission_line_id}')::integer=target_admission_line
      AND (before_token IS NULL OR e.id<before_token);
$history$;

CREATE FUNCTION accounting.quantity_return_shipment_cost(
    target_org integer, target_act integer, target_admission_line integer, requested_qty numeric, before_token integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $cost$
DECLARE a wms.physical_shipment_act; p accounting.policy; origin jsonb; result jsonb;
        prior jsonb; consumed numeric; on_hand numeric;
BEGIN
    SELECT * INTO a FROM wms.physical_shipment_act WHERE id=target_act AND organization_id=target_org;
    IF NOT FOUND OR (requested_qty>0 AND requested_qty<1000000000000) IS NOT TRUE THEN RETURN NULL; END IF;
    SELECT * INTO p FROM accounting.policy WHERE organization_id=target_org AND effective_from<=a.operation_date
      ORDER BY effective_from DESC LIMIT 1;
    IF p.inventory_method IS DISTINCT FROM 'fifo' THEN RETURN NULL; END IF;
    origin := accounting.read_quantity_return_fifo_source(target_org,target_admission_line,a.operation_date,before_token);
    IF origin IS NULL OR NOT EXISTS (
        SELECT 1 FROM accounting.quantity_return_act_slices(target_org,target_act,origin) s
        HAVING bool_and(s.exact_origin IS TRUE) AND sum(s.quantity)=requested_qty
           AND count(*)=count(DISTINCT s.line_source)
    ) THEN RETURN NULL; END IF;
    IF EXISTS (
        SELECT 1 FROM accounting.quantity_return_shipment_credit_history(target_org,target_admission_line,before_token) h
        WHERE h.posting_date>a.operation_date OR h.act_id=target_act
           OR h.entry_id<=(origin->>'registration_token')::integer
    ) THEN RETURN NULL; END IF;
    SELECT coalesce(sum(h.quantity),0),
           coalesce(jsonb_agg(to_jsonb(h) ORDER BY h.posting_date,h.entry_id),'[]'::jsonb)
      INTO consumed, prior
    FROM accounting.quantity_return_shipment_credit_history(target_org,target_admission_line,before_token) h;
    on_hand := (origin->>'quantity')::numeric-consumed;
    IF on_hand<requested_qty THEN RETURN NULL; END IF;
    result := jsonb_build_object(
      'organization_id',target_org,'policy_id',p.id,'method','fifo','posting_date',a.operation_date,
      'account',origin->>'account','dimensions',origin->'inventory_dimensions',
      'inventory_dimensions',origin->'inventory_dimensions',
      'book_quantity',on_hand::numeric(22,6)::text,'book_value_byn','0.00',
      'issue_quantity',requested_qty::numeric(22,6)::text,'issue_cost_byn','0.00',
      'remaining_quantity',(on_hand-requested_qty)::numeric(22,6)::text,'remaining_value_byn','0.00',
      'return_quantity_origin',origin,'return_quantity_history',prior
    );
    RETURN result||jsonb_build_object('basis_digest',accounting.financial_sha(result));
END $cost$;

CREATE FUNCTION accounting.validate_quantity_return_shipment_bucket(
    receipt_key integer, cost jsonb, issued_qty numeric, mapped_cost numeric, method text
) RETURNS void LANGUAGE plpgsql AS $validate$
DECLARE r accounting.shipment_accounting_receipt; expected jsonb; origin jsonb; physical_id integer;
BEGIN
    SELECT * INTO STRICT r FROM accounting.shipment_accounting_receipt WHERE id=receipt_key;
    physical_id := (r.snapshot#>>'{act,act_id}')::integer;
    origin := cost->'return_quantity_origin';
    expected := accounting.quantity_return_shipment_cost(
      r.organization_id,physical_id,(origin->>'admission_line_id')::integer,issued_qty,r.anchor_entry_id);
    IF expected IS NULL OR cost IS DISTINCT FROM expected OR method IS DISTINCT FROM 'fifo'
       OR mapped_cost IS DISTINCT FROM 0
       OR r.command->>'vat_rounding' IS DISTINCT FROM 'frozen_invoice_cumulative_gross_v1'
       OR r.command->>'posting_date' IS DISTINCT FROM expected->>'posting_date' THEN
        RAISE EXCEPTION 'Return shipment quantity differs from its registered FIFO history';
    END IF;
    IF EXISTS (
        WITH mapped AS (
          SELECT m->>'line_source' AS line_source,sum((m->>'quantity')::numeric) AS quantity,
                 bool_and((m->>'cost_byn')::numeric=0) AS all_zero
          FROM jsonb_array_elements(r.snapshot::jsonb->'mapping') m
          JOIN wms.physical_shipment_line p ON p.act_id=physical_id AND p.source=m->>'line_source'
             AND p.warehouse=origin#>>'{inventory_dimensions,warehouse}'
             AND p.sku_code=origin#>>'{inventory_dimensions,sku}'
          WHERE m->>'account'=origin->>'account' AND m->>'lot'=origin#>>'{inventory_dimensions,lot}'
          GROUP BY m->>'line_source'
        )
        SELECT 1 FROM mapped
        FULL JOIN accounting.quantity_return_act_slices(r.organization_id,physical_id,origin) s USING(line_source)
        WHERE mapped.quantity IS DISTINCT FROM s.quantity OR mapped.all_zero IS DISTINCT FROM true
    ) THEN RAISE EXCEPTION 'Return shipment mapping differs from its exact WMS slices'; END IF;
END $validate$;
