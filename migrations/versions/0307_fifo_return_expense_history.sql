-- Rebuild the effect of omitting one expense at the historical quantity boundaries.
-- The returned amount is signed and identifies the debit on which FIFO must replay it.
CREATE FUNCTION accounting.split_return_expense_share(
  org integer, package_key integer, return_key integer, quality_key integer
) RETURNS jsonb LANGUAGE plpgsql AS $share$
DECLARE package accounting.late_pool_package; receipt accounting.shipment_return_accounting_receipt;
        returned accounting.shipment_return_accounting_line; stock accounting.line;
        posted_groups jsonb; inventory_dims jsonb; without_expense jsonb; before_groups jsonb; after_groups jsonb;
        previous_qty numeric; full_qty numeric; grouped jsonb; total numeric; merged_count bigint;
BEGIN
  SELECT * INTO STRICT package FROM accounting.late_pool_package WHERE id=package_key AND organization_id=org;
  SELECT * INTO STRICT receipt FROM accounting.shipment_return_accounting_receipt
    WHERE id=return_key AND organization_id=org;
  IF NOT (receipt.snapshot::jsonb ? 'split_cogs') THEN
    RAISE EXCEPTION 'Expense share requires a split FIFO return receipt';
  END IF;
  PERFORM accounting.verify_split_return_journal(receipt.id);
  SELECT * INTO STRICT returned FROM accounting.shipment_return_accounting_line
    WHERE receipt_id=receipt.id AND quality_line_id=quality_key;
  SELECT item->'groups' INTO STRICT posted_groups FROM jsonb_array_elements(receipt.snapshot::jsonb->'split_cogs') item
    WHERE (item->>'quality_line_id')::integer=quality_key;
  SELECT * INTO STRICT stock FROM accounting.line WHERE id=returned.accounting_line_id
    AND entry_id=returned.accounting_entry_id;
  SELECT cost->'inventory_dimensions' INTO STRICT inventory_dims FROM accounting.shipment_accounting_receipt shipment
    CROSS JOIN LATERAL jsonb_array_elements(shipment.snapshot::jsonb->'costs') cost
    WHERE shipment.id=receipt.shipment_receipt_id AND shipment.organization_id=org AND cost->>'method'='fifo'
      AND cost->>'account'=stock.account_code AND cost#>>'{inventory_dimensions,lot}'=returned.original_lot
      AND cost#>>'{inventory_dimensions,warehouse}'=returned.warehouse
      AND cost#>>'{inventory_dimensions,sku}'=returned.sku_code;
  IF NOT EXISTS (
    SELECT 1 FROM accounting.entry expense
    CROSS JOIN LATERAL jsonb_array_elements(package.calculation->'pools') pool
    CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') movement
    WHERE expense.id=package.late_entry_id AND expense.organization_id=org
      AND expense.posting_date<=receipt.posting_date AND expense.id<receipt.anchor_entry_id
      AND movement->>'kind'='shipment_split' AND (movement->>'receipt_id')::integer=receipt.shipment_receipt_id
      AND movement#>>'{baseline,layers,0,inventory_account}'=stock.account_code
      AND movement#>'{baseline,layers,0,inventory_dimensions}'=inventory_dims
      AND jsonb_array_length(movement->'destinations')>0
  ) THEN
    RAISE EXCEPTION 'Expense package does not cover this historical FIFO return';
  END IF;
  without_expense := accounting.shipment_return_split_groups(org,receipt.shipment_receipt_id,returned.line_source,
    stock.account_code,inventory_dims,receipt.posting_date,receipt.anchor_entry_id,package.id);
  IF without_expense IS NOT NULL THEN
    SELECT coalesce(sum(prior.quantity),0) INTO previous_qty
    FROM accounting.shipment_return_accounting_receipt h
    JOIN accounting.shipment_return_accounting_line prior ON prior.receipt_id=h.id
    WHERE h.organization_id=org AND h.shipment_receipt_id=receipt.shipment_receipt_id
      AND h.posting_date<=receipt.posting_date AND h.anchor_entry_id<receipt.anchor_entry_id
      AND prior.line_source=returned.line_source AND prior.original_lot=returned.original_lot
      AND prior.receipt_line_id=returned.receipt_line_id AND prior.source_movement_id=returned.source_movement_id;
    full_qty := (without_expense->>'full_quantity')::numeric;
    before_groups := accounting.split_return_group_boundary(without_expense->'groups',previous_qty,
      full_qty,'adjusted_cents');
    after_groups := accounting.split_return_group_boundary(without_expense->'groups',previous_qty+returned.quantity,
      full_qty,'adjusted_cents');
  END IF;

  WITH actual AS (
    SELECT item,ord FROM jsonb_array_elements(posted_groups) WITH ORDINALITY AS p(item,ord)
  ), alternative AS (
    SELECT calc.item->>'account' AS account,calc.item->'dimensions' AS dimensions,calc.ord,
      ((calc.item->>'amount_cents')::numeric-(old.item->>'amount_cents')::numeric)/100 AS amount
    FROM jsonb_array_elements(after_groups) WITH ORDINALITY AS calc(item,ord)
    JOIN jsonb_array_elements(before_groups) WITH ORDINALITY AS old(item,ord) USING (ord)
  ), shares AS (
    SELECT a.item->'account' AS account,a.item->'dimensions' AS dimensions,a.ord,
      (a.item->>'adjusted_byn')::numeric -
        CASE WHEN without_expense IS NULL THEN (a.item->>'original_byn')::numeric ELSE alt.amount END AS amount
    FROM actual a LEFT JOIN alternative alt ON (alt.ord,alt.account,alt.dimensions)=
      (a.ord,a.item->>'account',a.item->'dimensions')
  )
  SELECT jsonb_agg(jsonb_build_object('account',account,'dimensions',dimensions,
                 'amount_byn',amount::numeric(20,2)::text) ORDER BY ord),sum(amount),count(amount)
  INTO grouped,total,merged_count FROM shares;
  IF merged_count<>jsonb_array_length(posted_groups) OR total IS NULL
     OR (without_expense IS NOT NULL AND jsonb_array_length(before_groups)<>merged_count)
     OR stock.amount-total<0 THEN
    RAISE EXCEPTION 'Expense share changes the verified FIFO return basis';
  END IF;
  RETURN jsonb_build_object('source_entry_id',stock.entry_id,'source_line_id',stock.id,
      'amount_byn',total::numeric(20,2)::text,'groups',grouped);
END
$share$;
