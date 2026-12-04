CREATE FUNCTION accounting.weighted_freight_reversal_prior_return(
    org integer, expense_entry integer, return_line integer
) RETURNS jsonb LANGUAGE plpgsql AS $prior_return$
DECLARE
    ret record; dims jsonb; sources jsonb; basis jsonb; published jsonb; layers jsonb;
    q0 numeric; q1 numeric; full_qty numeric; a0 jsonb; a1 jsonb; b0 jsonb; b1 jsonb;
    result_groups jsonb; removed numeric; ok boolean;
BEGIN
    SELECT r.id AS receipt_id,r.shipment_receipt_id,r.anchor_entry_id,r.posting_date,r.snapshot::jsonb AS snapshot,
           l.id AS return_row_id,l.quality_line_id,l.quantity,l.line_source,l.original_lot,l.warehouse,l.sku_code,
           l.receipt_line_id,l.source_movement_id,l.restored_cost_byn,stock.entry_id AS return_entry_id,
           stock.account_code,stock.dimensions::jsonb AS stock_dims,s.anchor_entry_id AS shipment_entry_id,
           s.snapshot::jsonb AS shipment_snapshot,p.id AS package_id
    INTO STRICT ret
    FROM accounting.shipment_return_accounting_line l
    JOIN accounting.shipment_return_accounting_receipt r ON r.id=l.receipt_id AND r.organization_id=org
    JOIN accounting.line stock ON stock.id=l.accounting_line_id AND stock.entry_id=l.accounting_entry_id
    JOIN accounting.shipment_accounting_receipt s ON s.id=r.shipment_receipt_id AND s.organization_id=org
    JOIN accounting.entry sale ON sale.id=s.anchor_entry_id AND sale.organization_id=org
    JOIN accounting.entry fee ON fee.id=expense_entry AND fee.organization_id=org
    JOIN accounting.late_pool_package p ON p.late_entry_id=fee.id AND p.organization_id=org
    JOIN accounting.source_control ctl ON ctl.organization_id=org AND ctl.source=fee.source
        AND ctl.version=fee.source_version AND ctl.entry_id=fee.id
    WHERE l.accounting_line_id=return_line AND stock.side='debit' AND stock.category='asset'
      AND stock.currency='BYN' AND NOT stock.cash AND stock.quantity=l.quantity AND stock.amount=l.restored_cost_byn
      AND sale.id<fee.id AND fee.id<r.anchor_entry_id AND sale.posting_date<=fee.posting_date AND fee.posting_date<=r.posting_date;
    PERFORM accounting.verify_split_return_journal(ret.receipt_id);
    SELECT c->'inventory_dimensions' INTO STRICT dims FROM jsonb_array_elements(ret.shipment_snapshot->'costs') c
    WHERE c->>'method'='weighted_average' AND c->>'account'=ret.account_code
      AND c#>>'{inventory_dimensions,lot}'=ret.original_lot AND c#>>'{inventory_dimensions,warehouse}'=ret.warehouse
      AND c#>>'{inventory_dimensions,sku}'=ret.sku_code;
    sources:=accounting.weighted_freight_return_sources(org,ret.shipment_receipt_id,ret.line_source,ret.account_code,dims,
        ret.posting_date,ret.anchor_entry_id,ret.receipt_line_id,ret.source_movement_id);
    IF NOT EXISTS (SELECT 1 FROM jsonb_array_elements(sources) s WHERE s->'expense_entry_id'=to_jsonb(expense_entry)) THEN
        RETURN jsonb_build_object('source_entry_id',ret.return_entry_id,'source_line_id',return_line,
                                  'expense_cents',0,'groups','[]'::jsonb);
    END IF;
    SELECT item->'groups' INTO STRICT published FROM jsonb_array_elements(ret.snapshot->'split_cogs') item
    WHERE item->'quality_line_id'=to_jsonb(ret.quality_line_id);
    IF (sources -> -1 -> 'expense_entry_id') IS DISTINCT FROM to_jsonb(expense_entry)
       OR (SELECT count(*) FROM jsonb_array_elements(sources) s WHERE s->'expense_entry_id'=to_jsonb(expense_entry))<>1 THEN
        RAISE EXCEPTION 'Weighted reversal needs the latest contributing freight of the exact return slice';
    END IF;
    basis:=accounting.weighted_freight_return_groups(org,ret.shipment_receipt_id,ret.line_source,ret.account_code,dims,
        ret.posting_date,ret.anchor_entry_id,ret.receipt_line_id,ret.source_movement_id);
    full_qty:=(basis->>'full_quantity')::numeric;
    SELECT jsonb_agg(jsonb_build_object('account',g.v->'account','dimensions',g.v->'dimensions',
               'original_cents',(g.v->>'adjusted_cents')::numeric-(t.v->>'delta_byn')::numeric*100,
               'adjusted_cents',(g.v->>'adjusted_cents')::numeric) ORDER BY g.n),
           bool_and(g.v->'account'=t.v->'account' AND g.v->'dimensions'=t.v->'dimensions')
    INTO layers,ok FROM jsonb_array_elements(basis->'groups') WITH ORDINALITY g(v,n)
    JOIN jsonb_array_elements(sources -> -1 -> 'parts') WITH ORDINALITY t(v,n) USING(n);
    IF ok IS DISTINCT FROM true OR jsonb_array_length(layers)<>jsonb_array_length(basis->'groups')
       OR jsonb_array_length(layers)<>jsonb_array_length(sources -> -1 -> 'parts')
       OR jsonb_array_length(layers)<>jsonb_array_length(published) THEN
        RAISE EXCEPTION 'Weighted reversal analytical groups differ from the target and posted return';
    END IF;
    SELECT coalesce(sum(l.quantity),0) INTO q0 FROM accounting.shipment_return_accounting_receipt h
    JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
    WHERE h.organization_id=org AND h.shipment_receipt_id=ret.shipment_receipt_id
      AND h.posting_date<=ret.posting_date AND h.anchor_entry_id<ret.anchor_entry_id
      AND (l.line_source,l.original_lot,l.receipt_line_id,l.source_movement_id)=
          (ret.line_source,ret.original_lot,ret.receipt_line_id,ret.source_movement_id);
    q1:=q0+ret.quantity;
    IF (full_qty>=q1 AND q1>q0 AND q0>=0) IS NOT TRUE THEN
        RAISE EXCEPTION 'Weighted reversal exceeds its returned receipt slice';
    END IF;
    a0:=accounting.split_return_group_boundary(layers,q0,full_qty,'original_cents');
    a1:=accounting.split_return_group_boundary(layers,q1,full_qty,'original_cents');
    b0:=accounting.split_return_group_boundary(layers,q0,full_qty,'adjusted_cents');
    b1:=accounting.split_return_group_boundary(layers,q1,full_qty,'adjusted_cents');
    WITH partial AS (
        SELECT p.n,p.v,(a_end.v->>'amount_cents')::numeric-(a_start.v->>'amount_cents')::numeric AS without_target,
               (b_end.v->>'amount_cents')::numeric-(b_start.v->>'amount_cents')::numeric AS with_target,
               b_end.v->'account'=p.v->'account' AND b_end.v->'dimensions'=p.v->'dimensions' AS same_group
        FROM jsonb_array_elements(published) WITH ORDINALITY p(v,n)
        JOIN jsonb_array_elements(a0) WITH ORDINALITY a_start(v,n) USING(n)
        JOIN jsonb_array_elements(a1) WITH ORDINALITY a_end(v,n) USING(n)
        JOIN jsonb_array_elements(b0) WITH ORDINALITY b_start(v,n) USING(n)
        JOIN jsonb_array_elements(b1) WITH ORDINALITY b_end(v,n) USING(n)
    )
    SELECT jsonb_agg(jsonb_build_object('account',v->'account','dimensions',v->'dimensions',
               'expense_cents',with_target-without_target) ORDER BY n),sum(with_target-without_target),
           bool_and(same_group AND with_target=(v->>'adjusted_byn')::numeric*100)
               AND sum(with_target)=ret.restored_cost_byn*100
    INTO result_groups,removed,ok FROM partial;
    IF ok IS DISTINCT FROM true THEN RAISE EXCEPTION 'Weighted reversal differs from the verified return journal'; END IF;
    RETURN jsonb_build_object('expense_entry_id',expense_entry,'expense_package_id',ret.package_id,
        'shipment_receipt_id',ret.shipment_receipt_id,'shipment_entry_id',ret.shipment_entry_id,
        'return_receipt_id',ret.receipt_id,'return_row_id',ret.return_row_id,'quality_line_id',ret.quality_line_id,
        'source_entry_id',ret.return_entry_id,'source_line_id',return_line,'receipt_line_id',ret.receipt_line_id,
        'source_movement_id',ret.source_movement_id,'line_source',ret.line_source,'account',ret.account_code,
        'dimensions',ret.stock_dims,'quantity',ret.quantity,'expense_cents',removed,'groups',result_groups);
