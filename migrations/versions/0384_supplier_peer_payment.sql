CREATE FUNCTION accounting.supplier_peer_reversal_pair(
    org integer, survivor integer, as_of date, known timestamptz
) RETURNS TABLE (
    reversal_entry integer, reversal_line integer, reversed_line integer, supplier_line integer,
    account_code text, dimensions jsonb, original_amount numeric
) LANGUAGE sql STABLE AS $pair$
  SELECT r.entry_id,debit.id,credit.id,position.id,position.account_code::text,
         position.dimensions::jsonb,position.amount
  FROM accounting.entry remaining
  JOIN accounting.line position ON position.entry_id=remaining.id
  JOIN accounting.pool_expense_reversal r ON r.organization_id=remaining.organization_id
  JOIN accounting.entry e ON e.id=r.entry_id AND e.organization_id=r.organization_id
  JOIN accounting.line credit ON credit.id=(r.basis->>'supplier_line_id')::integer
    AND credit.entry_id=r.original_entry_id AND credit.account_code=position.account_code
    AND credit.dimensions::jsonb=position.dimensions::jsonb
  JOIN accounting.line debit ON debit.entry_id=e.id AND debit.account_code=credit.account_code
    AND debit.dimensions::jsonb=credit.dimensions::jsonb AND debit.amount=credit.amount
  WHERE remaining.id=survivor AND remaining.organization_id=org AND remaining.posting_date<=as_of
    AND r.original_entry_id<>survivor AND r.entry_id>survivor AND e.correction_of=r.original_entry_id
    AND e.operation='pool_expense_reversal' AND e.rule_version='pool-expense-reversal-v2'
    AND r.basis->'supplier_payments'='{}'::jsonb AND e.posting_date<=as_of
    AND (known IS NULL OR (remaining.created_at<known AND e.created_at<known))
    AND position.account_code ~ '^60([.]|$)' AND position.side='credit' AND position.currency='BYN'
    AND position.category='liability' AND NOT position.cash
    AND debit.side='debit' AND debit.currency='BYN' AND debit.category='liability' AND NOT debit.cash
    AND accounting.pool_expense_has_only_unpaid_peers(org,r.original_entry_id,credit.id,r.entry_id)
$pair$;

CREATE FUNCTION accounting.supplier_peer_bank_target(org integer, movement accounting.line)
RETURNS integer LANGUAGE sql STABLE AS $bank$
  SELECT case (movement).side WHEN 'debit' THEN payment.expense_entry_id ELSE returned.expense_entry_id END
  FROM accounting.entry e
  JOIN accounting.bank_import_receipt receipt ON receipt.entry_id=e.id AND receipt.organization_id=org
  LEFT JOIN accounting.supplier_plan_fulfillment payment
    ON payment.entry_id=e.id AND payment.organization_id=org
  LEFT JOIN accounting.supplier_plan_payment_return returned
    ON returned.entry_id=e.id AND returned.organization_id=org
  WHERE e.id=(movement).entry_id AND e.organization_id=org AND e.operation='bank_settlement'
    AND e.rule_version='bank-byn-v1' AND e.correction_of IS NULL AND NOT e.opening
    AND (movement).account_code ~ '^60([.]|$)' AND (movement).currency='BYN'
    AND (movement).category='liability' AND (movement).amount>0 AND NOT (movement).cash
    AND receipt.settlement_account=(movement).account_code
    AND receipt.command::jsonb->'settlement_dimensions'=(movement).dimensions::jsonb
    AND (SELECT count(*) FROM accounting.line l
         WHERE l.entry_id=e.id AND l.account_code ~ '^60([.]|$)')=1
    AND (((movement).side='debit' AND payment.actual_byn=(movement).amount AND returned.entry_id IS NULL)
      OR ((movement).side='credit' AND returned.amount=(movement).amount AND payment.entry_id IS NULL))
$bank$;

