CREATE FUNCTION accounting.direct_freight_history_groups(
    source_receipt integer, quality integer, reversals jsonb, groups jsonb
) RETURNS jsonb LANGUAGE plpgsql AS $history$
DECLARE trace jsonb; quantity numeric; source jsonb; full_qty numeric; start_qty numeric; end_qty numeric;
        earlier numeric; later numeric; removed numeric := 0; adjusted numeric;
BEGIN
    SELECT a.trace, l.quantity INTO trace, quantity
    FROM accounting.shipment_return_accounting_receipt h
    JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id AND l.quality_line_id=quality
    CROSS JOIN LATERAL jsonb_array_elements(h.snapshot::jsonb->'late_cost_attribution') a(trace)
    WHERE h.id=source_receipt AND (a.trace->>'quality_line_id')::integer=quality
      AND a.trace->>'physical_freight_basis'='ordered_receipt_cost_v1';
    IF NOT FOUND THEN RETURN groups; END IF;
    full_qty := (trace->>'shipped_quantity')::numeric;
    start_qty := (trace->>'previous_return_quantity')::numeric;
    end_qty := start_qty+quantity;
    FOR source IN
        SELECT s.item FROM jsonb_array_elements(trace->'sources') s(item)
        JOIN jsonb_array_elements(reversals) r(item) ON s.item->'expense_entry_id'=r.item->'expense_entry_id'
    LOOP
        earlier := (source->>'before_cogs_byn')::numeric*100;
        later := (source->>'after_cogs_byn')::numeric*100;
        removed := removed+accounting.round_itemized_cost(later,end_qty,full_qty)
                          -accounting.round_itemized_cost(later,start_qty,full_qty)
                          -accounting.round_itemized_cost(earlier,end_qty,full_qty)
                          +accounting.round_itemized_cost(earlier,start_qty,full_qty);
    END LOOP;
    IF removed=0 THEN RETURN groups; END IF;
    IF jsonb_array_length(groups)<>1 THEN
        RAISE EXCEPTION 'Direct freight history must have exactly one original expense group';
    END IF;
    adjusted := (groups#>>'{0,adjusted_byn}')::numeric-removed/100;
    IF adjusted<0 THEN RAISE EXCEPTION 'Direct freight reversal overdraws historical return cost'; END IF;
    RETURN jsonb_set(groups,'{0,adjusted_byn}',to_jsonb(adjusted::numeric(20,2)::text));
END $history$;
