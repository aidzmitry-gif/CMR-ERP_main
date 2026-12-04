CREATE FUNCTION accounting.weighted_reversal_return_sources(
    org integer, shipment_id integer, line_source text, inventory_code text, inventory_dimensions jsonb,
    cutoff date, before_entry integer, wms_line integer, incoming_movement integer
) RETURNS jsonb LANGUAGE plpgsql AS $sources$
DECLARE
    r accounting.shipment_accounting_receipt; fix record; sale jsonb; origin jsonb; parts jsonb;
    result jsonb := '[]'; first_unit numeric; last_unit numeric; shipped numeric; valid boolean;
    site text := inventory_dimensions->>'warehouse'; product text := inventory_dimensions->>'sku';
BEGIN
    SELECT * INTO STRICT r FROM accounting.shipment_accounting_receipt
    WHERE id=shipment_id AND organization_id=org;
    FOR fix IN
        SELECT e.id AS reversal_id,e.posting_date,o.id AS original_id,
               (p.calculation->>'expense_id')::integer AS expense_id
        FROM accounting.pool_expense_reversal rev
        JOIN accounting.entry e ON e.id=rev.entry_id AND e.organization_id=org
        JOIN accounting.entry o ON o.id=rev.original_entry_id AND o.organization_id=org
        JOIN accounting.entry anchor ON anchor.id=r.anchor_entry_id AND anchor.organization_id=org
        JOIN accounting.late_pool_package p ON p.late_entry_id=o.id AND p.organization_id=org
        WHERE rev.organization_id=org AND p.calculation->>'inventory_method'='weighted_average'
          AND e.posting_date<=cutoff AND (before_entry IS NULL OR e.id<before_entry)
          AND (o.posting_date,o.id)<(anchor.posting_date,anchor.id) AND r.anchor_entry_id<e.id
          AND EXISTS (
              SELECT 1 FROM jsonb_array_elements(p.calculation->'pools') pool
              WHERE (pool->>'account',pool->>'warehouse',pool->>'sku')=(inventory_code,site,product)
          )
        ORDER BY e.posting_date,e.id
    LOOP
        PERFORM accounting.verify_pool_expense_reversal(fix.reversal_id);
        SELECT item INTO STRICT sale FROM jsonb_array_elements(accounting.weighted_freight_reversal_sale_history(
            org,fix.original_id,fix.posting_date,fix.reversal_id,r.id)) item
        WHERE item->>'inventory_account'=inventory_code
          AND EXISTS (SELECT 1 FROM jsonb_array_elements(item->'origins') source
                      WHERE source->'inventory_dimensions'=inventory_dimensions);
        SELECT item INTO STRICT origin FROM jsonb_array_elements(sale->'origins') item
        WHERE item->'inventory_dimensions'=inventory_dimensions;
        WITH slices AS (
            SELECT (slice.value->>'receipt_line_id')::integer AS receipt_line_id,
                (slice.value->>'source_movement_id')::integer AS source_movement_id,(slice.value->>'qty')::numeric AS qty,
                sum((slice.value->>'qty')::numeric) OVER (ORDER BY slice.position) AS through_qty,
                sum((slice.value->>'qty')::numeric) OVER () AS line_qty
            FROM jsonb_array_elements(r.snapshot::jsonb#>'{act,snapshot,lines}') physical(value)
            CROSS JOIN LATERAL jsonb_array_elements(physical.value->'origin_slices')
                WITH ORDINALITY slice(value,position)
            JOIN wms.receipt_line incoming ON incoming.id=(slice.value->>'receipt_line_id')::integer
              AND incoming.batch_ref=inventory_dimensions->>'lot' AND incoming.sku_code=product
            WHERE physical.value->>'source'=line_source AND physical.value->>'warehouse'=site
              AND physical.value->>'sku_code'=product
        )
        SELECT through_qty-qty,through_qty,line_qty INTO STRICT first_unit,last_unit,shipped
        FROM slices WHERE receipt_line_id=wms_line AND source_movement_id=incoming_movement;

        WITH analytics AS (
            SELECT value->'account' AS account,value->'dimensions' AS dimensions,min(position) AS position,
                sum((value->>'quantity')::numeric) AS qty,
                sum((value->>'booked_cents')::numeric) AS booked,sum((value->>'projected_cents')::numeric) AS projected
            FROM jsonb_array_elements(origin->'parts') WITH ORDINALITY part(value,position)
            WHERE value->>'line_source'=line_source GROUP BY 1,2
        ), bounds AS (
            SELECT analytics.*,sum(qty) OVER (ORDER BY position) AS qty_end,
                sum(booked) OVER (ORDER BY position) AS booked_end,
                sum(projected) OVER (ORDER BY position) AS projected_end,
                sum(booked) OVER () AS booked_total,sum(projected) OVER () AS projected_total
            FROM analytics
        ), shares AS (
            SELECT bounds.*,greatest(0,least(qty_end,last_unit)-greatest(qty_end-qty,first_unit)) AS slice_qty,
                greatest(0,least(booked_end,div(booked_total*last_unit,shipped))
                  -greatest(booked_end-booked,div(booked_total*first_unit,shipped))) AS original_share,
                greatest(0,least(projected_end,div(projected_total*last_unit,shipped))
                  -greatest(projected_end-projected,div(projected_total*first_unit,shipped))) AS adjusted_share
            FROM bounds
        )
        SELECT sum(qty)=shipped AND sum(slice_qty)=last_unit-first_unit
                 AND bool_and(least(original_share,adjusted_share)>=0),
            CASE WHEN bool_or(original_share<>adjusted_share) THEN jsonb_agg(jsonb_build_object(
                'account',account,'dimensions',dimensions,'quantity',slice_qty::text,
                'original_byn',(original_share/100)::numeric(20,2)::text,
                'delta_byn',((adjusted_share-original_share)/100)::numeric(20,2)::text
            ) ORDER BY position) END
        INTO valid,parts FROM shares;
        IF valid IS DISTINCT FROM true THEN
            RAISE EXCEPTION 'Weighted reversal does not cover the exact physical return slice';
        END IF;
        IF parts IS NOT NULL THEN
            result := result||jsonb_build_object('expense_entry_id',fix.reversal_id,'expense_id',fix.expense_id,
                'posting_date',fix.posting_date::text,'weighted_reversal_of',fix.original_id,'parts',parts);
        END IF;
    END LOOP;
    RETURN result;
END
$sources$;
