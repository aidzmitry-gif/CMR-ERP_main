CREATE FUNCTION accounting.direct_freight_return_basis(
    org integer, shipment_key integer, physical_source text, target_lot text,
    wms_line integer, incoming_movement integer, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql AS $basis$
DECLARE shipment accounting.shipment_accounting_receipt%ROWTYPE;
        physical jsonb; cost jsonb; acquisition jsonb; portion record; freight record; group_basis record;
        full_qty numeric; prefix_qty numeric; booked_cents numeric; sale_cents numeric;
        previous_slice numeric; next_slice numeric; prior_entry integer;
        sources jsonb := '[]'::jsonb;
BEGIN
    SELECT * INTO shipment FROM accounting.shipment_accounting_receipt
    WHERE id=shipment_key AND organization_id=org AND (before_entry IS NULL OR anchor_entry_id<before_entry);
    IF NOT FOUND THEN RETURN NULL; END IF;
    SELECT row_data INTO physical FROM jsonb_array_elements(shipment.snapshot::jsonb#>'{act,snapshot,lines}') row_data
    WHERE row_data->>'source'=physical_source;

    -- The sealed origin order and acquisition are the same as for the original cost.
    SELECT * INTO portion FROM accounting.monetary_purchase_return_slices(org,shipment_key,physical_source,target_lot) s
    WHERE s.receipt_line_id=wms_line AND s.source_movement_id=incoming_movement;
    IF NOT FOUND THEN RETURN NULL; END IF;
    WITH slices AS (
        SELECT part, sum((part->>'qty')::numeric) OVER (ORDER BY n) AS through_qty,
               sum((part->>'qty')::numeric) OVER () AS total_qty, count(*) OVER () AS slice_count
        FROM jsonb_array_elements(physical->'origin_slices') WITH ORDINALITY a(part,n)
        JOIN wms.receipt_line r ON r.id=(part->>'receipt_line_id')::integer AND r.batch_ref=target_lot
    )
    SELECT total_qty,through_qty INTO full_qty,prefix_qty FROM slices
    WHERE slice_count>1 AND (part->>'receipt_line_id',part->>'source_movement_id')=
                            (wms_line::text,incoming_movement::text);
    IF NOT FOUND THEN RETURN NULL; END IF;

    SELECT value INTO STRICT cost FROM jsonb_array_elements(shipment.snapshot::jsonb->'costs') value
    WHERE value->>'method'='fifo' AND (value->'inventory_dimensions')->>'lot'=target_lot
      AND (value->'inventory_dimensions')->>'warehouse'=physical->>'warehouse'
      AND (value->'inventory_dimensions')->>'sku'=physical->>'sku_code';
    IF (cost->>'issue_quantity')::numeric IS DISTINCT FROM full_qty THEN RETURN NULL; END IF;
    acquisition := cost#>'{inventory_layers,0}';
    sale_cents := (cost->>'issue_cost_byn')::numeric*100;
    booked_cents := portion.original_byn*100;
    previous_slice := booked_cents;
    SELECT min(mapping->>'expense_account') AS account,
           min(coalesce((mapping->'expense_dimensions')::text,'{}'))::jsonb AS dimensions,
           sum((mapping->>'cost_byn')::numeric)*100 AS original_cents,
           count(DISTINCT (mapping->>'expense_account',coalesce(mapping->'expense_dimensions','{}'::jsonb))) AS groups
    INTO group_basis
    FROM jsonb_array_elements(shipment.snapshot::jsonb->'mapping') mapping
    WHERE mapping->>'line_source'=physical_source AND mapping->>'lot'=target_lot
      AND mapping->>'account'=cost->>'account';
    IF group_basis.groups<>1 OR group_basis.original_cents IS DISTINCT FROM sale_cents
       OR group_basis.account !~ '^90[.]4([.]|$)' OR jsonb_typeof(group_basis.dimensions)<>'object' THEN
        RETURN NULL;
    END IF;

    FOR freight IN
        SELECT p.id AS package_id, p.preview->'expense_id' AS expense_id, e.id AS expense_entry_id, e.posting_date,
               (move->>'entry_id')::integer AS shipment_entry_id, origin.item AS acquisition_source,
               (prospective->>'amount_byn')::numeric*100-(baseline->>'amount_byn')::numeric*100 AS delta_cents,
               (SELECT count(*) FROM accounting.line ordinal
                WHERE ordinal.entry_id=credit.entry_id AND ordinal.id<=credit.id) AS inventory_line,
               reversal.entry_id AS reversal_entry_id
        FROM accounting.late_pool_package p
        JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=org
          AND e.operation='inventory_late_cost' AND e.rule_version='late-cost-pool-v3'
        CROSS JOIN LATERAL jsonb_array_elements(p.calculation::jsonb->'pools') pool
        CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') move
        JOIN jsonb_array_elements(shipment.snapshot::jsonb->'pages') page ON page->'entry_id'=move->'entry_id'
        CROSS JOIN LATERAL jsonb_array_elements(move#>'{baseline,layers}') baseline
        JOIN LATERAL jsonb_array_elements(move#>'{prospective,layers}') prospective
          ON (prospective->'source_entry_id',prospective->'source_line_id')=
             (baseline->'source_entry_id',baseline->'source_line_id')
        JOIN LATERAL jsonb_array_elements(p.calculation::jsonb->'source_apportionment') origin(item)
          ON (origin.item->'source_entry_id',origin.item->'source_line_id')=
             (baseline->'source_entry_id',baseline->'source_line_id')
        JOIN accounting.line credit ON credit.entry_id=(page->>'entry_id')::integer
          AND credit.side='credit' AND credit.category='asset' AND credit.currency='BYN' AND NOT credit.cash
          AND credit.account_code=cost->>'account' AND credit.dimensions::jsonb=cost->'inventory_dimensions'
          AND credit.quantity=full_qty AND credit.amount*100=group_basis.original_cents
          AND (NOT (move ? 'shipment_credit_line_id') OR credit.id=(move->>'shipment_credit_line_id')::integer)
        LEFT JOIN accounting.pool_expense_reversal reversal
          ON reversal.organization_id=org AND reversal.original_entry_id=e.id
          AND (before_entry IS NULL OR reversal.entry_id<before_entry)
          AND EXISTS (SELECT 1 FROM accounting.entry rev WHERE rev.id=reversal.entry_id AND rev.posting_date<=cutoff)
        WHERE p.organization_id=org AND e.posting_date<=cutoff AND (before_entry IS NULL OR e.id<before_entry)
          AND move->>'kind'='entry' AND move#>>'{baseline,valuation_method}'='fifo'
          AND move#>>'{prospective,valuation_method}'='fifo'
          AND (baseline->'source_entry_id',baseline->'source_line_id')=
              (acquisition->'source_entry_id',acquisition->'source_line_id')
          AND baseline->'inventory_dimensions'=cost->'inventory_dimensions'
          AND prospective->'inventory_dimensions'=baseline->'inventory_dimensions'
          AND (baseline->>'quantity')::numeric=full_qty AND (prospective->>'quantity')::numeric=full_qty
          AND (baseline->>'amount_byn')::numeric<>(prospective->>'amount_byn')::numeric
        ORDER BY e.posting_date,e.id
    LOOP
        IF freight.expense_entry_id=prior_entry OR freight.delta_cents<>trunc(freight.delta_cents)
           OR sale_cents+freight.delta_cents<0 OR freight.reversal_entry_id IS NOT NULL THEN
            RAISE EXCEPTION 'Direct freight return requires an exact active allocation per expense';
        END IF;
        PERFORM accounting.verify_late_pool_package(freight.package_id);
        sale_cents := sale_cents+freight.delta_cents;
        next_slice := div(sale_cents*prefix_qty,full_qty)
                      -div(sale_cents*(prefix_qty-portion.shipped_quantity),full_qty);
        sources := sources||jsonb_build_array(jsonb_build_object(
            'expense_id',freight.expense_id,'expense_entry_id',freight.expense_entry_id,
            'posting_date',freight.posting_date,'shipment_entry_id',freight.shipment_entry_id,
            'receipt_id',freight.acquisition_source->'receipt_id',
            'receipt_version',freight.acquisition_source->'version',
            'receipt_line_number',freight.acquisition_source->'line_number',
            'shipment_inventory_line',freight.inventory_line,
            'amount_byn',((next_slice-previous_slice)/100)::numeric(20,2)::text,
            'before_cogs_byn',(previous_slice/100)::numeric(20,2)::text,
            'after_cogs_byn',(next_slice/100)::numeric(20,2)::text
        ));
        previous_slice := next_slice;
        prior_entry := freight.expense_entry_id;
    END LOOP;
    IF jsonb_array_length(sources)=0 THEN RETURN NULL; END IF;
    RETURN jsonb_build_object(
        'full_quantity',portion.shipped_quantity::numeric(24,6)::text, 'sources',sources,
        'groups',jsonb_build_array(jsonb_build_object(
            'account',group_basis.account,'dimensions',group_basis.dimensions,
            'original_cents',trunc(booked_cents)::text,'adjusted_cents',trunc(previous_slice)::text
        ))
    );
END $basis$;

CREATE FUNCTION accounting.verify_direct_freight_return(receipt_key integer, quality_key integer)
RETURNS jsonb LANGUAGE plpgsql AS $verify$
DECLARE header accounting.shipment_return_accounting_receipt%ROWTYPE;
        returned accounting.shipment_return_accounting_line%ROWTYPE;
        basis jsonb; trace jsonb; previous_qty numeric; full_qty numeric; original_cents numeric; adjusted_cents numeric;
BEGIN
    SELECT * INTO STRICT header FROM accounting.shipment_return_accounting_receipt WHERE id=receipt_key;
    SELECT * INTO STRICT returned FROM accounting.shipment_return_accounting_line
    WHERE receipt_id=receipt_key AND quality_line_id=quality_key;
    basis := accounting.direct_freight_return_basis(header.organization_id,header.shipment_receipt_id,
        returned.line_source,returned.original_lot,returned.receipt_line_id,returned.source_movement_id,
        header.posting_date,header.anchor_entry_id);
    IF basis IS NULL THEN
        IF EXISTS (SELECT 1 FROM jsonb_array_elements(header.snapshot::jsonb->'late_cost_attribution') value
                   WHERE (value->>'quality_line_id')::integer=quality_key AND value ? 'physical_freight_basis') THEN
            RAISE EXCEPTION 'Direct freight return has no proven sources';
        END IF;
        RETURN NULL;
    END IF;
    IF NOT (header.snapshot::jsonb ? 'split_cogs') THEN
        RAISE EXCEPTION 'Direct freight return requires the analytical cost package';
    END IF;
    SELECT value INTO STRICT trace FROM jsonb_array_elements(header.snapshot::jsonb->'late_cost_attribution') value
    WHERE (value->>'quality_line_id')::integer=quality_key;
    SELECT coalesce(sum(l.quantity),0) INTO previous_qty
    FROM accounting.shipment_return_accounting_receipt h
    JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
    WHERE h.organization_id=header.organization_id AND h.shipment_receipt_id=header.shipment_receipt_id
      AND h.anchor_entry_id<header.anchor_entry_id AND h.posting_date<=header.posting_date
      AND (l.line_source,l.original_lot,l.receipt_line_id,l.source_movement_id)=
          (returned.line_source,returned.original_lot,returned.receipt_line_id,returned.source_movement_id);
    full_qty := (basis->>'full_quantity')::numeric;
    original_cents := (basis#>>'{groups,0,original_cents}')::numeric;
    adjusted_cents := (basis#>>'{groups,0,adjusted_cents}')::numeric;
    IF trace->>'physical_freight_basis' IS DISTINCT FROM 'ordered_receipt_cost_v1'
       OR trace->'sources' IS DISTINCT FROM basis->'sources'
       OR (trace->>'shipped_quantity')::numeric IS DISTINCT FROM full_qty
       OR (trace->>'previous_return_quantity')::numeric IS DISTINCT FROM previous_qty
       OR (trace->>'split_original_byn')::numeric*100 IS DISTINCT FROM original_cents
       OR (trace->>'whole_lot_late_cogs_byn')::numeric*100 IS DISTINCT FROM adjusted_cents-original_cents
       OR (trace->>'returned_late_cogs_byn')::numeric IS DISTINCT FROM returned.late_cogs_byn THEN
        RAISE EXCEPTION 'Direct freight return has a mismatched source attribution';
    END IF;
    RETURN basis;
END $verify$;
