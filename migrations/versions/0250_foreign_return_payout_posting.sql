CREATE FUNCTION accounting.verify_foreign_return_payout(r accounting.bank_import_receipt)
RETURNS void LANGUAGE plpgsql AS $payout$
DECLARE
    payout jsonb := r.snapshot::jsonb->'return_payout';
    proof jsonb := r.snapshot::jsonb->'foreign_settlement';
    statement jsonb := r.snapshot::jsonb->'source_snapshot';
    currency_code text := statement->>'currency';
    anchor accounting.shipment_return_accounting_receipt%ROWTYPE;
    origin accounting.shipment_accounting_receipt%ROWTYPE;
    approval accounting.return_payout_request%ROWTYPE;
    position accounting.line%ROWTYPE;
    incoming accounting.bank_import_receipt%ROWTYPE;
    settle jsonb;
    valuation jsonb;
    incoming_party jsonb;
    incoming_position jsonb;
    fund jsonb;
    prior_original numeric;
    approved_paid numeric;
    total_funding numeric := 0;
    share numeric;
    used numeric;
    seen integer[] := ARRAY[]::integer[];
    invoice_ref text;
    credit_ref text;
    request_hash text;
    carrying numeric := (proof->>'allocated_book_amount')::numeric;
BEGIN
    -- Serialize competing allocations from different return receipts of the same book.
    PERFORM 1 FROM accounting.organization WHERE id=r.organization_id FOR UPDATE;
    IF currency_code IS NULL OR currency_code NOT IN ('USD','EUR') OR payout->>'currency' IS DISTINCT FROM currency_code
       OR statement->>'direction' IS DISTINCT FROM 'payment' OR statement->>'payer_unp' IS NULL
       OR r.command->>'cash_activity' IS DISTINCT FROM 'operating'
       OR r.amount IS DISTINCT FROM (statement->>'amount')::numeric
       OR r.amount IS DISTINCT FROM (payout->>'amount_original')::numeric THEN
        RAISE EXCEPTION 'Foreign return payout must match the expense statement' USING ERRCODE='23514';
    END IF;
    SELECT * INTO anchor FROM accounting.shipment_return_accounting_receipt
        WHERE id=(payout->>'return_receipt_id')::int AND organization_id=r.organization_id
          AND digest=payout->>'return_digest' FOR UPDATE;
    IF NOT FOUND OR anchor.posting_date>r.posting_date OR anchor.operation_date>r.operation_date THEN
        RAISE EXCEPTION 'Foreign payout requires its exact posted return' USING ERRCODE='23514';
    END IF;
    SELECT * INTO origin FROM accounting.shipment_accounting_receipt
        WHERE id=anchor.shipment_receipt_id AND organization_id=r.organization_id;
    valuation := origin.snapshot::jsonb->'fx_basis'->'valuation';
    settle := anchor.snapshot::jsonb->'fx_return_basis'->'settlement';
    invoice_ref := 'sales:document:'||(valuation->>'invoice_id');
    credit_ref := 'customer-return-credit:'||(valuation->>'invoice_id')||':'||anchor.quality_decision_id;
    SELECT * INTO position FROM accounting.line WHERE entry_id=r.entry_id ORDER BY id OFFSET 1 LIMIT 1;
    IF valuation IS NULL OR settle IS NULL OR position.id IS NULL
       OR valuation->>'invoice_id' IS DISTINCT FROM payout->>'invoice_id'
       OR valuation->>'invoice_version' IS DISTINCT FROM payout->>'invoice_version'
       OR settle->>'invoice_ref' IS DISTINCT FROM invoice_ref
       OR settle->>'currency' IS DISTINCT FROM currency_code
       OR payout->>'settlement_document' IS DISTINCT FROM credit_ref
       OR position.dimensions->>'settlement_document' IS DISTINCT FROM credit_ref
       OR position.dimensions->>'original_settlement_document' IS DISTINCT FROM invoice_ref
       OR position.dimensions->>'original_invoice_version' IS DISTINCT FROM valuation->>'invoice_version'
       OR position.dimensions->>'counterparty_unp' IS DISTINCT FROM statement->>'payer_unp'
       OR position.original_amount IS DISTINCT FROM r.amount
       OR carrying IS DISTINCT FROM (payout->>'carrying_byn')::numeric
       OR position.amount IS DISTINCT FROM (payout->>'documentary_byn')::numeric
       OR carrying-position.amount IS DISTINCT FROM (payout->>'exchange_result_byn')::numeric
       OR NOT EXISTS (
           SELECT 1 FROM accounting.line l
           JOIN accounting.entry e ON e.id=l.entry_id AND e.organization_id=r.organization_id
           JOIN jsonb_array_elements(anchor.snapshot::jsonb->'pages') page ON (page->>'entry_id')::int=e.id
           WHERE l.account_code=position.account_code AND l.dimensions::jsonb=position.dimensions::jsonb
             AND l.currency=currency_code AND l.original_amount>0 AND l.side='credit' AND l.category='liability'
       ) THEN
        RAISE EXCEPTION 'Foreign payout does not settle the exact customer return credit' USING ERRCODE='23514';
    END IF;

    SELECT * INTO approval FROM accounting.return_payout_request
        WHERE id=(payout->'approval'->>'request_id')::int AND receipt_id=anchor.id
          AND organization_id=r.organization_id AND receipt_digest=anchor.digest FOR UPDATE;
    IF NOT FOUND OR approval.state<>'approved' THEN
        RAISE EXCEPTION 'Foreign payout needs an approved request' USING ERRCODE='23514';
    END IF;
    request_hash := accounting.financial_sha(jsonb_build_object(
        'organization_id',approval.organization_id,'receipt_id',approval.receipt_id,'receipt_digest',approval.receipt_digest,
        'request_key',approval.request_key,'currency',currency_code,'amount_original',approval.amount::text,
        'reason',approval.reason,'requester',approval.requester));
    IF approval.request_digest IS DISTINCT FROM request_hash OR payout->'approval'->>'digest' IS DISTINCT FROM
        accounting.financial_sha(jsonb_build_object('request_id',approval.id,'request_digest',request_hash,
            'director',approval.director,'reason',approval.decision_reason,'decision','approved')) THEN
        RAISE EXCEPTION 'Foreign payout approval evidence differs from the stored decision' USING ERRCODE='23514';
    END IF;
    SELECT coalesce(sum(b.amount),0), coalesce(sum(b.amount) FILTER (
        WHERE b.snapshot->'return_payout'->'approval'->>'request_id'=approval.id::text),0)
      INTO prior_original, approved_paid
      FROM accounting.bank_import_receipt b WHERE b.organization_id=r.organization_id
        AND b.snapshot->'return_payout'->>'return_receipt_id'=anchor.id::text;
    IF prior_original+r.amount>(settle->>'refund_liability_original')::numeric OR approved_paid+r.amount>approval.amount
       OR (settle->>'refund_liability_original')::numeric-prior_original
            IS DISTINCT FROM (payout->>'before_original')::numeric
       OR (settle->>'refund_liability_original')::numeric-prior_original-r.amount
            IS DISTINCT FROM (payout->>'after_original')::numeric
       OR approval.amount-approved_paid-r.amount IS DISTINCT FROM (payout->'approval'->>'remaining_original')::numeric
       OR jsonb_typeof(payout->'funding') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Foreign payout exceeds or differs from the approved balance' USING ERRCODE='23514';
    END IF;

    FOR fund IN SELECT value FROM jsonb_array_elements(payout->'funding') LOOP
        IF coalesce(fund->>'amount_original','') !~ '^[0-9]{1,18}[.][0-9]{2}$' THEN
            RAISE EXCEPTION 'Foreign payout funding must contain exact currency cents' USING ERRCODE='23514';
        END IF;
        share := (fund->>'amount_original')::numeric;
        SELECT b.* INTO incoming FROM accounting.bank_import_receipt b JOIN accounting.entry e ON e.id=b.entry_id
          WHERE b.organization_id=r.organization_id AND e.organization_id=r.organization_id
            AND e.rule_version='bank-fx-v1' AND e.operation='bank_settlement' AND e.correction_of IS NULL
            AND b.entry_id=(fund->>'entry_id')::int AND b.entry_id<r.entry_id
            AND b.operation_date<=r.operation_date AND b.posting_date<=r.posting_date
            AND b.digest=fund->>'digest' AND b.digest=e.digest
            AND b.source_transaction_id::text=fund->>'source_transaction_id' AND b.source_digest=fund->>'source_digest';
        incoming_party := incoming.snapshot::jsonb->'source_snapshot';
        incoming_position := incoming.posting::jsonb->'lines'->1;
        IF NOT FOUND OR share<=0 OR incoming.entry_id=ANY(seen)
           OR incoming_party->>'currency' IS DISTINCT FROM currency_code
           OR incoming_party->>'direction' IS DISTINCT FROM 'receipt'
           OR incoming_party->>'payer_unp' IS DISTINCT FROM statement->>'payer_unp'
           OR (incoming.snapshot::jsonb->'foreign_settlement'->'customer_advance' IS NULL AND (
               incoming_position->>'account' IS DISTINCT FROM settle->>'account'
               OR incoming_position->'dimensions' IS DISTINCT FROM (
                   position.dimensions::jsonb-ARRAY['original_settlement_document','original_invoice_version']
                   || jsonb_build_object('settlement_document',invoice_ref))))
           OR (incoming.snapshot::jsonb->'foreign_settlement'->'customer_advance' IS NOT NULL AND NOT EXISTS (
               SELECT 1 FROM jsonb_array_elements(valuation->'advance_sources') a
               WHERE a->>'entry_id'=incoming.entry_id::text AND a->>'digest'=incoming.digest
                 AND (a->>'amount')::numeric=incoming.amount)) THEN
            RAISE EXCEPTION 'Foreign payout funding is not an original invoice receipt' USING ERRCODE='23514';
        END IF;
        SELECT coalesce(sum((item->>'amount_original')::numeric),0) INTO used
          FROM accounting.bank_import_receipt b
          CROSS JOIN LATERAL jsonb_array_elements(b.snapshot::jsonb->'return_payout'->'funding') item
          WHERE b.organization_id=r.organization_id AND b.snapshot->'return_payout'->>'currency'=currency_code
           AND item->>'entry_id'=incoming.entry_id::text;
        IF used+share>incoming.amount THEN
            RAISE EXCEPTION 'Foreign payout funding exceeds the original incoming amount' USING ERRCODE='23514';
        END IF;
        seen := array_append(seen,incoming.entry_id);
        total_funding := total_funding+share;
    END LOOP;
    IF total_funding IS DISTINCT FROM r.amount THEN
        RAISE EXCEPTION 'Foreign payout funding does not cover the bank amount' USING ERRCODE='23514';
    END IF;
END
$payout$;
