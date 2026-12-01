-- A committed shipment receipt seals both its pages and its typed valuation.
CREATE FUNCTION accounting.valued_return_credit_lines(org integer, admission integer)
RETURNS TABLE (entry_id integer,line_id integer,admission_line_id integer,anchor_entry_id integer,posting_date date)
LANGUAGE sql STABLE AS $credits$
    SELECT e.id,l.id,(c#>>'{return_quantity_origin,admission_line_id}')::integer,r.anchor_entry_id,e.posting_date
    FROM accounting.shipment_accounting_receipt r
    CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'costs') c
    CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'pages') page
    JOIN accounting.entry e ON e.id=(page->>'entry_id')::integer AND e.organization_id=r.organization_id
      AND e.digest=page->>'digest' AND e.operation='inventory_sale'
      AND (e.source=r.source OR starts_with(e.source,r.source||':part:'))
    JOIN accounting.line l ON l.entry_id=e.id AND l.side='credit' AND l.category='asset'
      AND l.currency='BYN' AND NOT l.cash AND l.quantity>0
      AND l.account_code=c->>'account' AND l.dimensions::jsonb=c->'inventory_dimensions'
    WHERE r.organization_id=org AND c#>>'{return_quantity_origin,kind}'='quantity_customer_return'
      AND (c#>>'{return_quantity_origin,freight_value_line_id}')::integer>0
      AND (c->>'issue_cost_byn')::numeric>0
      AND (admission IS NULL OR (c#>>'{return_quantity_origin,admission_line_id}')::integer=admission);
$credits$;

CREATE FUNCTION accounting.read_valued_return_source(org integer, admission integer, on_date date, before_token integer)
RETURNS jsonb LANGUAGE plpgsql STABLE AS $source$
DECLARE origin jsonb; value_record record;
BEGIN
    origin := accounting.read_quantity_return_reporting_source(org,admission,on_date,before_token);
    IF origin IS NULL THEN RETURN NULL; END IF;
    SELECT e.id AS entry_id,l.id AS line_id,e.digest,e.posting_date,l.amount
    INTO value_record
    FROM accounting.return_freight_value_link v
    JOIN accounting.late_pool_package p ON p.id=v.package_id AND p.organization_id=org
    JOIN accounting.line l ON l.id=v.value_line_id AND l.entry_id=p.late_entry_id
      AND l.side='debit' AND l.amount>0 AND l.quantity IS NULL AND l.category='asset'
      AND NOT l.cash AND l.currency='BYN' AND l.account_code=origin->>'account'
      AND l.dimensions::jsonb=origin->'inventory_dimensions'
    JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=p.organization_id
      AND e.digest=p.digest AND e.id>(origin->>'registration_token')::integer
    WHERE v.admission_line_id=admission AND e.posting_date<=on_date
      AND (before_token IS NULL OR e.id<before_token)
      AND 1=(SELECT count(*) FROM accounting.return_freight_value_link x WHERE x.admission_line_id=admission);
    IF NOT FOUND THEN RETURN NULL; END IF;
    RETURN origin||jsonb_build_object('freight_value_entry_id',value_record.entry_id,
        'freight_value_line_id',value_record.line_id,'freight_value_digest',value_record.digest,
        'freight_value_date',value_record.posting_date,'freight_value_byn',value_record.amount::numeric(20,2)::text);
END $source$;

CREATE FUNCTION accounting.valued_return_shipment_cost(
    org integer, act_id integer, admission integer, requested_qty numeric, before_token integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $valuation$
DECLARE a wms.physical_shipment_act; p accounting.policy; origin jsonb; result jsonb; prior jsonb;
        consumed numeric; booked numeric; on_hand numeric; cents numeric; issue_cents numeric; covered boolean;
BEGIN
    SELECT * INTO a FROM wms.physical_shipment_act WHERE id=act_id AND organization_id=org;
    IF NOT FOUND OR (requested_qty>0 AND requested_qty<1000000000000) IS NOT TRUE THEN RETURN NULL; END IF;
    SELECT * INTO p FROM accounting.policy WHERE organization_id=org AND effective_from<=a.operation_date
      ORDER BY effective_from DESC LIMIT 1;
    IF p.inventory_method IS DISTINCT FROM 'fifo' THEN RETURN NULL; END IF;
    origin := accounting.read_valued_return_source(org,admission,a.operation_date,before_token);
    IF origin IS NULL OR NOT EXISTS (
        SELECT 1 FROM accounting.quantity_return_act_slices(org,act_id,origin) s
        HAVING bool_and(s.exact_origin IS TRUE) AND sum(s.quantity)=requested_qty
           AND count(*)=count(DISTINCT s.line_source)
    ) THEN RETURN NULL; END IF;
    IF EXISTS (
        SELECT 1 FROM accounting.quantity_return_shipment_credit_history(org,admission,before_token) h
        WHERE h.posting_date>a.operation_date OR h.act_id=a.id OR h.entry_id<=(origin->>'registration_token')::integer
    ) THEN RETURN NULL; END IF;
    WITH events AS (
        SELECT h.*, (c->>'issue_cost_byn')::numeric AS issue_cost,
               CASE WHEN h.entry_id>(origin->>'freight_value_entry_id')::integer
                    THEN c->'return_quantity_origin'=origin
                    ELSE (c->>'issue_cost_byn')::numeric=0 END AS verified
        FROM accounting.quantity_return_shipment_credit_history(org,admission,before_token) h
        JOIN accounting.shipment_accounting_receipt r ON r.organization_id=org AND r.anchor_entry_id=h.entry_id
        CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'costs') c
        WHERE (c#>>'{return_quantity_origin,admission_line_id}')::integer=admission
    )
    SELECT coalesce(sum(ev.quantity),0),coalesce(sum(ev.issue_cost),0),coalesce(bool_and(ev.verified IS TRUE),true),
           coalesce(jsonb_agg(to_jsonb(ev)-'verified' ORDER BY ev.posting_date,ev.entry_id),'[]'::jsonb)
    INTO consumed,booked,covered,prior FROM events ev;
    on_hand := (origin->>'quantity')::numeric-consumed;
    cents := ((origin->>'freight_value_byn')::numeric-booked)*100;
    IF NOT covered OR on_hand<requested_qty OR cents<0 THEN RETURN NULL; END IF;
    issue_cents := accounting.round_itemized_cost(cents,requested_qty,on_hand);
    result := jsonb_build_object(
      'organization_id',org,'policy_id',p.id,'method','fifo','posting_date',a.operation_date,
      'account',origin->>'account','dimensions',origin->'inventory_dimensions',
      'inventory_dimensions',origin->'inventory_dimensions',
      'book_quantity',on_hand::numeric(22,6)::text,'book_value_byn',(cents*0.01)::numeric(20,2)::text,
      'issue_quantity',requested_qty::numeric(22,6)::text,'issue_cost_byn',(issue_cents*0.01)::numeric(20,2)::text,
      'remaining_quantity',(on_hand-requested_qty)::numeric(22,6)::text,
      'remaining_value_byn',((cents-issue_cents)*0.01)::numeric(20,2)::text,
      'return_quantity_origin',origin,'return_quantity_history',prior
    );
    RETURN result||jsonb_build_object('basis_digest',accounting.financial_sha(result));
END $valuation$;

CREATE FUNCTION accounting.verify_valued_return_mapping(receipt_key integer, origin jsonb, qty numeric, amount numeric)
RETURNS void LANGUAGE plpgsql AS $mapping$
DECLARE r accounting.shipment_accounting_receipt; valid boolean;
BEGIN
    SELECT * INTO STRICT r FROM accounting.shipment_accounting_receipt WHERE id=receipt_key;
    WITH portions AS (
        SELECT (m->>'quantity')::numeric AS qty_part,(m->>'cost_byn')::numeric AS cost,
               sum((m->>'quantity')::numeric) OVER (
                   ORDER BY accounting.financial_canonical(m-'cost_byn') COLLATE "C"
               ) AS prefix
        FROM jsonb_array_elements(r.snapshot::jsonb->'mapping') x(m)
        JOIN wms.physical_shipment_line p ON p.act_id=(r.snapshot#>>'{act,act_id}')::integer AND p.source=m->>'line_source'
        WHERE m->>'account'=origin->>'account' AND m->>'lot'=origin#>>'{inventory_dimensions,lot}'
          AND p.warehouse=origin#>>'{inventory_dimensions,warehouse}' AND p.sku_code=origin#>>'{inventory_dimensions,sku}'
    )
    SELECT sum(qty_part)=qty AND bool_and(cost*100=div(amount*100*prefix,qty)-div(amount*100*(prefix-qty_part),qty))
    INTO valid FROM portions;
    IF valid IS NOT TRUE THEN RAISE EXCEPTION 'Valued return sale mapping differs from FIFO cent allocation'; END IF;
END $mapping$;
