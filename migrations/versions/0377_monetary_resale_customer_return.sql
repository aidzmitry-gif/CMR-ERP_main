CREATE FUNCTION accounting.monetary_resale_return_basis(
    org integer, shipment_key integer, physical_source text, wms_line integer, incoming_movement integer
) RETURNS jsonb LANGUAGE sql STABLE AS $basis$
  WITH exact AS (
    SELECT s.act_digest,s.snapshot::jsonb AS snapshot,c AS cost,p.quantity,origin
    FROM accounting.shipment_accounting_receipt s
    JOIN accounting.entry anchor ON anchor.id=s.anchor_entry_id AND anchor.organization_id=org
      AND anchor.source=s.source AND anchor.operation='inventory_sale'
    JOIN wms.physical_shipment_act act ON act.id=(s.snapshot#>>'{act,act_id}')::integer
      AND act.organization_id=org AND act.digest=s.act_digest
      AND s.source='wms:physical-shipment:'||org::text||':'||act.source_key
    JOIN wms.shipment_return_stock_admission_line admission ON admission.organization_id=org
      AND admission.receipt_line_id=wms_line AND admission.source_movement_id=incoming_movement
      AND admission.accounting_line_id IS NOT NULL
    CROSS JOIN LATERAL accounting.read_monetary_return_fifo_source(
        org,admission.id,act.operation_date,s.anchor_entry_id) origin
    CROSS JOIN LATERAL accounting.quantity_return_act_slices(org,act.id,origin) p
    CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c
    WHERE s.organization_id=org AND s.id=shipment_key
      AND s.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
      AND s.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
      AND p.line_source=physical_source AND p.exact_origin IS TRUE
      AND c->>'method'='fifo' AND c->>'account'=origin->>'account_code'
      AND c->'inventory_dimensions'=origin->'inventory_dimensions'
      AND (c->>'issue_quantity')::numeric=p.quantity AND (c->>'issue_cost_byn')::numeric>0
      AND jsonb_array_length(c->'inventory_layers')=1
      AND (c#>'{inventory_layers,0,source_entry_id}',c#>'{inventory_layers,0,source_line_id}')=
          (origin->'entry_id',origin->'line_id')
  ), booked AS (
    SELECT x.*, mapping.account AS expense_account,mapping.dimensions AS expense_dimensions,
           sale.id AS sale_entry_id,stock.id AS sale_credit_line_id,expense.id AS sale_expense_line_id
    FROM exact x
    CROSS JOIN LATERAL (
      SELECT min(m->>'expense_account') AS account,min(coalesce(m->'expense_dimensions','{}'::jsonb)::text)::jsonb
                 AS dimensions
      FROM jsonb_array_elements(x.snapshot->'mapping') m
      WHERE m->>'line_source'=physical_source AND m->>'account'=x.cost->>'account'
        AND m->>'lot'=x.cost#>>'{inventory_dimensions,lot}'
      HAVING count(DISTINCT (m->>'expense_account',coalesce(m->'expense_dimensions','{}'::jsonb)))=1
        AND sum((m->>'quantity')::numeric)=x.quantity
        AND sum((m->>'cost_byn')::numeric)=(x.cost->>'issue_cost_byn')::numeric
    ) mapping
    CROSS JOIN LATERAL jsonb_array_elements(x.snapshot->'pages') page
    JOIN accounting.entry sale ON sale.id=(page->>'entry_id')::integer AND sale.organization_id=org
      AND sale.operation='inventory_sale' AND sale.digest=page->>'digest'
    JOIN accounting.line stock ON stock.entry_id=sale.id AND stock.side='credit'
      AND stock.category='asset' AND stock.currency='BYN' AND NOT stock.cash
      AND stock.account_code=x.cost->>'account' AND stock.dimensions::jsonb=x.cost->'inventory_dimensions'
      AND stock.quantity=x.quantity AND stock.amount=(x.cost->>'issue_cost_byn')::numeric
    JOIN LATERAL (
      SELECT l.* FROM accounting.line l WHERE l.entry_id=sale.id AND l.id<stock.id ORDER BY l.id DESC LIMIT 1
    ) expense ON expense.side='debit' AND expense.category='expense' AND expense.currency='BYN' AND NOT expense.cash
      AND expense.account_code=mapping.account AND expense.dimensions::jsonb=mapping.dimensions
      AND expense.quantity IS NULL AND expense.amount=stock.amount
    WHERE mapping.account ~ '^90[.]4([.]|$)' AND jsonb_typeof(mapping.dimensions)='object'
  )
  SELECT jsonb_build_object('act_digest',act_digest,'full_quantity',quantity::text,
      'original_cogs_byn',(cost->>'issue_cost_byn')::numeric(20,2)::text,
      'origin',origin,'sale_entry_id',sale_entry_id,'sale_credit_line_id',sale_credit_line_id,
      'sale_expense_line_id',sale_expense_line_id,
      'expense_account',expense_account,'expense_dimensions',expense_dimensions)
  FROM booked WHERE (SELECT count(*) FROM booked)=1;
$basis$;

CREATE FUNCTION accounting.verify_monetary_resale_customer_return(receipt_key integer)
RETURNS void LANGUAGE plpgsql AS $verify$
DECLARE header accounting.shipment_return_accounting_receipt; shipment accounting.shipment_accounting_receipt;
        returned record; correction record; proof jsonb; stock accounting.line; expense accounting.line;
        expected_sources jsonb; stored_sources jsonb; claims jsonb; previous_qty numeric; previous_value numeric;
        quantity numeric; book numeric; sold_removed numeric; prior_removed numeric; unit_cost numeric; checked integer := 0;
BEGIN
    SELECT * INTO STRICT header FROM accounting.shipment_return_accounting_receipt WHERE id=receipt_key;
    SELECT * INTO STRICT shipment FROM accounting.shipment_accounting_receipt WHERE id=header.shipment_receipt_id;
    claims := header.snapshot::jsonb->'monetary_resale_origins';
    FOR returned IN
        SELECT l.* FROM accounting.shipment_return_accounting_line l
        JOIN wms.shipment_return_stock_admission_line admission
          ON admission.organization_id=header.organization_id AND admission.receipt_line_id=l.receipt_line_id
          AND admission.source_movement_id=l.source_movement_id AND admission.accounting_line_id IS NOT NULL
        WHERE l.receipt_id=receipt_key AND shipment.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
          AND shipment.command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1'
    LOOP
        proof := accounting.monetary_resale_return_basis(header.organization_id,shipment.id,
            returned.line_source,returned.receipt_line_id,returned.source_movement_id);
        IF proof IS NULL OR returned.late_cogs_byn<>0 OR returned.accounting_line_id IS NULL OR
           (SELECT count(*) FROM jsonb_array_elements(claims) claim
             WHERE claim=jsonb_build_object('quality_line_id',returned.quality_line_id,'basis',proof))<>1 THEN
            RAISE EXCEPTION 'Return on resale requires the exact posted origin and cost proof';
        END IF;
        -- Separate later expenses need their own scoped allocation evidence.
        IF EXISTS (
            SELECT 1 FROM accounting.late_pool_package p
            JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=header.organization_id
            CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'pools') pool
            CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') m
            WHERE p.organization_id=header.organization_id AND e.posting_date<=header.posting_date
              AND e.id<header.anchor_entry_id AND m->>'kind'='entry' AND m->'entry_id'=proof->'sale_entry_id'
              AND m->'shipment_credit_line_id'=proof->'sale_credit_line_id' AND (m->>'delta_byn')::numeric<>0
        ) THEN RAISE EXCEPTION 'Return on resale requires reconciliation of subsequent expenses'; END IF;
        SELECT coalesce(sum(l.quantity),0),coalesce(sum(l.original_cogs_byn),0)
        INTO previous_qty,previous_value
        FROM accounting.shipment_return_accounting_receipt h
        JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
        WHERE h.organization_id=header.organization_id AND h.shipment_receipt_id=shipment.id
          AND h.anchor_entry_id<header.anchor_entry_id AND h.posting_date<=header.posting_date
          AND (l.line_source,l.original_lot,l.receipt_line_id,l.source_movement_id)=
              (returned.line_source,returned.original_lot,returned.receipt_line_id,returned.source_movement_id);
        expected_sources := '[]'; sold_removed := 0; prior_removed := 0;
        FOR correction IN
            SELECT rev.entry_id,rev.original_entry_id,
                   coalesce(sum(amount) FILTER (WHERE kind='sold'),0) AS sold,
                   coalesce(sum(amount) FILTER (WHERE kind='inventory'),0) AS prior
            FROM accounting.pool_expense_reversal rev
            JOIN accounting.entry e ON e.id=rev.entry_id AND e.organization_id=header.organization_id
            JOIN accounting.entry original ON original.id=rev.original_entry_id AND original.organization_id=e.organization_id
            JOIN accounting.entry sale ON sale.id=(proof->>'sale_entry_id')::integer
            CROSS JOIN LATERAL jsonb_array_elements(rev.basis->'lines') adjustment
            CROSS JOIN LATERAL (
              SELECT adjustment->>'kind' AS kind,
                     CASE WHEN adjustment->>'side'='debit' THEN -(adjustment->>'amount_byn')::numeric
                          ELSE coalesce(adjustment->>'credit_byn',adjustment->>'amount_byn')::numeric END AS amount
            ) row_data
            WHERE rev.organization_id=header.organization_id AND e.id<header.anchor_entry_id
              AND e.posting_date<=header.posting_date AND (original.posting_date,original.id)<(sale.posting_date,sale.id)
              AND (kind='sold' AND adjustment->'shipment_credit_line_id'=proof->'sale_credit_line_id'
                   AND adjustment->'source_entry_id'=proof->'sale_entry_id'
                   AND adjustment->'source_line_id'=proof->'sale_expense_line_id'
                OR kind='inventory' AND EXISTS (
                    SELECT 1 FROM accounting.shipment_return_accounting_receipt earlier
                    JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=earlier.id
                    WHERE earlier.organization_id=header.organization_id AND earlier.shipment_receipt_id=shipment.id
                      AND earlier.anchor_entry_id<e.id AND earlier.posting_date<=e.posting_date
                      AND (l.line_source,l.original_lot,l.receipt_line_id,l.source_movement_id)=
                          (returned.line_source,returned.original_lot,returned.receipt_line_id,returned.source_movement_id)
                      AND (adjustment->'source_entry_id',adjustment->'source_line_id')=
                          (to_jsonb(l.accounting_entry_id),to_jsonb(l.accounting_line_id))))
            GROUP BY rev.entry_id,rev.original_entry_id,e.posting_date ORDER BY e.posting_date,rev.entry_id
        LOOP
            PERFORM accounting.verify_pool_expense_reversal(correction.entry_id);
            sold_removed := sold_removed+correction.sold;
            prior_removed := prior_removed+correction.prior;
            expected_sources := expected_sources||jsonb_build_object(
                'expense_entry_id',correction.original_entry_id,'reversal_entry_id',correction.entry_id,
                'shipment_credit_line_id',proof->'sale_credit_line_id','sold_byn',correction.sold::numeric(20,2)::text,
                'previous_returns_byn',correction.prior::numeric(20,2)::text);
        END LOOP;
        SELECT item->'sources' INTO stored_sources
        FROM jsonb_array_elements(header.snapshot::jsonb->'embedded_expense_reversals') item
        WHERE item->'quality_line_id'=to_jsonb(returned.quality_line_id);
        IF expected_sources IS DISTINCT FROM coalesce(stored_sources,'[]'::jsonb) THEN
            RAISE EXCEPTION 'Return on resale differs from the verified freight correction';
        END IF;
        quantity := (proof->>'full_quantity')::numeric;
        book := ((proof->>'original_cogs_byn')::numeric-sold_removed-prior_removed)*100;
        IF book<0 OR previous_qty+returned.quantity>quantity OR (previous_value-prior_removed)*100<>
            accounting.round_itemized_cost(book,previous_qty,quantity) THEN
            RAISE EXCEPTION 'Return on resale has an inconsistent carrying amount or history';
        END IF;
        unit_cost := (accounting.round_itemized_cost(book,previous_qty+returned.quantity,quantity)
                      -accounting.round_itemized_cost(book,previous_qty,quantity))/100;
        SELECT * INTO STRICT stock FROM accounting.line WHERE id=returned.accounting_line_id
          AND entry_id=returned.accounting_entry_id;
        SELECT * INTO STRICT expense FROM accounting.line WHERE entry_id=stock.entry_id AND id>stock.id
          ORDER BY id LIMIT 1;
        IF unit_cost<=0 OR returned.original_cogs_byn<>unit_cost OR returned.restored_cost_byn<>unit_cost
           OR expense.account_code IS DISTINCT FROM proof->>'expense_account'
           OR expense.dimensions::jsonb IS DISTINCT FROM proof->'expense_dimensions'
           OR expense.amount<>unit_cost OR expense.side<>'credit' OR expense.category<>'expense'
           OR expense.currency<>'BYN' OR expense.cash OR expense.quantity IS NOT NULL THEN
            RAISE EXCEPTION 'Return on resale cost differs from the original sale and verified corrections';
        END IF;
        checked := checked+1;
    END LOOP;
    IF coalesce(jsonb_array_length(claims),0)<>checked THEN
        RAISE EXCEPTION 'Resale origin claims must cover the exact monetary return lines';
    END IF;
END $verify$;