END
$prior_return$;

CREATE FUNCTION accounting.weighted_freight_reversal_stock(
    org integer, inventory_code text, site text, product text, cutoff date, before_entry integer,
    expense_cents numeric
) RETURNS jsonb LANGUAGE plpgsql AS $stock$
DECLARE
    available jsonb; total_cents numeric; pool_quantity numeric; invalid boolean; result jsonb;
BEGIN
    WITH ledger AS MATERIALIZED (
        SELECT e.id AS entry_id,e.posting_date,e.operation,l.id AS line_id,l.side,l.quantity,
               l.amount,l.dimensions::jsonb AS dimensions,l.currency,l.category,l.cash
        FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
        WHERE e.organization_id=org AND e.posting_date<=cutoff
          AND (before_entry IS NULL OR e.id<before_entry) AND l.account_code=inventory_code
          AND l.dimensions->>'warehouse'=site AND l.dimensions->>'sku'=product
    ), balances AS (
        SELECT dimensions,coalesce(sum(CASE side WHEN 'debit' THEN quantity ELSE -quantity END),0) AS qty,
               sum(CASE side WHEN 'debit' THEN amount ELSE -amount END)*100 AS cents,
               min(entry_id) FILTER (WHERE side='debit' AND quantity>0) AS source_entry_id,
               min(line_id) FILTER (WHERE side='debit' AND quantity>0) AS source_line_id,
               count(*) FILTER (WHERE side='debit' AND quantity>0) AS stock_debits,
               bool_and(currency='BYN' AND category='asset' AND NOT cash AND side IN ('debit','credit')
                        AND nullif(dimensions->>'lot','') IS NOT NULL) AS valid
        FROM ledger GROUP BY dimensions
    )
    SELECT coalesce(jsonb_agg(jsonb_build_object('entry',line.entry_id,'line',line.line_id,
               'dimensions',b.dimensions,'qty',b.qty) ORDER BY line.posting_date,line.entry_id,line.line_id)
               FILTER (WHERE b.qty>0),'[]'::jsonb),
           coalesce(sum(b.qty),0),coalesce(sum(b.cents),0),
           coalesce(bool_or(b.valid IS NOT TRUE OR b.qty<0 OR
               (b.qty>0 AND (b.stock_debits<>1 OR line.entry_id IS NULL
                            OR line.operation NOT IN ('inventory_purchase','customer_return')))),false)
    INTO available,pool_quantity,total_cents,invalid
    FROM balances b LEFT JOIN ledger line ON line.line_id=b.source_line_id AND line.entry_id=b.source_entry_id;
    IF invalid OR least(total_cents,total_cents-expense_cents)<0
       OR (pool_quantity=0 AND (total_cents<>0 OR expense_cents<>0))
       OR trunc(expense_cents) IS DISTINCT FROM expense_cents THEN
        RAISE EXCEPTION 'Weighted reversal lacks a book value and an exact surviving inventory origin';
    END IF;
    SELECT coalesce(jsonb_agg(jsonb_build_object('kind','inventory','account',inventory_code,
        'source_entry_id',value->'entry','source_line_id',value->'line','dimensions',value->'dimensions',
        'side',CASE WHEN delta>0 THEN 'credit' ELSE 'debit' END,
        'amount_byn',(abs(delta)/100)::numeric(20,2)::text) ORDER BY position),'[]'::jsonb)
    INTO result FROM (
        SELECT value,position,(value->>'before')::numeric-(value->>'after')::numeric AS delta
        FROM jsonb_array_elements(accounting.redistribute_itemized_pool(
            available,total_cents,total_cents-expense_cents,'')) WITH ORDINALITY AS layer(value,position)
    ) shares WHERE delta<>0;
    IF expense_cents IS DISTINCT FROM (
        SELECT coalesce(sum((value->>'amount_byn')::numeric*100*
               CASE value->>'side' WHEN 'credit' THEN 1 ELSE -1 END),0)
        FROM jsonb_array_elements(result)
    ) THEN RAISE EXCEPTION 'Weighted reversal inventory lines do not conserve the book adjustment'; END IF;
    RETURN result;
