CREATE FUNCTION sales.check_service_performance_reversal() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    act sales.service_performance;
    inv sales.deal_document;
    issue sales.invoice_issuance_receipt;
    posting accounting.entry;
    request jsonb := NEW.command::jsonb;
    expected_lines jsonb;
    actual_lines jsonb;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE check_violation USING MESSAGE = 'Service act reversal requires READ COMMITTED';
    END IF;
    PERFORM 1 FROM accounting.organization WHERE id=NEW.organization_id FOR UPDATE;
    SELECT * INTO act FROM sales.service_performance WHERE id=NEW.performance_id;
    SELECT * INTO inv FROM sales.deal_document WHERE id=act.document_id FOR UPDATE;
    SELECT * INTO issue FROM sales.invoice_issuance_receipt WHERE document_id=inv.id;
    SELECT * INTO posting FROM accounting.entry WHERE id=NEW.entry_id FOR UPDATE;
    IF act.id IS NULL OR act.organization_id IS DISTINCT FROM NEW.organization_id
       OR inv.kind IS DISTINCT FROM 'invoice' OR inv.status NOT IN ('issued','paid','posted')
       OR inv.superseded_by_id IS NOT NULL OR inv.version IS DISTINCT FROM act.document_version
       OR inv.content_sha256 IS DISTINCT FROM act.content_sha256
       OR issue.organization_id IS DISTINCT FROM NEW.organization_id
       OR issue.deal_id IS DISTINCT FROM inv.deal_id OR issue.document_version IS DISTINCT FROM act.document_version
       OR issue.content_sha256 IS DISTINCT FROM act.content_sha256
       OR encode(sha256(convert_to(sales.invoice_original_json(inv.snapshot_json),'UTF8')),'hex')
            IS DISTINCT FROM issue.snapshot_digest
       OR encode(sha256(convert_to(inv.original_html,'UTF8')),'hex') IS DISTINCT FROM act.content_sha256 THEN
        RAISE check_violation USING MESSAGE = 'Service act reversal requires its original active invoice';
    END IF;
    IF (NEW.request_key ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$') IS NOT TRUE
       OR NEW.reversed_on < (act.snapshot->'result'->>'performed_on')::date
       OR NEW.reversed_on > (clock_timestamp() AT TIME ZONE 'Europe/Minsk')::date
       OR jsonb_typeof(request->'reason') IS DISTINCT FROM 'string'
       OR coalesce(length(btrim(request->>'reason')),0) NOT BETWEEN 3 AND 500
       OR request IS DISTINCT FROM jsonb_build_object('expected_version',act.document_version,
            'expected_content_sha256',act.content_sha256,'request_key',NEW.request_key,
            'reversed_on',NEW.reversed_on,'reason',request->'reason')
       OR encode(sha256(convert_to(sales.invoice_original_json(NEW.command),'UTF8')),'hex')
            IS DISTINCT FROM NEW.request_digest THEN
        RAISE check_violation USING MESSAGE = 'Service act reversal command is not exact';
    END IF;
    IF EXISTS (
        SELECT 1 FROM sales.service_performance a
        LEFT JOIN sales.service_performance_reversal r ON r.performance_id=a.id
        CROSS JOIN LATERAL jsonb_array_elements(a.snapshot::jsonb->'result'->'lines') related
        JOIN jsonb_array_elements(act.snapshot::jsonb->'result'->'lines') original_line
            ON original_line->'line_no'=related->'line_no'
        WHERE a.document_id=act.document_id
            AND coalesce(r.reversed_on,(a.snapshot->'result'->>'performed_on')::date)>NEW.reversed_on
    ) THEN
        RAISE check_violation USING MESSAGE = 'Service act reversal precedes a later event for this invoice line';
    END IF;
    IF posting.id IS NULL OR posting.organization_id IS DISTINCT FROM NEW.organization_id
       OR posting.operation <> 'customer_service_reversal' OR posting.rule_version <> 'customer-service-reversal-v1'
       OR posting.source IS DISTINCT FROM 'sales:service-performance-reversal:'||act.id
       OR posting.source_version <> 1 OR posting.opening OR posting.correction_of IS DISTINCT FROM act.entry_id
       OR posting.document_date <> NEW.reversed_on OR posting.operation_date <> NEW.reversed_on
       OR posting.posting_date <> NEW.reversed_on OR posting.explanation IS DISTINCT FROM request->>'reason'
       OR posting.policy_id IS DISTINCT FROM (SELECT id FROM accounting.policy WHERE organization_id=NEW.organization_id
            AND effective_from<=NEW.reversed_on ORDER BY effective_from DESC LIMIT 1)
       OR EXISTS (SELECT 1 FROM accounting.period WHERE organization_id=NEW.organization_id AND closed
            AND month>=to_char(NEW.reversed_on,'YYYY-MM')) THEN
        RAISE check_violation USING MESSAGE = 'Service act reversal must match its exact accounting entry in an open period';
    END IF;
    SELECT jsonb_agg(val ORDER BY val) INTO expected_lines FROM (
        SELECT (to_jsonb(l)-ARRAY['id','entry_id','side']) ||
            jsonb_build_object('side',CASE l.side WHEN 'debit' THEN 'credit' ELSE 'debit' END) AS val
        FROM accounting.line l WHERE l.entry_id=act.entry_id
    ) source_lines;
    SELECT jsonb_agg(val ORDER BY val) INTO actual_lines FROM (
        SELECT to_jsonb(l)-ARRAY['id','entry_id'] AS val FROM accounting.line l WHERE l.entry_id=NEW.entry_id
    ) reversed_lines;
    IF expected_lines IS NULL OR actual_lines IS DISTINCT FROM expected_lines THEN
        RAISE check_violation USING MESSAGE = 'Service act reversal must invert every original accounting line';
    END IF;
    IF posting.digest IS DISTINCT FROM accounting.financial_sha(accounting.financial_posting_body(posting.id)) THEN
        RAISE check_violation USING MESSAGE = 'Service act reversal accounting digest does not match its journal';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER check_service_performance_reversal BEFORE INSERT ON sales.service_performance_reversal
FOR EACH ROW EXECUTE FUNCTION sales.check_service_performance_reversal();
CREATE TRIGGER immutable_service_performance_reversal BEFORE UPDATE OR DELETE ON sales.service_performance_reversal
FOR EACH ROW EXECUTE FUNCTION accounting.reject_history_mutation();
CREATE TRIGGER no_truncate_service_performance_reversal BEFORE TRUNCATE ON sales.service_performance_reversal
FOR EACH STATEMENT EXECUTE FUNCTION accounting.reject_history_mutation();

CREATE FUNCTION sales.require_service_performance_reversal() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.correction_of IS NOT NULL AND EXISTS (
        SELECT 1 FROM sales.service_performance_reversal WHERE entry_id=NEW.correction_of
    ) THEN
        RAISE check_violation USING MESSAGE = 'Service act reversal cannot use a generic correction';
    END IF;
    IF (NEW.operation='customer_service_reversal' OR NEW.rule_version='customer-service-reversal-v1'
        OR lower(btrim(NEW.source)) LIKE 'sales:service-performance-reversal:%')
       AND NOT EXISTS (SELECT 1 FROM sales.service_performance_reversal WHERE entry_id=NEW.id) THEN
        RAISE check_violation USING MESSAGE = 'Service act reversal requires its verified receipt';
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER require_service_performance_reversal AFTER INSERT ON accounting.entry
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
WHEN (NEW.operation='customer_service_reversal' OR NEW.rule_version='customer-service-reversal-v1'
      OR lower(btrim(NEW.source)) LIKE 'sales:service-performance-reversal:%' OR NEW.correction_of IS NOT NULL)
EXECUTE FUNCTION sales.require_service_performance_reversal();
