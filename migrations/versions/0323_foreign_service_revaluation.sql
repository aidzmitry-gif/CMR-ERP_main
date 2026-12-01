CREATE FUNCTION accounting.foreign_service_debt_revaluation(
    e accounting.entry, invoice_key integer, currency_code text, buyer_account text, expected_dims jsonb
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
    r accounting.fx_revaluation_receipt;
    p accounting.policy;
    adjustment jsonb;
    rate jsonb;
    ord integer;
    journal accounting.line[];
    position_line accounting.line;
    counterpart accounting.line;
    positions integer;
    balances record;
    target numeric;
    delta numeric;
BEGIN
    SELECT * INTO r FROM accounting.fx_revaluation_receipt WHERE entry_id=e.id AND organization_id=e.organization_id;
    SELECT * INTO p FROM accounting.policy WHERE id=e.policy_id AND organization_id=e.organization_id;
    SELECT array_agg(l ORDER BY l.id), count(*) FILTER (WHERE l.dimensions->>'settlement_document' IN (
          'sales:document:'||invoice_key,'customer-advance:fx:'||invoice_key))
        INTO journal,positions FROM accounting.line l WHERE l.entry_id=e.id;
    IF r.id IS NULL OR e.rule_version IS DISTINCT FROM 'fx-revaluation-v4'
       OR coalesce(r.command->>'scope','noncash')<>'noncash'
       OR r.command->>'posting_date' IS DISTINCT FROM e.posting_date::text
       OR r.snapshot->>'digest' IS DISTINCT FROM e.digest
       OR e.correction_of IS DISTINCT FROM (
            SELECT prior.id FROM accounting.entry prior
            WHERE prior.organization_id=e.organization_id AND prior.operation=e.operation
              AND prior.source=e.source AND prior.source_version<e.source_version
            ORDER BY prior.source_version DESC LIMIT 1
       )
       OR e.correction_of>=e.id
       OR EXISTS (SELECT 1 FROM accounting.entry prior JOIN accounting.line l ON l.entry_id=prior.id
            WHERE prior.id=e.correction_of AND prior.posting_date>e.posting_date
              AND l.dimensions->>'settlement_document'='sales:document:'||invoice_key)
       OR r.snapshot->>'basis_digest' IS DISTINCT FROM accounting.financial_sha(r.snapshot::jsonb->'basis')
       OR r.snapshot::jsonb->'adjustments' IS DISTINCT FROM r.snapshot::jsonb->'basis'->'adjustments'
       OR e.digest IS DISTINCT FROM accounting.financial_sha(r.snapshot::jsonb->'posting_document')
       OR accounting.posting_body_projection(r.snapshot::jsonb->'posting_document',false)
          IS DISTINCT FROM accounting.posting_body_projection(accounting.financial_posting_body(e.id),false)
       OR cardinality(journal) IS DISTINCT FROM 2*jsonb_array_length(r.snapshot::jsonb->'adjustments')
       OR positions<>1 OR p.normative_verified IS NOT TRUE
       OR (p.currency_revaluation::jsonb->'monetary_accounts' ? buyer_account) IS NOT TRUE THEN
        RAISE check_violation USING MESSAGE = 'Foreign service revaluation requires a verified noncash valuation receipt';
    END IF;
    SELECT a.value,a.ordinality INTO STRICT adjustment,ord
        FROM jsonb_array_elements(r.snapshot::jsonb->'adjustments') WITH ORDINALITY a
        WHERE a.value->'dimensions'=expected_dims AND a.value->>'account'=buyer_account
          AND a.value->>'currency'=currency_code;
    position_line := journal[2*ord-1];
    counterpart := journal[2*ord];
    rate := adjustment->'rate';
    IF rate->>'currency' IS DISTINCT FROM currency_code
       OR ((rate->>'rate')::numeric>0 AND (rate->>'rate_scale')::integer>0
           AND (rate->>'rate_date')::date<=e.posting_date) IS NOT TRUE
       OR nullif(btrim(rate->>'rate_source'),'') IS NULL
       OR (r.command::jsonb->'rates' @> jsonb_build_array(rate)) IS NOT TRUE THEN
        RAISE check_violation USING MESSAGE = 'Foreign service revaluation rate is missing from the reviewed receipt';
    END IF;
    SELECT * INTO balances FROM accounting.foreign_bank_position_at_entry(e,position_line,currency_code);
    target := accounting.fx_shipment_share((rate->>'rate')::numeric,balances.original*100,
        (rate->>'rate_scale')::numeric)/100;
    delta := target-balances.book;
    IF balances.original<=0 OR delta=0
       OR balances.original IS DISTINCT FROM (adjustment->>'original_balance')::numeric
       OR balances.book IS DISTINCT FROM (adjustment->>'book_balance')::numeric
       OR target IS DISTINCT FROM (adjustment->>'revalued_balance')::numeric
       OR delta IS DISTINCT FROM (adjustment->>'delta')::numeric
       OR position_line.account_code IS DISTINCT FROM buyer_account OR position_line.dimensions::jsonb IS DISTINCT FROM expected_dims
       OR position_line.currency<>'BYN' OR position_line.category<>'asset' OR position_line.cash
       OR position_line.amount<>abs(delta) OR position_line.side<>(CASE WHEN delta>0 THEN 'debit' ELSE 'credit' END)
       OR counterpart.currency<>'BYN' OR counterpart.cash OR counterpart.amount<>abs(delta)
       OR counterpart.side=position_line.side
       OR adjustment->>'monetary_side' IS DISTINCT FROM position_line.side
       OR adjustment->>'counterpart_side' IS DISTINCT FROM counterpart.side
       OR adjustment->>'counterpart' IS DISTINCT FROM counterpart.account_code
       OR counterpart.account_code IS DISTINCT FROM
           (p.currency_revaluation->>(CASE WHEN delta>0 THEN 'gain_account' ELSE 'loss_account' END))
       OR counterpart.dimensions::jsonb IS DISTINCT FROM coalesce(
           p.currency_revaluation::jsonb->(CASE WHEN delta>0 THEN 'gain_dimensions' ELSE 'loss_dimensions' END),'{}'::jsonb)
    THEN
        RAISE check_violation USING MESSAGE = 'Foreign service revaluation differs from its exact debt and carrying amount';
    END IF;
    RETURN jsonb_build_object('entry_id',e.id,'entry_digest',e.digest,'date',e.posting_date,
        'receipt_id',r.id,'receipt_digest',r.digest);
END $$;