END
$stock$;

CREATE FUNCTION accounting.weighted_freight_reversal_sale(
    org integer, shipment_id integer, inventory_code text, site text, product text, released_value_cents numeric
) RETURNS jsonb LANGUAGE plpgsql AS $sale$
DECLARE
    r accounting.shipment_accounting_receipt; anchor accounting.entry; saved jsonb;
    pool_qty numeric; pool_cents numeric; issue_qty numeric; original_cents numeric;
    projected_cents numeric; stored_cents numeric; origins jsonb; valid boolean;
BEGIN
    SELECT * INTO STRICT r FROM accounting.shipment_accounting_receipt
    WHERE id=shipment_id AND organization_id=org;
    SELECT * INTO STRICT anchor FROM accounting.entry
    WHERE id=r.anchor_entry_id AND organization_id=org AND source=r.source
      AND operation='inventory_sale' AND source_version=1;
    saved := r.snapshot::jsonb;
    IF NOT starts_with(r.source,'wms:physical-shipment:')
       OR r.command->>'cost_allocation' IS DISTINCT FROM 'cumulative_floor_last'
       OR r.command->>'format'='fx-shipment-v1'
       OR released_value_cents IS NULL OR released_value_cents::text IN ('NaN','Infinity','-Infinity')
       OR released_value_cents<>trunc(released_value_cents) THEN
        RAISE EXCEPTION 'Weighted reversal needs a native shipment and a value expressed in cents';
    END IF;
    PERFORM accounting.validate_weighted_shipment_costs(r.id);
    SELECT min((cost->>'book_quantity')::numeric),min((cost->>'book_value_byn')::numeric*100),
           sum((cost->>'issue_quantity')::numeric),sum((cost->>'issue_cost_byn')::numeric*100)
    INTO pool_qty,pool_cents,issue_qty,stored_cents
    FROM jsonb_array_elements(saved->'costs') cost
    WHERE cost->>'method'='weighted_average' AND cost->>'account'=inventory_code
      AND cost#>>'{inventory_dimensions,warehouse}'=site AND cost#>>'{inventory_dimensions,sku}'=product;
    IF (issue_qty>0 AND issue_qty<=pool_qty AND pool_cents>=0 AND pool_cents>=released_value_cents) IS NOT TRUE THEN
        RAISE EXCEPTION 'Weighted reversal has an incomplete valuation pool';
    END IF;
    original_cents := accounting.round_itemized_cost(pool_cents,issue_qty,pool_qty);
    projected_cents := accounting.round_itemized_cost(pool_cents-released_value_cents,issue_qty,pool_qty);
    IF original_cents IS DISTINCT FROM stored_cents THEN
        RAISE EXCEPTION 'Weighted reversal differs from the original booked shipment cost';
    END IF;
    WITH selected AS (
        SELECT e.posting_date,e.id AS entry_id,l.id AS line_id,cost->'inventory_dimensions' AS dimensions,
               (cost->>'issue_quantity')::numeric AS qty,(cost->>'issue_cost_byn')::numeric*100 AS booked,
               cost->'warehouse_sources' AS warehouse_sources
        FROM jsonb_array_elements(saved->'costs') cost
        JOIN accounting.line l ON l.id=(cost#>>'{inventory_layers,0,source_line_id}')::integer
          AND l.entry_id=(cost#>>'{inventory_layers,0,source_entry_id}')::integer AND l.account_code=inventory_code
          AND l.side='debit' AND l.dimensions::jsonb=cost->'inventory_dimensions'
        JOIN accounting.entry e ON e.id=l.entry_id AND e.organization_id=org
        WHERE cost->>'method'='weighted_average' AND cost->>'account'=inventory_code
          AND cost#>>'{inventory_dimensions,warehouse}'=site AND cost#>>'{inventory_dimensions,sku}'=product
          AND jsonb_array_length(cost->'inventory_layers')=1
    ), cumulative AS (
        SELECT selected.*,sum(qty) OVER (ORDER BY posting_date,entry_id,line_id) AS through_qty FROM selected
    ), lots AS (
        SELECT cumulative.*,div(projected_cents*through_qty,issue_qty)
          -div(projected_cents*(through_qty-qty),issue_qty) AS projected FROM cumulative
    ), mapping AS (
        SELECT lots.line_id,m.value AS part,(m.value->>'quantity')::numeric AS part_qty,
               (m.value->>'cost_byn')::numeric*100 AS part_booked,
               sum((m.value->>'quantity')::numeric) OVER (
                   PARTITION BY lots.line_id ORDER BY accounting.financial_canonical(m.value-'cost_byn') COLLATE "C"
               ) AS through_qty
        FROM lots JOIN jsonb_array_elements(saved->'mapping') m(value)
          ON m.value->>'account'=inventory_code AND m.value->>'lot'=lots.dimensions->>'lot'
        JOIN wms.physical_shipment_line physical ON physical.source=m.value->>'line_source'
          AND physical.act_id=(saved#>>'{act,act_id}')::integer
          AND physical.warehouse=site AND physical.sku_code=product
    ), parts AS (
        SELECT mapping.*,div(lots.projected*mapping.through_qty,lots.qty)
          -div(lots.projected*(mapping.through_qty-mapping.part_qty),lots.qty) AS part_projected
        FROM mapping JOIN lots USING(line_id)
    ), breakdown AS (
        SELECT lots.*,matches.parts,
            (matches.qty,matches.booked,matches.projected)=(lots.qty,lots.booked,lots.projected) AS valid
        FROM lots CROSS JOIN LATERAL (
            SELECT sum(part_qty) AS qty,sum(part_booked) AS booked,sum(part_projected) AS projected,
                   jsonb_agg(jsonb_build_object('line_source',part->>'line_source','quantity',part_qty,
                       'account',part->>'expense_account','dimensions',part->'expense_dimensions',
                       'booked_cents',part_booked,'projected_cents',part_projected,
                       'expense_cents',part_booked-part_projected) ORDER BY parts.through_qty) AS parts
            FROM parts WHERE parts.line_id=lots.line_id
        ) matches
    )
    SELECT jsonb_agg(jsonb_build_object('source_entry_id',entry_id,'source_line_id',line_id,
               'inventory_dimensions',dimensions,'quantity',qty,'booked_cents',booked,'projected_cents',projected,
               'warehouse_sources',warehouse_sources,'parts',parts) ORDER BY posting_date,entry_id,line_id),
           (sum(qty),sum(booked),sum(projected))=(issue_qty,original_cents,projected_cents)
             AND bool_and(breakdown.valid IS TRUE)
    INTO origins,valid FROM breakdown;
    IF valid IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'Weighted reversal does not cover the frozen shipment origin and analytical lines';
    END IF;
    RETURN jsonb_build_object('receipt_id',r.id,'shipment_entry_id',anchor.id,'origins',origins,
        'quantity',issue_qty,'booked_cents',original_cents,'projected_cents',projected_cents);
END
$sale$;

CREATE FUNCTION accounting.weighted_freight_reversal_basis(
    org integer, expense_entry integer, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql AS $basis$
DECLARE
    package accounting.late_pool_package; original accounting.entry; supplier accounting.line; excluded accounting.line;
    scope record; movement record; source record; sale jsonb; contribution jsonb; verified_sales boolean;
    expense_cents numeric; total numeric; scope_stock_cents numeric; shipment_key integer;
    stock_lines jsonb := '[]'; sold_parts jsonb := '[]'; scope_sold_parts jsonb;
    sold_lines jsonb; excluded_lines jsonb := '[]';
    processed_sales integer[];
BEGIN
    SELECT * INTO STRICT original FROM accounting.entry WHERE id=expense_entry AND organization_id=org;
    SELECT * INTO STRICT package FROM accounting.late_pool_package
      WHERE late_entry_id=original.id AND organization_id=org;
    IF package.calculation->>'inventory_method' IS DISTINCT FROM 'weighted_average'
       OR package.calculation #>> '{document,expense_scope}' IS DISTINCT FROM 'itemized_inventory'
       OR package.calculation #>> '{document,currency}' IS DISTINCT FROM 'BYN'
       OR cutoff<original.posting_date
       OR EXISTS (SELECT 1 FROM jsonb_array_elements(package.calculation->'destinations') d
           WHERE d ? 'return_origin_shipment_id' OR d->>'kind' NOT IN ('inventory','weighted_shipment')) THEN
        RAISE EXCEPTION 'Weighted reversal needs a verified domestic inventory expense';
    END IF;
    PERFORM accounting.verify_late_pool_package(package.id);
    SELECT * INTO STRICT supplier FROM accounting.line
        WHERE entry_id=original.id AND side='credit' AND account_code ~ '^60([.]|$)';
    FOR scope IN
        SELECT DISTINCT d->>'account' AS account,d->>'warehouse' AS warehouse,d->>'sku' AS sku
        FROM jsonb_array_elements(package.calculation->'pools') d ORDER BY 1,2,3
    LOOP
        SELECT coalesce(sum((d->>'delta_byn')::numeric*100),0) INTO scope_stock_cents
        FROM jsonb_array_elements(package.calculation->'destinations') d
        WHERE d->>'kind'='inventory' AND d->>'account'=scope.account
          AND d#>>'{dimensions,warehouse}'=scope.warehouse AND d#>>'{dimensions,sku}'=scope.sku;

        -- Reconstruct the expense's own COGS allocation at the original posting boundary.
        SELECT coalesce(jsonb_agg(jsonb_build_object('shipment_id',value->'identity',
            'account',value->'account','dimensions',value->'dimensions',
            'cents',(value->>'delta_byn')::numeric*100)) FILTER (WHERE value->>'kind'='weighted_shipment'),'[]'::jsonb)
        INTO scope_sold_parts
        FROM jsonb_array_elements(accounting.itemized_pool_destinations(
            org,original.posting_date,original.id,scope.account,scope.warehouse,scope.sku,
            'weighted_average',package.calculation->'source_apportionment')) AS parts(value);

        processed_sales := ARRAY[]::integer[];
        FOR movement IN
            SELECT e.operation,e.id AS entry_id,e.source,e.posting_date,l.id AS line_id,l.side,l.quantity
            FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
            WHERE e.organization_id=org AND e.id>original.id
              AND (before_entry IS NULL OR e.id<before_entry) AND l.account_code=scope.account
              AND l.dimensions->>'warehouse'=scope.warehouse AND l.dimensions->>'sku'=scope.sku
            ORDER BY e.posting_date,e.id,l.id
        LOOP
            IF movement.posting_date>cutoff OR movement.posting_date<original.posting_date THEN
                RAISE EXCEPTION 'Weighted reversal boundary has a later or backdated inventory movement';
            END IF;
            IF movement.operation='inventory_purchase' AND movement.side='debit' AND movement.quantity>0 THEN
                CONTINUE;
            ELSIF movement.operation='inventory_sale' AND movement.side='credit' AND movement.quantity>0 THEN
                SELECT r.id INTO STRICT shipment_key
                FROM accounting.shipment_accounting_receipt r
                CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'pages') page
                JOIN accounting.entry posted ON posted.id=(page->>'entry_id')::integer
                  AND posted.organization_id=org AND posted.digest=page->>'digest'
                WHERE r.organization_id=org AND posted.id=movement.entry_id
                  AND (before_entry IS NULL OR NOT EXISTS (
                      SELECT 1 FROM jsonb_array_elements(r.snapshot::jsonb->'pages') later
                      WHERE (later->>'entry_id')::integer>=before_entry
                  ));
                IF shipment_key=ANY(processed_sales) THEN CONTINUE; END IF;
                processed_sales := array_append(processed_sales,shipment_key);
                sale := accounting.weighted_freight_reversal_sale(
                    org,shipment_key,scope.account,scope.warehouse,scope.sku,scope_stock_cents);
                expense_cents := (sale->>'booked_cents')::numeric-(sale->>'projected_cents')::numeric;
                scope_stock_cents := scope_stock_cents-expense_cents;
                SELECT scope_sold_parts||coalesce(jsonb_agg(jsonb_build_object('shipment_id',shipment_key,
                    'account',part->'account','dimensions',part->'dimensions','cents',part->'expense_cents')),'[]'::jsonb)
                INTO scope_sold_parts FROM jsonb_array_elements(sale->'origins') origin
                CROSS JOIN LATERAL jsonb_array_elements(origin->'parts') part;
            ELSIF movement.operation='customer_return' AND movement.side='debit' AND movement.quantity>0 THEN
                SELECT r.shipment_receipt_id,s.anchor_entry_id INTO STRICT source
                FROM accounting.shipment_return_accounting_line l
                JOIN accounting.shipment_return_accounting_receipt r ON r.id=l.receipt_id AND r.organization_id=org
                JOIN accounting.shipment_accounting_receipt s ON s.id=r.shipment_receipt_id AND s.organization_id=org
                WHERE l.accounting_line_id=movement.line_id AND l.accounting_entry_id=movement.entry_id;
                IF source.anchor_entry_id>=original.id THEN
                    RAISE EXCEPTION 'Weighted reversal must reprice the exact later shipment return';
                END IF;
                IF EXISTS (SELECT 1 FROM jsonb_array_elements(scope_sold_parts) part
                    WHERE part->'shipment_id'=to_jsonb(source.shipment_receipt_id)) THEN
                    contribution := accounting.weighted_freight_reversal_prior_return(org,original.id,movement.line_id);
                    scope_stock_cents := scope_stock_cents+(contribution->>'expense_cents')::numeric;
                    SELECT scope_sold_parts||coalesce(jsonb_agg(jsonb_build_object('shipment_id',source.shipment_receipt_id,
                        'account',part->'account','dimensions',part->'dimensions',
                        'cents',-(part->>'expense_cents')::numeric)),'[]'::jsonb)
                    INTO scope_sold_parts FROM jsonb_array_elements(contribution->'groups') part;
                END IF;
            ELSIF movement.operation='inventory_late_cost' THEN
                RAISE EXCEPTION 'Reverse the latest active weighted freight first';
            ELSE
                RAISE EXCEPTION 'Weighted reversal cannot identify a recorded inventory movement';
            END IF;
        END LOOP;
        stock_lines := stock_lines||accounting.weighted_freight_reversal_stock(
            org,scope.account,scope.warehouse,scope.sku,cutoff,before_entry,scope_stock_cents);
        sold_parts := sold_parts||scope_sold_parts;
    END LOOP;

    WITH net AS (
        SELECT (part->>'shipment_id')::integer AS shipment_id,part->>'account' AS account,
               part->'dimensions' AS dimensions,sum((part->>'cents')::numeric) AS cents
        FROM jsonb_array_elements(sold_parts) part GROUP BY 1,2,3 HAVING sum((part->>'cents')::numeric)<>0
    ), bound AS (
        SELECT net.*,cost.entry_id,cost.line_id
        FROM net
        JOIN accounting.shipment_accounting_receipt s ON s.id=net.shipment_id AND s.organization_id=org
        LEFT JOIN LATERAL (
            SELECT e.id AS entry_id,l.id AS line_id
            FROM jsonb_array_elements(s.snapshot::jsonb->'pages') page
            JOIN accounting.entry e ON e.id=(page->>'entry_id')::integer AND e.organization_id=org
              AND e.digest=page->>'digest' AND e.operation='inventory_sale'
            JOIN accounting.line l ON l.entry_id=e.id AND l.side='debit' AND l.account_code=net.account
              AND l.dimensions::jsonb=net.dimensions AND l.category='expense' AND NOT l.cash AND l.currency='BYN'
            ORDER BY e.id,l.id LIMIT 1
        ) cost ON true
    )
    SELECT coalesce(jsonb_agg(jsonb_build_object('kind','sold','shipment_receipt_id',shipment_id,
        'source_entry_id',entry_id,'source_line_id',line_id,'account',account,'dimensions',dimensions,
        'side',CASE WHEN cents>0 THEN 'credit' ELSE 'debit' END,
        'amount_byn',(abs(cents)/100)::numeric(20,2)::text) ORDER BY shipment_id,account,dimensions),'[]'::jsonb),
        coalesce(bool_and(line_id IS NOT NULL),true) INTO sold_lines,verified_sales
    FROM bound;
    IF verified_sales IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'Weighted reversal has an unproven shipment expense account';
    END IF;

    FOR excluded IN
        SELECT * FROM accounting.line WHERE entry_id=original.id AND id<supplier.id
        ORDER BY id DESC LIMIT jsonb_array_length(package.command#>'{accounts,excluded_costs}')
    LOOP
        IF excluded.side<>'debit' OR excluded.account_code !~ '^(18|44|90|91)([.]|$)' THEN
            RAISE EXCEPTION 'Weighted reversal has an unproven excluded expense or VAT line';
        END IF;
        excluded_lines := excluded_lines||jsonb_build_object(
            'kind',CASE WHEN excluded.account_code ~ '^18([.]|$)' THEN 'vat' ELSE 'period' END,
            'account',excluded.account_code,'dimensions',excluded.dimensions,
            'source_entry_id',original.id,'source_line_id',excluded.id,'side','credit',
            'amount_byn',excluded.amount::numeric(20,2)::text);
    END LOOP;
    SELECT coalesce(sum((d->>'amount_byn')::numeric*CASE d->>'side' WHEN 'credit' THEN 1 ELSE -1 END),0)
    INTO total FROM jsonb_array_elements(stock_lines||sold_lines||excluded_lines) d;
    IF total IS DISTINCT FROM supplier.amount THEN
        RAISE EXCEPTION 'Weighted reversal does not conserve the registered supplier amount';
    END IF;
    RETURN jsonb_build_object('method','weighted_average','as_of',cutoff::text,'expense_entry_id',original.id,
        'original_supplier_byn',supplier.amount::numeric(20,2)::text,'supplier_line_id',supplier.id,
        'lines',stock_lines||sold_lines||excluded_lines);
END
$basis$;

CREATE FUNCTION accounting.verified_weighted_reversal_value(org integer, value_entry integer, value_line integer)
RETURNS boolean LANGUAGE plpgsql AS $value$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM accounting.pool_expense_reversal r
        JOIN accounting.late_pool_package p ON p.late_entry_id=r.original_entry_id AND p.organization_id=org
        JOIN accounting.entry e ON e.id=r.entry_id AND e.organization_id=org
          AND e.operation='pool_expense_reversal' AND e.rule_version='pool-expense-reversal-v2'
          AND e.source='pool-expense-reversal:'||r.original_entry_id AND e.source_version=1
          AND e.correction_of=r.original_entry_id
        JOIN accounting.line l ON l.entry_id=e.id AND l.id=value_line
          AND l.quantity IS NULL AND l.currency='BYN' AND l.category='asset' AND NOT l.cash AND l.amount>0
        WHERE r.entry_id=value_entry AND r.organization_id=org
          AND p.calculation->>'inventory_method'='weighted_average'
    ) THEN
        RETURN false;
    END IF;
    RETURN EXISTS (SELECT 1 FROM accounting.pool_expense_reversal_origins(org,ARRAY[value_entry]) v
        WHERE v.reversal_entry=value_entry AND v.reversal_line=value_line);
END
$value$;
