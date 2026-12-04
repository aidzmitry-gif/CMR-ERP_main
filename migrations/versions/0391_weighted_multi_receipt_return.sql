CREATE FUNCTION accounting.weighted_freight_return_sources(
  org integer, shipment_id integer, line_source text, inventory_code text,
  inventory_dimensions jsonb, cutoff date, before_entry integer, wms_line integer, incoming_movement integer
) RETURNS jsonb LANGUAGE plpgsql AS $slices$
DECLARE sources jsonb; expense jsonb; allocated jsonb; result jsonb := '[]'; prior_groups jsonb := '[]';
        lot_quantity numeric; first_unit numeric; last_unit numeric; valid boolean;
BEGIN
  sources := accounting.weighted_freight_return_lot_sources(org,shipment_id,line_source,inventory_code,
      inventory_dimensions,cutoff,before_entry);
  IF sources='[]'::jsonb THEN RETURN sources; END IF;
  WITH slices AS (
    SELECT (slice.value->>'receipt_line_id')::integer AS receipt_line_id,
           (slice.value->>'source_movement_id')::integer AS source_movement_id,
           (slice.value->>'qty')::numeric AS quantity,
           sum((slice.value->>'qty')::numeric) OVER (ORDER BY slice.position) AS through_quantity,
           sum((slice.value->>'qty')::numeric) OVER () AS full_quantity
    FROM accounting.shipment_accounting_receipt s
    CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb#>'{act,snapshot,lines}') physical(value)
    CROSS JOIN LATERAL jsonb_array_elements(physical.value->'origin_slices') WITH ORDINALITY slice(value,position)
    JOIN wms.receipt_line incoming ON incoming.id=(slice.value->>'receipt_line_id')::integer
      AND incoming.batch_ref=inventory_dimensions->>'lot' AND incoming.sku_code=inventory_dimensions->>'sku'
    WHERE s.id=shipment_id AND s.organization_id=org AND physical.value->>'source'=line_source
      AND physical.value->>'warehouse'=inventory_dimensions->>'warehouse'
      AND physical.value->>'sku_code'=inventory_dimensions->>'sku'
  )
  SELECT through_quantity-quantity,through_quantity,full_quantity
  INTO STRICT first_unit,last_unit,lot_quantity
  FROM slices WHERE receipt_line_id=wms_line AND source_movement_id=incoming_movement;
  IF NOT (0<=first_unit AND first_unit<last_unit AND last_unit<=lot_quantity) THEN
    RAISE EXCEPTION 'Weighted freight return has an invalid receipt slice boundary';
  END IF;
  FOR expense IN SELECT value FROM jsonb_array_elements(sources) WITH ORDINALITY seq(value,position) ORDER BY position
  LOOP
    IF lot_quantity IS DISTINCT FROM (SELECT sum((value->>'quantity')::numeric)
        FROM jsonb_array_elements(expense->'parts')) THEN
      RAISE EXCEPTION 'Weighted freight analytics do not cover the physically shipped lot';
    END IF;
    -- Cut the original, previous and updated vectors at the separately rounded receipt boundaries.
    -- The intersection preserves both the exact receipt share and each posted analytical total.
    WITH parts AS (
      SELECT p.value,p.position,(p.value->>'quantity')::numeric AS quantity,
        (p.value->>'original_byn')::numeric*100 AS original,
        coalesce((previous.value->>'cost')::numeric,(p.value->>'original_byn')::numeric*100) AS preceding,
        (p.value->>'delta_byn')::numeric*100 AS increment,
        prior_groups='[]'::jsonb OR previous.value->'basis'=p.value-'delta_byn' AS same_basis
      FROM jsonb_array_elements(expense->'parts') WITH ORDINALITY p(value,position)
      LEFT JOIN jsonb_array_elements(prior_groups) WITH ORDINALITY previous(value,position) USING(position)
    ), bounds AS (
      SELECT parts.*,
        sum(quantity) OVER (ORDER BY position) AS qty_end,
        sum(original) OVER (ORDER BY position) AS original_end,
        sum(preceding) OVER (ORDER BY position) AS preceding_end,
        sum(preceding+increment) OVER (ORDER BY position) AS adjusted_end,
        sum(original) OVER () AS original_total,sum(preceding) OVER () AS preceding_total,
        sum(preceding+increment) OVER () AS adjusted_total
      FROM parts
    ), selected AS (
      SELECT value,position,same_basis,original,preceding,preceding+increment AS adjusted,
        greatest(0,least(qty_end,last_unit)-greatest(qty_end-quantity,first_unit)) AS qty,
        greatest(0,least(original_end,div(original_total*last_unit,lot_quantity))
          -greatest(original_end-original,div(original_total*first_unit,lot_quantity))) AS original_share,
        greatest(0,least(preceding_end,div(preceding_total*last_unit,lot_quantity))
          -greatest(preceding_end-preceding,div(preceding_total*first_unit,lot_quantity))) AS preceding_share,
        greatest(0,least(adjusted_end,div(adjusted_total*last_unit,lot_quantity))
          -greatest(adjusted_end-preceding-increment,div(adjusted_total*first_unit,lot_quantity))) AS adjusted_share
      FROM bounds
    )
    SELECT CASE WHEN bool_or(preceding_share<>adjusted_share) THEN jsonb_agg(value||jsonb_build_object(
        'quantity',qty::text,'original_byn',(original_share/100)::numeric(20,2)::text,
        'delta_byn',((adjusted_share-preceding_share)/100)::numeric(20,2)::text) ORDER BY position) END,
      jsonb_agg(jsonb_build_object('basis',value-'delta_byn','cost',adjusted) ORDER BY position),
      bool_and(same_basis IS TRUE AND least(original,preceding,adjusted)>=0)
        AND (prior_groups='[]'::jsonb OR jsonb_array_length(prior_groups)=count(*))
    INTO allocated,prior_groups,valid FROM selected;
    IF valid IS NOT TRUE THEN RAISE EXCEPTION 'Freight expenses have different analytical bases for the same lot'; END IF;
    IF allocated IS NOT NULL THEN
      result := result||jsonb_build_object('expense_entry_id',expense->'expense_entry_id',
          'posting_date',expense->'posting_date','parts',allocated);
    END IF;
  END LOOP;
  RETURN result;
