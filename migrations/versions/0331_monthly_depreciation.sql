CREATE OR REPLACE FUNCTION accounting.verify_quarter_depreciation(
    q accounting.financial_quarter_close_receipt, month_code text, reviewed jsonb
) RETURNS integer[]
LANGUAGE sql AS $$
    SELECT accounting.verify_closing_depreciation(q.organization_id, q.actor, month_code, reviewed,
        q.command::jsonb->'automatic_evidence', q.snapshot::jsonb->'depreciation_postings');
$$;

CREATE FUNCTION accounting.verify_monthly_depreciation(r accounting.financial_close_receipt) RETURNS integer[]
LANGUAGE plpgsql AS $$
DECLARE
    reviewed jsonb := r.snapshot::jsonb->'automatic_review';
    postings jsonb := r.snapshot::jsonb->'depreciation_postings';
    expected_digest text := r.command->>'automatic_request_digest';
BEGIN
    IF reviewed IS NULL AND postings IS NULL AND expected_digest IS NULL THEN RETURN '{}'; END IF;
    IF expected_digest IS NULL OR expected_digest !~ '^[0-9a-f]{64}$'
       OR jsonb_typeof(reviewed) IS DISTINCT FROM 'object'
       OR reviewed->>'basis_digest' IS DISTINCT FROM expected_digest
       OR accounting.financial_sha(reviewed - 'basis_digest') IS DISTINCT FROM expected_digest
       OR reviewed->'organization_id' IS DISTINCT FROM to_jsonb(r.organization_id)
       OR reviewed->>'month' IS DISTINCT FROM r.month
       OR reviewed->>'status' IS DISTINCT FROM 'ready'
       OR reviewed->'automatic_evidence' IS DISTINCT FROM 'true'::jsonb
       OR reviewed->'policy_id' IS DISTINCT FROM r.snapshot::jsonb #> '{preview,policy_id}'
       OR jsonb_typeof(postings) IS DISTINCT FROM 'array'
       OR EXISTS (SELECT 1 FROM jsonb_array_elements(postings) item WHERE item->>'month' IS DISTINCT FROM r.month)
       OR (postings='[]' AND reviewed->>'closing_basis_digest' IS DISTINCT FROM r.command->>'expected_basis_digest') THEN
        RAISE EXCEPTION 'Automatic monthly closing requires matching reviewed grounds';
    END IF;
    RETURN accounting.verify_closing_depreciation(r.organization_id, r.actor, r.month, reviewed,
        reviewed->'automatic_evidence', postings);
END $$;
