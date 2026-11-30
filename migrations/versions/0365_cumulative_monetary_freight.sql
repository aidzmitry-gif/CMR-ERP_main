CREATE FUNCTION accounting.cumulative_monetary_freight_legacy_entry()
RETURNS integer LANGUAGE sql IMMUTABLE AS $boundary$
    SELECT __LEGACY_ENTRY__;
$boundary$;

CREATE FUNCTION accounting.monetary_freight_sale_basis(
    org integer, graph jsonb, sale jsonb, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $basis$
DECLARE prior record; returned jsonb; stock jsonb; existing numeric; result jsonb := '{}';
BEGIN
    IF sale->>'priced' IS DISTINCT FROM 'true'
       OR before_entry<=accounting.cumulative_monetary_freight_legacy_entry() THEN
        RETURN result;
    END IF;
    FOR prior IN
        SELECT e.id AS entry_id,e.posting_date,d AS destination,a.return_line_id,a.admission_line_id,
               r.line_source, link.value_entry_id,v.entry_id AS actual_entry_id,
               v.account_code,v.dimensions::jsonb AS dimensions,v.quantity,v.amount,v.side
        FROM accounting.late_pool_package p
        JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=org
        CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'destinations') d
        JOIN accounting.monetary_return_admission_evidence a
          ON a.organization_id=org AND d->'monetary_admission_line_id'=to_jsonb(a.admission_line_id)
        JOIN accounting.shipment_return_accounting_line r ON r.id=a.return_line_id
        LEFT JOIN accounting.late_pool_inventory_value_link link ON link.package_id=p.id
          AND link.acquisition_entry_id=a.entry_id AND link.acquisition_line_id=a.line_id
        LEFT JOIN accounting.line v ON v.id=link.value_line_id
        WHERE p.organization_id=org AND (before_entry IS NULL OR e.id<before_entry)
          AND a.shipment_receipt_id=(sale->>'id')::integer
          AND r.original_lot=sale#>>'{dimensions,lot}' AND r.warehouse=sale#>>'{dimensions,warehouse}'
          AND r.sku_code=sale#>>'{dimensions,sku}'
    LOOP
        IF prior.posting_date>cutoff OR (prior.destination->>'kind'='inventory'
           AND prior.value_entry_id=prior.entry_id AND prior.actual_entry_id=prior.entry_id
           AND prior.account_code=prior.destination->>'account' AND prior.dimensions=prior.destination->'dimensions'
           AND prior.quantity IS NULL AND prior.side='debit' AND prior.amount>0
           AND prior.amount=(prior.destination->>'delta_byn')::numeric) IS NOT TRUE THEN
            RAISE EXCEPTION 'Previous monetary freight must precede the new cost and match its stock debit';
        END IF;
        SELECT item INTO returned FROM jsonb_array_elements(graph->'history') item
        WHERE item->>'kind'='return' AND item->'id'=to_jsonb(prior.return_line_id)
          AND item->>'parent_kind'='sale' AND item->'parent_id'=sale->'id'
          AND item->'parent_bucket'=sale->'bucket' AND item->>'line_source'=prior.line_source;
        SELECT item INTO stock FROM jsonb_array_elements(graph->'history') item
        WHERE item->>'kind'='stock' AND item->'id'=to_jsonb(prior.admission_line_id)
          AND item->>'parent_kind'='return' AND item->'parent_id'=returned->'id'
          AND item->'parent_bucket'=returned->'bucket';
        IF stock IS NULL OR (stock->>'quantity')::numeric<>(returned->>'quantity')::numeric
           OR EXISTS (
              SELECT 1 FROM jsonb_array_elements(graph->'history') item
              WHERE item->>'kind'='return' AND item->'parent_id'=sale->'id'
                AND item->'parent_bucket'=sale->'bucket' AND item->>'line_source'=prior.line_source
                AND item->'id'<>returned->'id'
           ) THEN
            RAISE EXCEPTION 'Prior monetary freight requires a single confirmed stock destination for sale line %',prior.line_source;
        END IF;
        existing := coalesce((result->>prior.line_source)::numeric,0);
        result := result||jsonb_build_object(prior.line_source,existing+prior.amount*100);
    END LOOP;
    RETURN result;
END $basis$;
