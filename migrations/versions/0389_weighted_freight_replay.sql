CREATE FUNCTION accounting.weighted_physical_expense_groups(
    org integer, inventory_code text, site text, product text, cutoff date, before_entry integer
) RETURNS TABLE(anchor_entry_id integer, posting_date date, evidence jsonb)
LANGUAGE sql STABLE AS $groups$
    WITH receipts AS (
        SELECT r.id,r.anchor_entry_id,r.source,r.snapshot::jsonb AS snapshot,anchor.posting_date
        FROM accounting.shipment_accounting_receipt r
        JOIN accounting.entry anchor ON anchor.id=r.anchor_entry_id AND anchor.organization_id=org
            AND anchor.source=r.source AND anchor.source_version=1 AND anchor.operation='inventory_sale'
        JOIN accounting.source_control control ON control.organization_id=org AND control.source=r.source
            AND control.version=1 AND control.entry_id=anchor.id
        JOIN accounting.policy policy ON policy.id=anchor.policy_id AND policy.organization_id=org
            AND policy.inventory_method='weighted_average'
        WHERE r.organization_id=org AND r.source LIKE 'wms:physical-shipment:%'
            AND r.command->>'cost_allocation'='cumulative_floor_last'
            AND r.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
            AND r.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
            AND anchor.posting_date<=cutoff AND (before_entry IS NULL OR anchor.id<before_entry)
            AND NOT EXISTS (
                SELECT 1 FROM accounting.shipment_return_accounting_receipt returned
                JOIN accounting.shipment_return_accounting_line stock ON stock.receipt_id=returned.id
                WHERE returned.organization_id=org AND returned.shipment_receipt_id=r.id
                    AND stock.warehouse=site AND stock.sku_code=product AND returned.posting_date<=cutoff
                    AND (before_entry IS NULL OR returned.anchor_entry_id<before_entry)
            )
    ), origins AS (
        SELECT r.id,original.posting_date,original.id AS entry_id,l.id AS line_id,
            l.dimensions::jsonb AS dimensions,(cost->>'issue_quantity')::numeric AS qty,
            (cost->>'issue_cost_byn')::numeric*100 AS booked, allocations.mappings
        FROM receipts r
        CROSS JOIN LATERAL jsonb_array_elements(r.snapshot->'costs') c(cost)
        JOIN accounting.entry original ON original.id=(cost#>>'{inventory_layers,0,source_entry_id}')::integer
            AND original.organization_id=org AND original.id<r.anchor_entry_id
            AND original.posting_date<=r.posting_date
        JOIN accounting.line l ON l.id=(cost#>>'{inventory_layers,0,source_line_id}')::integer
            AND l.entry_id=original.id AND l.side='debit' AND l.account_code=inventory_code
            AND l.dimensions::jsonb=cost->'inventory_dimensions'
        CROSS JOIN LATERAL (
            SELECT jsonb_agg(jsonb_build_object('qty',m->>'quantity','account',m->>'expense_account',
                'dimensions',m->'expense_dimensions','booked',((m->>'cost_byn')::numeric*100)::text)
                ORDER BY accounting.financial_canonical(m-'cost_byn') COLLATE "C") AS mappings
            FROM jsonb_array_elements(r.snapshot->'mapping') m
            JOIN jsonb_array_elements(r.snapshot#>'{act,snapshot,lines}') physical
                ON physical->>'source'=m->>'line_source'
            WHERE m->>'account'=inventory_code AND m->>'lot'=l.dimensions->>'lot'
                AND physical->>'warehouse'=site AND physical->>'sku_code'=product
        ) allocations
        WHERE cost->>'method'='weighted_average' AND cost->>'account'=inventory_code
            AND cost#>>'{inventory_dimensions,warehouse}'=site
            AND cost#>>'{inventory_dimensions,sku}'=product AND allocations.mappings IS NOT NULL
    ), selected AS (
        SELECT o.id, sum(o.qty) AS qty, sum(o.booked) AS booked,
            jsonb_agg(jsonb_build_object('entry',o.entry_id,'line',o.line_id,'dimensions',o.dimensions,
                'qty',o.qty::text,'booked',o.booked::text,'mappings',o.mappings)
                ORDER BY o.posting_date,o.entry_id,o.line_id) AS origins
        FROM origins o GROUP BY o.id
    )
    SELECT r.anchor_entry_id,r.posting_date,
        jsonb_build_object('receipt_id',r.id,'credits',booked.credits,'origins',s.origins)
    FROM receipts r JOIN selected s ON s.id=r.id
    CROSS JOIN LATERAL (
        SELECT sum(l.quantity) AS qty, sum(l.amount)*100 AS booked,
            jsonb_agg(jsonb_build_object('entry_id',e.id,'line_id',l.id) ORDER BY e.id,l.id) AS credits
        FROM jsonb_array_elements(r.snapshot->'pages') WITH ORDINALITY AS page(value, position)
        JOIN accounting.entry e ON e.id=(page.value->>'entry_id')::integer AND e.organization_id=org
            AND e.digest=page.value->>'digest' AND e.operation='inventory_sale' AND e.posting_date=r.posting_date
            AND e.source=CASE WHEN page.position=1 THEN r.source ELSE r.source||':part:'||page.position END
        JOIN accounting.line l ON l.entry_id=e.id AND l.account_code=inventory_code AND l.side='credit'
            AND l.dimensions->>'warehouse'=site AND l.dimensions->>'sku'=product
            AND l.quantity>0 AND l.amount>0 AND l.category='asset' AND l.currency='BYN' AND NOT l.cash
        WHERE before_entry IS NULL OR e.id<before_entry
    ) booked
    WHERE (booked.qty,booked.booked)=(s.qty,s.booked)
$groups$;

CREATE FUNCTION accounting.project_weighted_freight_shipment(layers jsonb, evidence jsonb)
RETURNS jsonb LANGUAGE plpgsql IMMUTABLE AS $project$
DECLARE origin jsonb; allocation jsonb; layer jsonb; changes jsonb := '[]'; index integer;
    pool_qty numeric; before_total numeric; after_total numeric; issue_qty numeric;
    old_cost numeric; new_cost numeric; shipped numeric := 0; old_used numeric := 0; new_used numeric := 0;
    qty numeric; assigned_qty numeric; old_lot numeric; new_lot numeric;
    old_assigned numeric; new_assigned numeric; old_share numeric; new_share numeric;
BEGIN
    SELECT sum((value->>'qty')::numeric),sum((value->>'before')::numeric),sum((value->>'after')::numeric)
    INTO pool_qty,before_total,after_total FROM jsonb_array_elements(layers);
    SELECT sum((value->>'qty')::numeric) INTO issue_qty FROM jsonb_array_elements(evidence->'origins');
    IF (issue_qty>0 AND issue_qty<=pool_qty AND before_total>=0 AND after_total>=0) IS NOT TRUE THEN
        RAISE EXCEPTION 'Weighted freight replay exceeds the available inventory pool';
    END IF;
    old_cost := accounting.round_itemized_cost(before_total,issue_qty,pool_qty);
    new_cost := accounting.round_itemized_cost(after_total,issue_qty,pool_qty);
    FOR origin IN
        SELECT value FROM jsonb_array_elements(evidence->'origins') WITH ORDINALITY AS item(value,position)
        ORDER BY position
    LOOP
        SELECT (item.position-1)::integer,item.value INTO STRICT index,layer
        FROM jsonb_array_elements(layers) WITH ORDINALITY AS item(value,position)
        WHERE item.value->'entry'=origin->'entry' AND item.value->'line'=origin->'line'
            AND item.value->'dimensions'=origin->'dimensions';
        qty := (origin->>'qty')::numeric;
        IF (qty>0 AND qty<=(layer->>'qty')::numeric) IS NOT TRUE THEN
            RAISE EXCEPTION 'Weighted freight replay exceeds the available shipment origin';
        END IF;
        shipped := shipped+qty;
        old_lot := div(old_cost*shipped,issue_qty)-old_used;
        new_lot := div(new_cost*shipped,issue_qty)-new_used;
        old_used := old_used+old_lot;
        new_used := new_used+new_lot;
        IF old_lot IS DISTINCT FROM (origin->>'booked')::numeric THEN
            RAISE EXCEPTION 'Weighted freight replay differs from the booked shipment lot';
        END IF;
        assigned_qty := 0;
        old_assigned := 0;
        new_assigned := 0;
        FOR allocation IN
            SELECT value FROM jsonb_array_elements(origin->'mappings') WITH ORDINALITY AS item(value,position)
            ORDER BY position
        LOOP
            assigned_qty := assigned_qty+(allocation->>'qty')::numeric;
            old_share := div(old_lot*assigned_qty,qty)-old_assigned;
            new_share := div(new_lot*assigned_qty,qty)-new_assigned;
            IF old_share IS DISTINCT FROM (allocation->>'booked')::numeric THEN
                RAISE EXCEPTION 'Weighted freight replay differs from booked expense analytics';
            END IF;
            old_assigned := old_assigned+old_share;
            new_assigned := new_assigned+new_share;
            changes := changes||jsonb_build_object('account',allocation->>'account',
                'dimensions',allocation->'dimensions','cents',new_share-old_share);
        END LOOP;
        IF assigned_qty IS DISTINCT FROM qty THEN
            RAISE EXCEPTION 'Weighted freight replay lacks an exact shipment allocation';
        END IF;
        layers := jsonb_set(layers,ARRAY[index::text],layer||jsonb_build_object('qty',(layer->>'qty')::numeric-qty));
    END LOOP;
    SELECT coalesce(jsonb_agg(jsonb_build_object('kind','weighted_shipment','identity',evidence->'receipt_id',
        'account',d.account,'dimensions',d.dimensions,'delta_byn',(d.cents/100)::numeric(20,2)::text)), '[]'::jsonb)
    INTO changes FROM (
        SELECT value->>'account' AS account,value->'dimensions' AS dimensions,sum((value->>'cents')::numeric) AS cents
        FROM jsonb_array_elements(changes) GROUP BY value->>'account',value->'dimensions'
    ) d;
    RETURN jsonb_build_object('layers',accounting.redistribute_itemized_pool(
        layers,before_total-old_cost,after_total-new_cost,''),'destinations',changes);
END
$project$;

CREATE FUNCTION accounting.verified_weighted_freight_value(org integer, value_entry integer, value_line integer)
RETURNS boolean LANGUAGE sql STABLE AS $value$
    SELECT EXISTS (
        SELECT 1 FROM accounting.late_pool_inventory_value_link v
        JOIN accounting.late_pool_package p ON p.id=v.package_id AND p.organization_id=org
        JOIN accounting.entry posted ON posted.id=v.value_entry_id AND posted.id=p.late_entry_id
            AND posted.organization_id=org AND posted.digest=p.digest AND posted.actor=p.actor
            AND posted.operation='inventory_late_cost' AND posted.rule_version='late-cost-pool-v3'
        JOIN accounting.source_control control ON control.organization_id=org AND control.source=posted.source
            AND control.version=posted.source_version AND control.entry_id=posted.id
        JOIN accounting.line adjustment ON adjustment.id=v.value_line_id AND adjustment.entry_id=posted.id
            AND adjustment.currency='BYN' AND adjustment.category='asset' AND NOT adjustment.cash
            AND adjustment.quantity IS NULL AND adjustment.amount>0
        JOIN accounting.entry origin ON origin.id=v.acquisition_entry_id AND origin.organization_id=org
            AND origin.id<posted.id AND origin.posting_date<=posted.posting_date
        JOIN accounting.line stock ON stock.id=v.acquisition_line_id AND stock.entry_id=origin.id
            AND stock.side='debit' AND stock.quantity>0 AND stock.account_code=adjustment.account_code
            AND stock.dimensions::jsonb=adjustment.dimensions::jsonb
        WHERE v.value_entry_id=value_entry AND v.value_line_id=value_line
    )
$value$;