CREATE FUNCTION accounting.supplier_peer_balance(org integer, survivor integer, as_of date, known timestamptz)
RETURNS numeric LANGUAGE sql STABLE AS $balance$
  WITH pair AS (
    SELECT * FROM accounting.supplier_peer_reversal_pair(org,survivor,as_of,known)
  ), movements AS (
    SELECT l.id, e.id AS entry_id, e.posting_date, CASE l.side WHEN 'credit' THEN l.amount ELSE -l.amount END AS amount,
           coalesce(l.entry_id>p.reversal_entry AND l.account_code=p.account_code
             AND l.dimensions::jsonb=p.dimensions AND accounting.supplier_peer_bank_target(org,l)=survivor,
             false) AS attributed
    FROM pair p JOIN accounting.entry e ON e.organization_id=org
    JOIN accounting.line l ON l.entry_id=e.id
    WHERE e.posting_date<=as_of AND (known IS NULL OR e.created_at<known)
      AND l.account_code ~ '^60([.]|$)'
      AND accounting.period_expense_reference(l.dimensions::jsonb,p.dimensions)
  ), balances AS (
    SELECT movements.*,
      sum(CASE WHEN attributed THEN amount ELSE 0 END) OVER (ORDER BY posting_date,entry_id,id) AS paid_delta
    FROM movements
  )
  SELECT p.original_amount+coalesce(sum(m.amount) FILTER (WHERE m.attributed),0)
  FROM pair p JOIN balances m ON true
  WHERE (SELECT count(*) FROM pair)=1
  GROUP BY p.original_amount,p.reversal_line,p.reversed_line,p.supplier_line
  HAVING count(*) FILTER (WHERE m.id IN (p.reversal_line,p.reversed_line,p.supplier_line))=3
    AND bool_and(m.id IN (p.reversal_line,p.reversed_line,p.supplier_line) OR m.attributed)
    AND p.original_amount+min(m.paid_delta)>=0
$balance$;

CREATE FUNCTION accounting.supplier_peer_bank_after_reversal(
    org integer, reversal integer, movement accounting.line
) RETURNS boolean LANGUAGE sql STABLE AS $exact$
  SELECT EXISTS (
    SELECT 1 FROM accounting.entry e
    JOIN LATERAL (SELECT accounting.supplier_peer_bank_target(org,movement) AS entry_id) survivor ON true
    JOIN LATERAL accounting.supplier_peer_reversal_pair(org,survivor.entry_id,e.posting_date,NULL) p
      ON p.reversal_entry=reversal
    WHERE e.id=(movement).entry_id AND e.organization_id=org AND e.id>reversal
      AND (movement).account_code=p.account_code AND (movement).dimensions::jsonb=p.dimensions
      AND accounting.supplier_peer_balance(org,survivor.entry_id,e.posting_date,NULL)>=0
  )
$exact$;

CREATE FUNCTION accounting.require_supplier_peer_bank_receipt() RETURNS trigger
LANGUAGE plpgsql AS $guard$
BEGIN
  IF EXISTS (
    SELECT 1 FROM accounting.pool_expense_reversal r
    JOIN accounting.entry e ON e.id=NEW.entry_id AND e.organization_id=r.organization_id
    JOIN accounting.line payable ON payable.id=(r.basis->>'supplier_line_id')::integer
    WHERE e.operation='bank_settlement' AND r.entry_id<>NEW.entry_id
      AND accounting.period_expense_reference(NEW.dimensions::jsonb,payable.dimensions::jsonb)
      AND NOT accounting.supplier_peer_bank_after_reversal(r.organization_id,r.entry_id,NEW)
  ) THEN
    RAISE EXCEPTION 'Supplier movement after reversal requires the exact remaining act and bank receipt';
  END IF;
  RETURN NULL;
END
$guard$;

CREATE CONSTRAINT TRIGGER require_supplier_peer_bank_receipt
  AFTER INSERT ON accounting.line DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW WHEN (NEW.account_code ~ '^60([.]|$)')
  EXECUTE FUNCTION accounting.require_supplier_peer_bank_receipt();
