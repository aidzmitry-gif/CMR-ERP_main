CREATE FUNCTION accounting.weighted_freight_reversal_sale_slice(
    snapshot jsonb, origin jsonb, physical_source text, dims jsonb, wms_line integer, incoming_movement integer
) RETURNS jsonb LANGUAGE plpgsql AS $slice$
DECLARE first_unit numeric; last_unit numeric; shipped numeric; result jsonb; valid boolean;
BEGIN
    WITH slices AS (
        SELECT (slice.value->>'receipt_line_id')::integer AS receipt_line_id,
            (slice.value->>'source_movement_id')::integer AS source_movement_id,(slice.value->>'qty')::numeric AS qty,
            sum((slice.value->>'qty')::numeric) OVER (ORDER BY slice.position) AS through_qty,
            sum((slice.value->>'qty')::numeric) OVER () AS line_qty
        FROM jsonb_array_elements(snapshot#>'{act,snapshot,lines}') physical(value)
        CROSS JOIN LATERAL jsonb_array_elements(physical.value->'origin_slices') WITH ORDINALITY slice(value,position)
        JOIN wms.receipt_line incoming ON incoming.id=(slice.value->>'receipt_line_id')::integer
          AND incoming.batch_ref=dims->>'lot' AND incoming.sku_code=dims->>'sku'
        WHERE physical.value->>'source'=physical_source AND physical.value->>'warehouse'=dims->>'warehouse'
          AND physical.value->>'sku_code'=dims->>'sku'
    )
    SELECT through_qty-qty,through_qty,line_qty INTO STRICT first_unit,last_unit,shipped
    FROM slices WHERE receipt_line_id=wms_line AND source_movement_id=incoming_movement;

    WITH analytics AS (
        SELECT value->'account' AS account,value->'dimensions' AS dimensions,min(position) AS position,
            sum((value->>'quantity')::numeric) AS qty,
            sum((value->>'booked_cents')::numeric) AS booked,sum((value->>'projected_cents')::numeric) AS projected
        FROM jsonb_array_elements(origin->'parts') WITH ORDINALITY part(value,position)
        WHERE value->>'line_source'=physical_source GROUP BY 1,2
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
           jsonb_agg(jsonb_build_object('account',account,'dimensions',dimensions,'quantity',slice_qty::text,
               'original_cents',original_share,'adjusted_cents',adjusted_share) ORDER BY position)
    INTO valid,result FROM shares;
    IF valid IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'Weighted reversal does not cover the exact physical return slice';
    END IF;
    RETURN jsonb_build_object('full_quantity',last_unit-first_unit,'groups',result);
END
$slice$;

CREATE FUNCTION accounting.weighted_freight_reprice_return(
    org integer, sale jsonb, inventory_code text, site text, product text, stock_line integer
) RETURNS jsonb LANGUAGE plpgsql AS $reprice$
DECLARE ret record; origin jsonb; dims jsonb; slice jsonb; groups jsonb; published jsonb;
    before_book jsonb; after_book jsonb; before_fix jsonb; after_fix jsonb;
    start_qty numeric; end_qty numeric; full_qty numeric; old_cents numeric; new_cents numeric;
    movement accounting.line; expense accounting.line;
BEGIN
    SELECT l.*,r.shipment_receipt_id,r.anchor_entry_id,r.posting_date,r.snapshot::jsonb AS return_snapshot,
        s.snapshot::jsonb AS shipment_snapshot
    INTO STRICT ret FROM accounting.shipment_return_accounting_line l
    JOIN accounting.shipment_return_accounting_receipt r ON r.id=l.receipt_id AND r.organization_id=org
    JOIN accounting.shipment_accounting_receipt s ON s.id=r.shipment_receipt_id AND s.organization_id=org
    WHERE l.accounting_line_id=stock_line AND s.id=(sale->>'receipt_id')::integer
      AND l.warehouse=site AND l.sku_code=product AND r.anchor_entry_id>s.anchor_entry_id;

    PERFORM accounting.verify_split_return_journal(ret.receipt_id);
    SELECT item INTO STRICT origin FROM jsonb_array_elements(sale->'origins') item
    WHERE item#>>'{inventory_dimensions,lot}'=ret.original_lot
      AND item#>>'{inventory_dimensions,warehouse}'=ret.warehouse
      AND item#>>'{inventory_dimensions,sku}'=ret.sku_code;
    dims := origin->'inventory_dimensions';
    SELECT * INTO STRICT movement FROM accounting.line l WHERE l.id=stock_line
      AND l.entry_id=ret.accounting_entry_id AND l.account_code=inventory_code AND l.currency='BYN'
      AND l.side='debit' AND l.category='asset' AND NOT l.cash AND l.quantity=ret.quantity
      AND l.amount=ret.restored_cost_byn AND l.dimensions::jsonb=dims||jsonb_build_object(
          'lot',ret.internal_lot_id,'original_lot',ret.original_lot,'original_line_source',ret.line_source,
          'original_receipt_line_id',ret.receipt_line_id::text,'original_source_movement_id',ret.source_movement_id::text,
          'return_quality_line_id',ret.quality_line_id::text);

    slice := accounting.weighted_freight_reversal_sale_slice(ret.shipment_snapshot,origin,ret.line_source,
        dims,ret.receipt_line_id,ret.source_movement_id);
    full_qty := (slice->>'full_quantity')::numeric;
    SELECT coalesce(sum(l.quantity),0) INTO start_qty FROM accounting.shipment_return_accounting_receipt r
    JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=r.id
    WHERE r.organization_id=org AND r.shipment_receipt_id=ret.shipment_receipt_id
      AND r.posting_date<=ret.posting_date AND r.anchor_entry_id<ret.anchor_entry_id
      AND (l.line_source,l.original_lot,l.receipt_line_id,l.source_movement_id)=
          (ret.line_source,ret.original_lot,ret.receipt_line_id,ret.source_movement_id);
    end_qty := start_qty+ret.quantity;
    IF (0<=start_qty AND start_qty<end_qty AND end_qty<=full_qty) IS NOT TRUE THEN
        RAISE EXCEPTION 'Earlier weighted return exceeds the authenticated shipment slice';
    END IF;
    before_book := accounting.split_return_group_boundary(slice->'groups',start_qty,full_qty,'original_cents');
    after_book := accounting.split_return_group_boundary(slice->'groups',end_qty,full_qty,'original_cents');
    before_fix := accounting.split_return_group_boundary(slice->'groups',start_qty,full_qty,'adjusted_cents');
    after_fix := accounting.split_return_group_boundary(slice->'groups',end_qty,full_qty,'adjusted_cents');
    WITH shares AS (
        SELECT eb.item->'account' AS account,eb.item->'dimensions' AS dimensions,eb.position,
            (eb.item->>'amount_cents')::numeric-(bb.item->>'amount_cents')::numeric AS booked,
            (ef.item->>'amount_cents')::numeric-(bf.item->>'amount_cents')::numeric AS projected
        FROM jsonb_array_elements(after_book) WITH ORDINALITY eb(item,position)
        JOIN jsonb_array_elements(before_book) WITH ORDINALITY bb(item,position) USING(position)
        JOIN jsonb_array_elements(after_fix) WITH ORDINALITY ef(item,position) USING(position)
        JOIN jsonb_array_elements(before_fix) WITH ORDINALITY bf(item,position) USING(position)
    )
    SELECT jsonb_agg(jsonb_build_object('account',account,'dimensions',dimensions,'booked_cents',booked,
               'projected_cents',projected,'expense_cents',booked-projected) ORDER BY position),sum(booked),sum(projected)
    INTO groups,old_cents,new_cents FROM shares;
    IF old_cents IS DISTINCT FROM ret.restored_cost_byn*100
       OR old_cents IS DISTINCT FROM ret.original_cogs_byn*100 OR ret.late_cogs_byn IS DISTINCT FROM 0 THEN
        RAISE EXCEPTION 'Earlier weighted return does not match the book cost of this shipment slice';
    END IF;

    SELECT item->'groups' INTO published FROM jsonb_array_elements(ret.return_snapshot->'split_cogs') item
    WHERE item->'quality_line_id'=to_jsonb(ret.quality_line_id);
    IF published IS NULL THEN
        IF jsonb_array_length(groups)<>1 THEN
            RAISE EXCEPTION 'Earlier ordinary return has ambiguous expense analytics';
        END IF;
        SELECT * INTO STRICT expense FROM accounting.line l
        WHERE l.entry_id=movement.entry_id AND l.id>movement.id ORDER BY l.id LIMIT 1;
        IF (expense.account_code,expense.dimensions::jsonb,expense.amount,expense.side,expense.category,
            expense.currency,expense.cash) IS DISTINCT FROM
           (groups#>>'{0,account}',groups#>'{0,dimensions}',old_cents/100,'credit','expense','BYN',false)
           OR expense.quantity IS NOT NULL THEN
            RAISE EXCEPTION 'Earlier ordinary return was not credited to the exact shipment expense';
        END IF;
    ELSIF published IS DISTINCT FROM (
        SELECT jsonb_agg(jsonb_build_object('account',value->'account','dimensions',value->'dimensions',
            'original_byn',((value->>'booked_cents')::numeric/100)::numeric(20,2)::text,
            'adjusted_byn',((value->>'booked_cents')::numeric/100)::numeric(20,2)::text) ORDER BY position)
        FROM jsonb_array_elements(groups) WITH ORDINALITY g(value,position)
    ) THEN RAISE EXCEPTION 'Earlier split return does not match the original expense groups'; END IF;

    RETURN jsonb_build_object('source_line_id',stock_line,'source_entry_id',movement.entry_id,
        'return_receipt_id',ret.receipt_id,'quality_line_id',ret.quality_line_id,
        'shipment_receipt_id',ret.shipment_receipt_id,'expense_cents',old_cents-new_cents,'groups',groups);
END
$reprice$;

CREATE FUNCTION accounting.weighted_shipment_gross_reversal_sources(
    org integer, cutoff date, shipment_ids integer[]
) RETURNS jsonb LANGUAGE plpgsql AS $gross$
DECLARE item record; result jsonb := '[]'; verified integer[] := ARRAY[]::integer[]; delta numeric;
BEGIN
    FOR item IN
        SELECT e.id AS reversal_id,e.posting_date,o.id AS original_id,
            (p.calculation->>'expense_id')::integer AS expense_id,s.id AS shipment_id,s.anchor_entry_id
        FROM accounting.shipment_accounting_receipt s
        JOIN accounting.entry sale ON sale.id=s.anchor_entry_id AND sale.organization_id=org
        JOIN accounting.pool_expense_reversal rev ON rev.organization_id=s.organization_id
            AND s.anchor_entry_id<rev.entry_id
        JOIN accounting.entry e ON e.id=rev.entry_id AND e.organization_id=org AND e.posting_date<=cutoff
        JOIN accounting.entry o ON o.id=rev.original_entry_id AND o.organization_id=org
            AND (o.posting_date,o.id)<(sale.posting_date,sale.id)
        JOIN accounting.late_pool_package p ON p.late_entry_id=o.id AND p.organization_id=org
        WHERE s.organization_id=org AND s.id=ANY(shipment_ids)
          AND p.calculation->>'inventory_method'='weighted_average'
          AND EXISTS (
            SELECT 1 FROM jsonb_array_elements(p.calculation->'pools') pool
            JOIN jsonb_array_elements(s.snapshot::jsonb->'costs') cost ON
                (pool->>'account',pool->>'warehouse',pool->>'sku')=(cost->>'account',
                    cost#>>'{inventory_dimensions,warehouse}',cost#>>'{inventory_dimensions,sku}')
            WHERE cost->>'method'='weighted_average'
          )
        ORDER BY e.posting_date,e.id,s.id
    LOOP
        IF NOT item.reversal_id=ANY(verified) THEN
            PERFORM accounting.verify_pool_expense_reversal(item.reversal_id);
            verified := array_append(verified,item.reversal_id);
        END IF;
        SELECT sum((sale->>'projected_cents')::numeric-(sale->>'booked_cents')::numeric)
        INTO delta FROM jsonb_array_elements(accounting.weighted_freight_reversal_sale_history(
            org,item.original_id,item.posting_date,item.reversal_id,item.shipment_id)) sale;
        IF delta IS NULL THEN RAISE EXCEPTION 'Missing gross cost proof for the weighted shipment'; END IF;
        IF delta<>0 THEN
            result := result||jsonb_build_object('expense_id',item.expense_id,'expense_entry_id',item.original_id,
                'shipment_receipt_id',item.shipment_id,'shipment_entry_id',item.anchor_entry_id,
                'reversal_entry_id',item.reversal_id,'posting_date',item.posting_date::text,
                'amount_byn',(delta/100)::numeric(20,2)::text);
        END IF;
    END LOOP;
    RETURN result;
END
$gross$;

CREATE FUNCTION accounting.weighted_reversal_prior_return_groups(
    org integer, shipment_id integer, physical_source text, lot text, wms_line integer, incoming_movement integer,
    cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql AS $prior_groups$
DECLARE prior record; correction record; repriced jsonb := '{}'; prior_groups jsonb := '[]'; groups jsonb;
    verified integer[] := ARRAY[]::integer[]; result jsonb;
BEGIN
    FOR correction IN
        SELECT e.id AS reversal_id,prior_line.id AS prior_line_id,reprice.value AS proof
        FROM accounting.pool_expense_reversal rev
        JOIN accounting.entry e ON e.id=rev.entry_id AND e.organization_id=org AND e.posting_date<=cutoff
            AND (before_entry IS NULL OR e.id<before_entry)
        CROSS JOIN LATERAL jsonb_array_elements(rev.basis::jsonb->'repriced_returns') reprice(value)
        JOIN accounting.shipment_return_accounting_receipt r ON r.id=(reprice.value->>'return_receipt_id')::integer
            AND r.organization_id=org AND r.shipment_receipt_id=shipment_id AND r.anchor_entry_id<e.id
            AND r.posting_date<=e.posting_date
        JOIN accounting.shipment_return_accounting_line prior_line ON prior_line.receipt_id=r.id
            AND prior_line.quality_line_id=(reprice.value->>'quality_line_id')::integer
            AND prior_line.accounting_line_id=(reprice.value->>'source_line_id')::integer
            AND prior_line.accounting_entry_id=(reprice.value->>'source_entry_id')::integer
            AND (prior_line.line_source,prior_line.original_lot,prior_line.receipt_line_id,prior_line.source_movement_id)
                =(physical_source,lot,wms_line,incoming_movement)
        WHERE rev.organization_id=org AND rev.basis->>'method'='weighted_average'
          AND reprice.value->'shipment_receipt_id'=to_jsonb(shipment_id)
        ORDER BY e.posting_date,e.id,prior_line.id
    LOOP
        IF NOT correction.reversal_id=ANY(verified) THEN
            PERFORM accounting.verify_pool_expense_reversal(correction.reversal_id);
            verified := array_append(verified,correction.reversal_id);
        END IF;
        IF repriced ? correction.prior_line_id::text THEN
            RAISE EXCEPTION 'One weighted return must have one verified repricing history';
        END IF;
        repriced := repriced||jsonb_build_object(correction.prior_line_id::text,correction.proof->'groups');
    END LOOP;
    IF repriced='{}'::jsonb THEN RETURN NULL; END IF;

    FOR prior IN
        SELECT l.id AS line_id,r.id AS receipt_id,r.snapshot::jsonb AS snapshot,l.quality_line_id
        FROM accounting.shipment_return_accounting_receipt r
        JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=r.id
        WHERE r.organization_id=org AND r.shipment_receipt_id=shipment_id AND r.posting_date<=cutoff
          AND (before_entry IS NULL OR r.anchor_entry_id<before_entry)
          AND (l.line_source,l.original_lot,l.receipt_line_id,l.source_movement_id)=
              (physical_source,lot,wms_line,incoming_movement)
        ORDER BY r.posting_date,r.anchor_entry_id,l.id
    LOOP
        IF repriced ? prior.line_id::text THEN
            SELECT jsonb_agg(jsonb_build_object('account',value->'account','dimensions',value->'dimensions',
                'original_byn',(value->>'booked_cents')::numeric/100,
                'adjusted_byn',(value->>'projected_cents')::numeric/100))
            INTO groups FROM jsonb_array_elements(repriced->prior.line_id::text);
        ELSE
            PERFORM accounting.verify_split_return_journal(prior.receipt_id);
            SELECT item->'groups' INTO STRICT groups FROM jsonb_array_elements(prior.snapshot->'split_cogs') item
            WHERE item->'quality_line_id'=to_jsonb(prior.quality_line_id);
        END IF;
        IF jsonb_typeof(groups) IS DISTINCT FROM 'array' OR jsonb_array_length(groups)=0 THEN
            RAISE EXCEPTION 'Missing analytical groups of the earlier weighted return';
        END IF;
        prior_groups := prior_groups||groups;
    END LOOP;

    SELECT jsonb_agg(jsonb_build_object('account',account,'dimensions',dimensions,
        'original_byn',original_byn::numeric(20,2)::text,'adjusted_byn',adjusted_byn::numeric(20,2)::text)
        ORDER BY account,dimensions) INTO result
    FROM (
        SELECT value->'account' AS account,value->'dimensions' AS dimensions,
            sum((value->>'original_byn')::numeric) AS original_byn,sum((value->>'adjusted_byn')::numeric) AS adjusted_byn
        FROM jsonb_array_elements(prior_groups) GROUP BY 1,2
    ) sums;
    RETURN result;
END
$prior_groups$;
