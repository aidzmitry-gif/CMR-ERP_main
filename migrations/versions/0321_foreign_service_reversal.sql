CREATE FUNCTION accounting.verify_foreign_service_reversal_history(
    org integer, invoice_key integer, original integer, reversed_date date, current_entry integer
) RETURNS void LANGUAGE plpgsql STABLE AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM sales.service_performance a JOIN accounting.entry e ON e.id=a.entry_id
        WHERE a.organization_id=org AND a.document_id=invoice_key AND a.entry_id=original
          AND e.rule_version='customer-service-sale-fx-v1' AND e.posting_date<=reversed_date
    ) OR EXISTS (
        SELECT 1 FROM sales.service_performance a JOIN accounting.entry e ON e.id=a.entry_id
        LEFT JOIN sales.service_performance_reversal r ON r.performance_id=a.id
        WHERE a.organization_id=org AND a.document_id=invoice_key
          AND (coalesce(r.reversed_on,e.posting_date)>reversed_date OR (a.entry_id>original AND r.entry_id IS NULL))
    ) OR EXISTS (
        SELECT 1 FROM accounting.entry e
        WHERE e.organization_id=org AND e.id IS DISTINCT FROM current_entry
          AND (e.id>original OR e.posting_date>reversed_date)
          AND EXISTS (SELECT 1 FROM accounting.line l WHERE l.entry_id=e.id
            AND l.dimensions->>'settlement_document' IN ('sales:document:'||invoice_key,'customer-advance:fx:'||invoice_key))
          AND NOT EXISTS (
            SELECT 1 FROM sales.service_performance a
            JOIN sales.service_performance_reversal r ON r.performance_id=a.id
            JOIN accounting.entry cancellation ON cancellation.id=r.entry_id
            WHERE a.organization_id=org AND a.document_id=invoice_key
              AND cancellation.rule_version='customer-service-reversal-fx-v1'
              AND e.id IN (a.entry_id,r.entry_id)
          )
    ) THEN
        RAISE check_violation USING MESSAGE = 'Foreign service reversal requires latest active act and reconciled settlements';
    END IF;
END $$;

CREATE FUNCTION accounting.foreign_service_reversal_body(a sales.service_performance,e accounting.entry)
RETURNS jsonb LANGUAGE sql STABLE AS $$
    SELECT accounting.financial_posting_body(e.id) || jsonb_build_object('lines',jsonb_agg(
        l.value || jsonb_build_object('side',CASE l.value->>'side' WHEN 'debit' THEN 'credit' ELSE 'debit' END)
        ORDER BY l.ordinality))
    FROM jsonb_array_elements(a.snapshot::jsonb->'posting_document'->'lines') WITH ORDINALITY l
$$;
