CREATE FUNCTION accounting.fx_return_service_evidence(
    candidate accounting.entry, invoice_ref text, fx_currency text
) RETURNS boolean LANGUAGE sql STABLE AS $evidence$
    SELECT EXISTS (
        SELECT 1
        FROM sales.service_performance a
        JOIN accounting.entry sale ON sale.id=a.entry_id AND sale.organization_id=a.organization_id
        JOIN sales.invoice_issuance_receipt issued ON issued.document_id=a.document_id
        LEFT JOIN sales.service_performance_reversal inverse ON inverse.performance_id=a.id
            AND inverse.organization_id=a.organization_id AND inverse.entry_id=candidate.id
        CROSS JOIN LATERAL (SELECT a.snapshot::jsonb->'foreign_valuation' AS value,
            a.snapshot::jsonb->'posting_document' AS posting) frozen
        WHERE invoice_ref='sales:document:'||a.document_id
          AND candidate.organization_id=a.organization_id
          AND candidate.source_version=1 AND NOT candidate.opening
          AND frozen.value->>'currency'=fx_currency
          AND frozen.value->>'organization_id'=a.organization_id::text
          AND frozen.value->>'invoice_id'=a.document_id::text
          AND frozen.value->>'invoice_version'=a.document_version::text
          AND frozen.value->>'invoice_sha256'=a.content_sha256
          AND frozen.value->'issuance_receipt'=jsonb_build_object(
              'document_id',issued.document_id,'request_key',issued.request_key,
              'request_hash',issued.request_hash,'snapshot_digest',issued.snapshot_digest)
          AND sale.rule_version='customer-service-sale-fx-v1'
          AND sale.operation='customer_service_sale' AND sale.source='sales:service-performance:'||a.id
          AND sale.source_version=1 AND NOT sale.opening AND sale.correction_of IS NULL
          AND sale.posting_date::text=frozen.value->>'operation_date'
          AND sale.document_date=sale.posting_date AND sale.operation_date=sale.posting_date
          AND sale.digest=accounting.financial_sha(frozen.posting)
          AND accounting.posting_body_projection(frozen.posting,false)=
              accounting.posting_body_projection(accounting.financial_posting_body(sale.id),false)
          AND (candidate.id=sale.id OR (
              candidate.rule_version='customer-service-reversal-fx-v1'
              AND candidate.operation='customer_service_reversal'
              AND candidate.source='sales:service-performance-reversal:'||a.id
              AND inverse.entry_id=candidate.id AND candidate.correction_of=sale.id
              AND candidate.id>sale.id AND candidate.posting_date>=sale.posting_date
              AND candidate.posting_date=inverse.reversed_on
              AND candidate.document_date=inverse.reversed_on AND candidate.operation_date=inverse.reversed_on
              AND candidate.digest=accounting.financial_sha(accounting.foreign_service_reversal_body(a,candidate))
              AND accounting.posting_body_projection(accounting.foreign_service_reversal_body(a,candidate),false)=
                  accounting.posting_body_projection(accounting.financial_posting_body(candidate.id),false)
          ))
    );
$evidence$;
