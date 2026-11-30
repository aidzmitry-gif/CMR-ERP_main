CREATE FUNCTION accounting.single_receipt_rounded_return_reversals(
    org integer, shipment_key integer, physical_source text, target_lot text,
    wms_line integer, incoming_movement integer, cutoff date, before_entry integer, freight_entries integer[]
) RETURNS jsonb LANGUAGE plpgsql AS $proof$
DECLARE expense record; prior record; corrections jsonb := '[]'; removed numeric;
BEGIN
    IF coalesce(cardinality(freight_entries),0)=0 OR NOT (
        SELECT count(*)=1 AND bool_and((s.receipt_line_id,s.source_movement_id)=(wms_line,incoming_movement))
        FROM accounting.monetary_purchase_return_slices(org,shipment_key,physical_source,target_lot) s
    ) THEN RETURN NULL; END IF;

    FOR expense IN
        SELECT e.id,e.posting_date,correction.id AS reversal_id
        FROM accounting.entry e
        LEFT JOIN accounting.pool_expense_reversal rev ON rev.organization_id=org AND rev.original_entry_id=e.id
        LEFT JOIN accounting.entry correction ON correction.id=rev.entry_id AND correction.organization_id=org
            AND correction.posting_date<=cutoff AND (before_entry IS NULL OR correction.id<before_entry)
        WHERE e.organization_id=org AND e.id=ANY(freight_entries) AND e.posting_date<=cutoff
            AND (before_entry IS NULL OR e.id<before_entry)
        ORDER BY e.posting_date,e.id
    LOOP
        IF expense.reversal_id IS NULL THEN RETURN NULL; END IF;
        PERFORM accounting.verify_pool_expense_reversal(expense.reversal_id);
        corrections := corrections||jsonb_build_object('expense_entry_id',expense.id,'reversed_by',expense.reversal_id);
    END LOOP;
    IF jsonb_array_length(corrections)<>cardinality(freight_entries) THEN RETURN NULL; END IF;

    FOR prior IN
        SELECT r.anchor_entry_id,l.accounting_entry_id,l.accounting_line_id,l.original_cogs_byn,l.late_cogs_byn,
               l.restored_cost_byn
        FROM accounting.shipment_return_accounting_receipt r
        JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=r.id
        WHERE r.organization_id=org AND r.shipment_receipt_id=shipment_key AND r.posting_date<=cutoff
          AND (before_entry IS NULL OR r.anchor_entry_id<before_entry)
          AND (l.line_source,l.original_lot,l.receipt_line_id,l.source_movement_id)=
              (physical_source,target_lot,wms_line,incoming_movement)
    LOOP
        SELECT coalesce(sum(CASE WHEN line->>'side'='debit' THEN -(line->>'amount_byn')::numeric
                                 ELSE coalesce(line->>'amount_byn',line->>'credit_byn')::numeric END),0)
        INTO removed
        FROM jsonb_array_elements(corrections) correction
        JOIN accounting.pool_expense_reversal rev ON rev.entry_id=(correction->>'reversed_by')::integer
            AND rev.entry_id>prior.anchor_entry_id
        CROSS JOIN LATERAL jsonb_array_elements(rev.basis->'lines') line
        WHERE line->>'kind'='inventory'
          AND (line->'source_entry_id',line->'source_line_id')=
              (to_jsonb(prior.accounting_entry_id),to_jsonb(prior.accounting_line_id));
        IF removed IS DISTINCT FROM prior.late_cogs_byn
           OR prior.restored_cost_byn-removed IS DISTINCT FROM prior.original_cogs_byn THEN
            RETURN NULL;
        END IF;
    END LOOP;
    RETURN corrections;
END $proof$;