END
$slices$;

CREATE FUNCTION accounting.verify_weighted_purchase_return_slices(receipt_key integer)
RETURNS void LANGUAGE plpgsql AS $verify$
DECLARE r accounting.shipment_return_accounting_receipt; returned record; source record;
        prior_quantity numeric; prior_cost numeric;
BEGIN
  SELECT * INTO STRICT r FROM accounting.shipment_return_accounting_receipt WHERE id=receipt_key;
  FOR returned IN
    SELECT l.*
    FROM accounting.shipment_return_accounting_line l
    JOIN accounting.shipment_accounting_receipt s ON s.id=r.shipment_receipt_id AND s.organization_id=r.organization_id
    WHERE l.receipt_id=r.id AND l.accounting_line_id IS NOT NULL
      AND EXISTS (
        SELECT 1 FROM jsonb_array_elements(s.snapshot::jsonb#>'{act,snapshot,lines}') physical
        CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c
        WHERE physical->>'source'=l.line_source AND c->>'method'='weighted_average'
          AND c#>>'{inventory_dimensions,lot}'=l.original_lot
          AND c#>>'{inventory_dimensions,sku}'=physical->>'sku_code'
          AND c#>>'{inventory_dimensions,warehouse}'=physical->>'warehouse'
          AND 1 < (SELECT count(*) FROM jsonb_array_elements(physical->'origin_slices') slice
            JOIN wms.receipt_line incoming ON incoming.id=(slice->>'receipt_line_id')::integer
              AND incoming.batch_ref=l.original_lot)
      )
  LOOP
    SELECT p.* INTO STRICT source
    FROM accounting.weighted_purchase_return_slices(r.organization_id,r.shipment_receipt_id,
         returned.line_source,returned.original_lot) p
    WHERE p.receipt_line_id=returned.receipt_line_id AND p.source_movement_id=returned.source_movement_id;
    SELECT coalesce(sum(l.quantity),0),coalesce(sum(l.original_cogs_byn),0) INTO prior_quantity,prior_cost
    FROM accounting.shipment_return_accounting_receipt h
    JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
    WHERE h.organization_id=r.organization_id AND h.shipment_receipt_id=r.shipment_receipt_id
      AND h.anchor_entry_id<r.anchor_entry_id AND h.posting_date<=r.posting_date
      AND (l.line_source,l.original_lot,l.receipt_line_id,l.source_movement_id)=
          (returned.line_source,returned.original_lot,returned.receipt_line_id,returned.source_movement_id);
    IF source.original_byn<0 OR source.shipped_quantity<=0 OR prior_quantity+returned.quantity>source.shipped_quantity
       OR prior_cost<>div(200*source.original_byn*prior_quantity+source.shipped_quantity,2*source.shipped_quantity)/100
       OR returned.original_cogs_byn+prior_cost<>div(200*source.original_byn*(prior_quantity+returned.quantity)
                                                                  +source.shipped_quantity,2*source.shipped_quantity)/100 THEN
      RAISE EXCEPTION 'Weighted monetary return differs from its exact cumulative receipt share';
    END IF;
  END LOOP;
END
$verify$;

CREATE FUNCTION accounting.shipment_return_split_groups(
  org integer, shipment_id integer, line_source text, inventory_code text,
  inventory_dimensions jsonb, cutoff date, before_entry integer, wms_line integer, incoming_movement integer
) RETURNS jsonb LANGUAGE plpgsql AS $groups$
BEGIN
  IF EXISTS (
    SELECT 1 FROM accounting.shipment_accounting_receipt s
    CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c
    WHERE s.id=shipment_id AND s.organization_id=org AND c->>'method'='weighted_average'
      AND c->>'account'=inventory_code AND c->'inventory_dimensions'=inventory_dimensions
  ) THEN
    RETURN accounting.weighted_freight_return_groups(org,shipment_id,line_source,inventory_code,
      inventory_dimensions,cutoff,before_entry,wms_line,incoming_movement);
  END IF;
  RETURN accounting.shipment_return_split_groups(org,shipment_id,line_source,inventory_code,
      inventory_dimensions,cutoff,before_entry);
END
$groups$;
