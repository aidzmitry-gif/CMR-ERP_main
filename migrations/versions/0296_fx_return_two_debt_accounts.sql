CREATE FUNCTION accounting.fx_return_debt_account(settlement jsonb, account_code text)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $account$
    SELECT coalesce(account_code=settlement->>'account',false) OR EXISTS (
      SELECT 1 FROM jsonb_array_elements(coalesce(settlement->'debt_positions','[]'::jsonb)) p(value)
      WHERE p.value->>'account'=account_code
    );
$account$;

CREATE FUNCTION accounting.verify_fx_return_debt_positions(
    receipt accounting.shipment_return_accounting_receipt, anchor accounting.entry,
    selected_policy accounting.policy, buyer_code text, refund_code text,
    buyer_dimensions jsonb, currency_code text
) RETURNS TABLE(original numeric, book numeric, reduction_book numeric)
LANGUAGE plpgsql STABLE AS $positions$
DECLARE
    settlement jsonb := receipt.snapshot::jsonb #> '{fx_return_basis,settlement}';
    other_accounts text[];
    current_account text;
    position record;
    posted record;
    plan record;
    i integer := 0;
    portion numeric;
    portion_book numeric;
    remaining numeric := (receipt.snapshot::jsonb #>> '{fx_return_basis,totals,gross_original}')::numeric;
BEGIN
    SELECT array_agg(DISTINCT l.account_code ORDER BY l.account_code) INTO other_accounts
    FROM accounting.entry e
    JOIN accounting.line l ON l.entry_id=e.id
    WHERE e.organization_id=receipt.organization_id AND e.id<anchor.id
      AND l.account_code ~ '^62([.]|$)' AND l.account_code<>buyer_code
      AND l.dimensions->>'settlement_document'=buyer_dimensions->>'settlement_document';

    IF cardinality(other_accounts) IS DISTINCT FROM 1
       OR jsonb_typeof(settlement->'debt_positions') IS DISTINCT FROM 'array'
       OR jsonb_array_length(settlement->'debt_positions')<>2
       OR (selected_policy.currency_revaluation::jsonb->'monetary_accounts' ? buyer_code) IS NOT TRUE
       OR (selected_policy.currency_revaluation::jsonb->'monetary_accounts' ? other_accounts[1]) IS NOT TRUE
       OR other_accounts[1]=coalesce(refund_code,'')
       OR other_accounts[1]=coalesce(selected_policy.currency_revaluation->>'customer_advance_account','') THEN
        RAISE EXCEPTION 'Foreign return requires exactly two supported debt accounts of the same invoice';
    END IF;

    original := 0;
    book := 0;
    reduction_book := 0;
    FOREACH current_account IN ARRAY ARRAY[buyer_code,other_accounts[1]] LOOP
        SELECT * INTO STRICT position FROM accounting.fx_return_invoice_position(
            anchor,current_account,buyer_dimensions,currency_code,true
        );
        IF (position.original>=0 AND position.original<'Infinity'::numeric
            AND position.book>=0 AND position.book<'Infinity'::numeric
            AND (position.original<>0 OR position.book=0)) IS NOT TRUE THEN
            RAISE EXCEPTION 'Foreign return debt position has inconsistent nominal and carrying amounts';
        END IF;
        portion := least(position.original, remaining);
        portion_book := accounting.fx_shipment_share(position.book*100,portion,position.original)/100;
        SELECT * INTO STRICT plan FROM jsonb_to_record(settlement->'debt_positions'->i)
            AS p(account text, before_original numeric, before_byn numeric,
                 reduction_original numeric, reduction_byn numeric);
        IF ROW(plan.account,plan.before_original,plan.before_byn,plan.reduction_original,plan.reduction_byn)
           IS DISTINCT FROM ROW(current_account,position.original,position.book,portion,portion_book) THEN
            RAISE EXCEPTION 'Foreign return allocation differs from the required debt-account order';
        END IF;
        SELECT coalesce(sum(l.original_amount) FILTER (WHERE l.currency=currency_code),0) AS nominal,
               coalesce(sum(CASE WHEN l.side='credit' THEN l.amount ELSE -l.amount END),0) AS carrying
        INTO posted
        FROM jsonb_array_elements(receipt.snapshot::jsonb->'pages') p(value)
        JOIN accounting.line l ON l.entry_id=(p.value->>'entry_id')::integer
        WHERE l.account_code=current_account;
        IF ROW(posted.nominal,posted.carrying) IS DISTINCT FROM ROW(portion,portion_book) THEN
            RAISE EXCEPTION 'Foreign return ledger does not match the allocation for debt account %',current_account;
        END IF;
        original := original+position.original;
        book := book+position.book;
        reduction_book := reduction_book+portion_book;
        remaining := remaining-portion;
        i := i+1;
    END LOOP;
    RETURN NEXT;
END
$positions$;
