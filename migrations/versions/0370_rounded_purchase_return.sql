CREATE FUNCTION accounting.rounded_purchase_return_origin(
    org integer, shipment_id integer, physical_source text, wms_line integer, incoming_movement integer,
    returned_qty numeric, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $origin$
DECLARE original record; share record; proof jsonb; prior_qty numeric; prior_cost numeric; latest date;
        previous_cents numeric; next_cents numeric;
BEGIN
    SELECT s.anchor_entry_id,s.act_digest,s.snapshot::jsonb->'pages' AS pages,
           (s.snapshot#>>'{act,act_id}')::integer AS act_id,c,physical->>'warehouse' AS warehouse,rl.batch_ref AS lot
    INTO original
    FROM accounting.shipment_accounting_receipt s
    CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb#>'{act,snapshot,lines}') physical
    CROSS JOIN LATERAL jsonb_array_elements(physical->'origin_slices') slice
    JOIN wms.receipt_line rl ON rl.id=(slice->>'receipt_line_id')::integer
    CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c
    WHERE s.id=shipment_id AND s.organization_id=org
      AND physical->>'source'=physical_source AND rl.id=wms_line
      AND (slice->>'source_movement_id')::integer=incoming_movement
      AND c#>>'{inventory_dimensions,warehouse}'=physical->>'warehouse'
      AND c#>>'{inventory_dimensions,sku}'=physical->>'sku_code'
      AND c#>>'{inventory_dimensions,lot}'=rl.batch_ref
      AND c->>'method'='fifo' AND (c->>'issue_cost_byn')::numeric>0
      AND (before_entry IS NULL OR s.anchor_entry_id<before_entry)
      AND (s.snapshot#>>'{act,snapshot,operation_date}')::date<=cutoff;
    IF NOT FOUND OR returned_qty IS NULL OR returned_qty<=0 THEN RETURN NULL; END IF;
    SELECT p.* INTO share
    FROM accounting.monetary_purchase_return_slices(org,shipment_id,physical_source,original.lot) p
    WHERE p.receipt_line_id=wms_line AND p.source_movement_id=incoming_movement;
    IF NOT FOUND THEN RETURN NULL; END IF;
    proof := accounting.wms_shipment_quantity_origin(org,original.act_id,
        (original.c#>>'{inventory_layers,0,source_entry_id}')::integer,
        (original.c#>>'{inventory_layers,0,source_line_id}')::integer,(original.c->>'issue_quantity')::numeric);
    IF proof IS NULL OR proof->>'act_digest' IS DISTINCT FROM original.act_digest THEN RETURN NULL; END IF;

    SELECT coalesce(sum(l.quantity),0),coalesce(sum(l.original_cogs_byn),0),max(r.posting_date)
    INTO prior_qty,prior_cost,latest
    FROM accounting.shipment_return_accounting_receipt r
    JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=r.id
    WHERE r.organization_id=org AND r.shipment_receipt_id=shipment_id
      AND (before_entry IS NULL OR r.anchor_entry_id<before_entry)
      AND (l.line_source,l.original_lot,l.receipt_line_id,l.source_movement_id)=
          (physical_source,original.lot,wms_line,incoming_movement);
    previous_cents := div(200*share.original_byn*prior_qty+share.shipped_quantity,2*share.shipped_quantity);
    next_cents := div(200*share.original_byn*(prior_qty+returned_qty)+share.shipped_quantity,2*share.shipped_quantity);
    IF latest>cutoff OR prior_qty+returned_qty>share.shipped_quantity
       OR prior_cost*100<>previous_cents OR previous_cents<>next_cents THEN RETURN NULL; END IF;

    -- A late expense on this sale needs a combined, signed cost distribution.
    IF EXISTS (
        SELECT 1 FROM accounting.late_pool_package p
        JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=org
        CROSS JOIN LATERAL jsonb_array_elements(p.calculation::jsonb->'pools') pool
        CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') move
        WHERE p.organization_id=org AND e.posting_date<=cutoff
          AND (before_entry IS NULL OR e.id<before_entry)
          AND move->>'kind'='shipment_split' AND (move->>'receipt_id')::integer=shipment_id
          AND move#>'{baseline,layers,0,inventory_dimensions}'=proof->'inventory_dimensions'
          AND jsonb_array_length(coalesce(move->'destinations','[]'))>0
    ) OR EXISTS (
        SELECT 1 FROM accounting.late_cost_receipt p
        JOIN accounting.entry e ON e.id=p.entry_id AND e.organization_id=org
        CROSS JOIN LATERAL jsonb_array_elements(p.calculation::jsonb->'shares') expense_share(item)
        CROSS JOIN LATERAL jsonb_array_elements(expense_share.item->'expense_destinations') dest
        JOIN jsonb_array_elements(original.pages) page ON page->>'entry_id'=dest->>'entry_id'
        WHERE p.organization_id=org AND e.posting_date<=cutoff
          AND (before_entry IS NULL OR e.id<before_entry)
          AND expense_share.item->>'destination'='disposed' AND (dest->>'amount_byn')::numeric<>0
          AND expense_share.item->>'receipt_id'=proof->>'procurement_receipt_id'
    ) THEN RETURN NULL; END IF;
    RETURN proof||jsonb_build_object(
        'kind','rounded_purchase_return','shipped_quantity',share.shipped_quantity::numeric(24,6)::text,
        'source_cost_byn',share.original_byn::numeric(20,2)::text,
        'previous_quantity',prior_qty::numeric(24,6)::text,'return_quantity',returned_qty::numeric(24,6)::text
    );
END $origin$;

CREATE FUNCTION accounting.rounded_purchase_return_expense_conflict(org integer, before_entry integer, shares jsonb)
RETURNS boolean LANGUAGE sql STABLE AS $conflict$
    SELECT EXISTS (
        SELECT 1 FROM accounting.shipment_return_accounting_receipt r
        CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'quantity_origins') claim
        JOIN jsonb_array_elements(shares) s
          ON s->>'source_entry_id'=claim#>>'{origin,entry_id}' AND s->>'source_line_id'=claim#>>'{origin,line_id}'
        WHERE r.organization_id=org AND (before_entry IS NULL OR r.anchor_entry_id<before_entry)
          AND claim#>>'{origin,kind}'='rounded_purchase_return' AND (s->>'amount_byn')::numeric>0
    )
$conflict$;
