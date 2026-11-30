CREATE FUNCTION accounting.quantity_shipment_expense_distribution(
    org integer, shipment_id integer, purchase_entry integer, purchase_line integer,
    through_date date, before_token integer, shipment_cents numeric
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $freight$
DECLARE
    graph jsonb; node jsonb; child jsonb; children jsonb; sale_snapshot jsonb;
    incoming jsonb := '{}'; destinations jsonb := '[]';
    node_key text; child_key text; inventory_code text; quantity numeric; cents numeric;
    part record; allocation jsonb; transferred numeric; consumed numeric; issued numeric;
    before_cents numeric; after_cents numeric; remaining_cents numeric; retained jsonb;
    distributed numeric; matched integer;
BEGIN
    IF shipment_cents IS NULL OR shipment_cents<0 OR shipment_cents>=1e20
       OR shipment_cents<>trunc(shipment_cents) THEN
        RAISE EXCEPTION 'Late freight requires exact nonnegative integer cents';
    END IF;
    graph := accounting.quantity_shipment_disposition(org,shipment_id,purchase_entry,purchase_line,through_date,before_token);
    IF graph IS NULL THEN RETURN NULL; END IF;
    inventory_code := graph->>'account';
    incoming := jsonb_build_object(concat_ws(':','sale',shipment_id,0),shipment_cents);

    FOR node IN SELECT value FROM jsonb_array_elements(graph->'history')
    LOOP
        node_key := concat_ws(':',node->>'kind',node->>'id',node->>'bucket');
        cents := (incoming->>node_key)::numeric;
        IF cents IS NULL OR cents<0 THEN RAISE EXCEPTION 'Missing confirmed freight source in return history'; END IF;
        incoming := incoming-node_key;
        quantity := (node->>'quantity')::numeric;
        SELECT coalesce(jsonb_agg(child_event ORDER BY ordinal),'[]'::jsonb) INTO children
        FROM jsonb_array_elements(graph->'history') WITH ORDINALITY h(child_event,ordinal)
        WHERE child_event->'parent_kind'=node->'kind' AND child_event->'parent_id'=node->'id'
          AND child_event->'parent_bucket'=node->'bucket';

        IF node->>'kind'='sale' THEN
            SELECT r.snapshot::jsonb INTO STRICT sale_snapshot FROM accounting.shipment_accounting_receipt r
              WHERE r.organization_id=org AND r.id=(node->>'id')::integer;
            issued := 0;
            matched := 0;
            FOR part IN
                WITH ordered AS (
                    SELECT ordinal, item->>'line_source' AS line_source,item->>'expense_account' AS account,
                           item->'expense_dimensions' AS dimensions,(item->>'quantity')::numeric AS qty,
                           (item->>'cost_byn')::numeric AS booked
                    FROM jsonb_array_elements(sale_snapshot->'mapping') WITH ORDINALITY m(item,ordinal)
                    JOIN jsonb_array_elements(sale_snapshot#>'{act,snapshot,lines}') physical
                      ON physical->>'source'=item->>'line_source'
                    WHERE item->>'account'=inventory_code AND item->>'lot'=node#>>'{dimensions,lot}'
                      AND physical->>'warehouse'=node#>>'{dimensions,warehouse}'
                      AND physical->>'sku_code'=node#>>'{dimensions,sku}'
                ), prefixes AS (
                    SELECT *, sum(qty) OVER (ORDER BY ordinal) AS upto FROM ordered
                ), groups AS (
                    SELECT line_source,account,dimensions,min(ordinal) AS first_order,sum(qty) AS qty,
                           sum(div(cents*upto,quantity)-div(cents*(upto-qty),quantity)) AS share,
                           bool_and(qty>0 AND booked=0 AND account ~ '^90[.]4([.]|$)'
                                    AND jsonb_typeof(dimensions)='object') AS verified
                    FROM prefixes GROUP BY line_source,account,dimensions
                )
                SELECT line_source,sum(qty) AS qty,sum(share) AS share,bool_and(verified IS TRUE) AS verified,
                       jsonb_agg(jsonb_build_object('account',account,'dimensions',dimensions,
                            'adjusted_cents',share) ORDER BY first_order) AS allocations
                FROM groups GROUP BY line_source ORDER BY min(first_order)
            LOOP
                IF part.verified IS NOT TRUE THEN RAISE EXCEPTION 'Invalid expense analytics for verified sale'; END IF;
                issued := issued+part.qty;
                consumed := 0;
                before_cents := 0;
                FOR child IN SELECT value FROM jsonb_array_elements(children) WHERE value->>'line_source'=part.line_source
                LOOP
                    matched := matched+1;
                    consumed := consumed+(child->>'quantity')::numeric;
                    IF consumed>part.qty THEN RAISE EXCEPTION 'Return exceeds its exact physical sale line'; END IF;
                    after_cents := accounting.round_itemized_cost(part.share,consumed,part.qty);
                    child_key := concat_ws(':',child->>'kind',child->>'id',child->>'bucket');
                    incoming := incoming||jsonb_build_object(child_key,after_cents-before_cents);
                    before_cents := after_cents;
                END LOOP;
                IF consumed<part.qty THEN
                    retained := '[]';
                    FOR allocation IN
                        SELECT original||jsonb_build_object('cents',
                                (original->>'adjusted_cents')::numeric-(used->>'amount_cents')::numeric)
                        FROM jsonb_array_elements(part.allocations) WITH ORDINALITY g(original,n)
                        JOIN jsonb_array_elements(accounting.split_return_group_boundary(
                            part.allocations,consumed,part.qty,'adjusted_cents'
                        )) WITH ORDINALITY u(used,n) USING (n)
                        ORDER BY n
                    LOOP
                        retained := retained||jsonb_build_array(allocation-'adjusted_cents');
                    END LOOP;
                    destinations := destinations||jsonb_build_array(jsonb_build_object(
                        'kind','sale','id',node->'id','line_source',part.line_source,'inventory_dimensions',node->'dimensions',
                        'quantity',(part.qty-consumed)::text,'cents',part.share-before_cents,'allocations',retained));
                END IF;
            END LOOP;
            IF issued<>quantity OR matched<>jsonb_array_length(children) THEN
                RAISE EXCEPTION 'Expense quantities differ from verified physical sale lines';
            END IF;
        ELSE
            remaining_cents := cents;
            FOR child IN SELECT value FROM jsonb_array_elements(children)
            LOOP
                consumed := (child->>'quantity')::numeric;
                IF consumed<=0 OR consumed>quantity THEN
                    RAISE EXCEPTION 'Expense allocation exceeds return lot quantity';
                END IF;
                transferred := accounting.round_itemized_cost(remaining_cents,consumed,quantity);
                child_key := concat_ws(':',child->>'kind',child->>'id',child->>'bucket');
                incoming := incoming||jsonb_build_object(child_key,transferred);
                quantity := quantity-consumed;
                remaining_cents := remaining_cents-transferred;
            END LOOP;
            IF quantity>0 THEN
                destinations := destinations||jsonb_build_array(jsonb_build_object(
                    'kind',node->'kind','id',node->'id','account',inventory_code,'inventory_dimensions',node->'dimensions',
                    'quantity',quantity::text,'cents',remaining_cents));
            END IF;
        END IF;
    END LOOP;
    SELECT coalesce(sum((row->>'cents')::numeric),0) INTO distributed FROM jsonb_array_elements(destinations) row;
    IF incoming<>'{}'::jsonb OR distributed<>shipment_cents THEN
        RAISE EXCEPTION 'Late freight destinations do not conserve shipment cents';
    END IF;
    RETURN destinations;
END $freight$;
