CREATE FUNCTION accounting.return_freight_after_cutoff(org integer, before_entry integer, cutoff date, shares jsonb)
RETURNS boolean LANGUAGE sql STABLE AS $cutoff$
    SELECT EXISTS (
        SELECT 1 FROM accounting.shipment_return_accounting_receipt r
        CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'quantity_origins') claim
        JOIN jsonb_array_elements(shares) s
          ON s->>'source_entry_id'=claim#>>'{origin,entry_id}'
         AND s->>'source_line_id'=claim#>>'{origin,line_id}'
        WHERE r.organization_id=org AND r.posting_date>cutoff
          AND (before_entry IS NULL OR r.anchor_entry_id<before_entry) AND (s->>'amount_byn')::numeric>0
    )
$cutoff$;

CREATE FUNCTION accounting.return_freight_destinations(
    org integer, shipment_key integer, purchase_entry integer, purchase_line integer,
    cutoff date, before_entry integer, base_cents numeric, new_cents numeric
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $route$
DECLARE current_history jsonb; known_history jsonb; projected jsonb; result jsonb;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM accounting.shipment_return_accounting_receipt r
        CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'quantity_origins') claim
        WHERE r.organization_id=org AND r.shipment_receipt_id=shipment_key
          AND (before_entry IS NULL OR r.anchor_entry_id<before_entry)
          AND (claim#>>'{origin,entry_id}')::integer=purchase_entry
          AND (claim#>>'{origin,line_id}')::integer=purchase_line
    ) THEN RETURN NULL; END IF;
    current_history := accounting.quantity_shipment_disposition(org,shipment_key,purchase_entry,purchase_line,cutoff,before_entry);
    known_history := accounting.quantity_shipment_disposition(
        org,shipment_key,purchase_entry,purchase_line,'infinity'::date,before_entry);
    IF current_history IS NULL OR current_history IS DISTINCT FROM known_history
       OR (current_history->>'pending_quantity')::numeric<>0 OR base_cents<>0 THEN
        RAISE EXCEPTION 'Late freight conflicts with a registered zero-cost customer return';
    END IF;
    projected := accounting.quantity_shipment_expense_distribution(
        org,shipment_key,purchase_entry,purchase_line,cutoff,before_entry,new_cents);
    WITH sales AS (
        SELECT (item->>'id')::integer AS receipt_id, part->>'account' AS account,part->'dimensions' AS dimensions,
               item->'inventory_dimensions' AS lot_dimensions,sum((part->>'cents')::numeric) AS cents
        FROM jsonb_array_elements(projected) item
        CROSS JOIN LATERAL jsonb_array_elements(item->'allocations') part
        WHERE item->>'kind'='sale'
        GROUP BY 1,2,3,4
    ), rows AS (
        SELECT jsonb_build_object('kind','shipment_split','identity',receipt_id,'account',account,'dimensions',dimensions,
            'inventory_dimensions',lot_dimensions,'return_origin_shipment_id',shipment_key,'booked',NULL::integer,
            'delta_byn',(cents*0.01)::numeric(20,2)::text) AS item
        FROM sales WHERE cents<>0
        UNION ALL
        SELECT jsonb_build_object('kind','return_inventory','account',item->'account','dimensions',item->'inventory_dimensions',
            'admission_line_id',item->'id','return_origin_shipment_id',shipment_key,
            'source_entry_id',purchase_entry,'source_line_id',purchase_line,
            'delta_byn',((item->>'cents')::numeric*0.01)::numeric(20,2)::text)
        FROM jsonb_array_elements(projected) item WHERE item->>'kind'='stock' AND (item->>'cents')::numeric<>0
    )
    SELECT coalesce(jsonb_agg(item ORDER BY item::text),'[]'::jsonb) INTO result FROM rows;
    IF (SELECT coalesce(sum((item->>'delta_byn')::numeric),0)*100 FROM jsonb_array_elements(result) item)<>new_cents THEN
        RAISE EXCEPTION 'Return freight cannot be posted without complete stock and sale destinations';
    END IF;
    RETURN result;
END $route$;

CREATE TABLE accounting.return_freight_value_link (
    package_id integer NOT NULL REFERENCES accounting.late_pool_package(id),
    value_line_id integer PRIMARY KEY REFERENCES accounting.line(id),
    admission_line_id integer NOT NULL REFERENCES accounting.quantity_return_fifo_source(admission_line_id),
    UNIQUE (package_id,admission_line_id)
);
CREATE INDEX return_freight_value_admission ON accounting.return_freight_value_link(admission_line_id);

CREATE FUNCTION accounting.verify_return_freight_links(target integer) RETURNS void
LANGUAGE plpgsql AS $links$
DECLARE p accounting.late_pool_package; e accounting.entry; link record; expected integer;
BEGIN
    SELECT * INTO STRICT p FROM accounting.late_pool_package WHERE id=target;
    SELECT count(*) INTO expected FROM jsonb_array_elements(p.calculation->'destinations') d
      WHERE d->>'kind'='return_inventory';
    IF expected<>(SELECT count(*) FROM accounting.return_freight_value_link WHERE package_id=p.id)
       OR (expected>0 AND p.calculation#>>'{document,expense_scope}' IS DISTINCT FROM 'itemized_inventory') THEN
        RAISE EXCEPTION 'Return freight inventory links are incomplete';
    END IF;
    IF expected=0 THEN RETURN; END IF;
    SELECT * INTO STRICT e FROM accounting.entry WHERE id=p.late_entry_id AND organization_id=p.organization_id;
    FOR link IN
        SELECT r.admission_line_id,l.*,
               accounting.read_quantity_return_fifo_source(p.organization_id,r.admission_line_id,e.posting_date,e.id) AS source
        FROM accounting.return_freight_value_link r JOIN accounting.line l ON l.id=r.value_line_id
        WHERE r.package_id=p.id
    LOOP
        IF link.source IS NULL OR link.entry_id<>e.id OR link.quantity IS NOT NULL OR link.side<>'debit'
           OR link.amount<=0 OR link.category<>'asset' OR link.cash OR link.currency<>'BYN'
           OR link.account_code IS DISTINCT FROM link.source->>'account'
           OR link.dimensions::jsonb IS DISTINCT FROM link.source->'inventory_dimensions'
           OR 1<>(SELECT count(*) FROM jsonb_array_elements(p.calculation->'destinations') d
                WHERE d->>'kind'='return_inventory' AND d->'admission_line_id'=to_jsonb(link.admission_line_id)
                  AND d->>'account'=link.account_code AND d->'dimensions'=link.dimensions::jsonb
                  AND (d->>'delta_byn')::numeric=link.amount) THEN
            RAISE EXCEPTION 'Return freight value line differs from the confirmed admission';
        END IF;
    END LOOP;
END $links$;

CREATE CONSTRAINT TRIGGER complete_return_freight_value_link
    AFTER INSERT ON accounting.return_freight_value_link DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION accounting.complete_late_pool_package();
CREATE TRIGGER immutable_return_freight_value_link
    BEFORE UPDATE OR DELETE OR TRUNCATE ON accounting.return_freight_value_link
    FOR EACH STATEMENT EXECUTE FUNCTION accounting.reject_late_pool_mutation();
