-- Return offsets use the verified document key. They can occupy a page
-- containing no foreign line of its own when a large return spans pages.
CREATE FUNCTION accounting.fx_return_carry_currency(e accounting.entry,l accounting.line)
RETURNS text LANGUAGE sql STABLE AS $fx_return$
  SELECT b.value->'settlement'->>'currency'
  FROM accounting.shipment_return_accounting_receipt r
  JOIN accounting.source_control c
    ON (c.organization_id,c.source,c.version,c.entry_id)=(r.organization_id,r.source,1,r.anchor_entry_id)
  JOIN accounting.policy policy ON policy.id=r.policy_id AND policy.organization_id=r.organization_id
  CROSS JOIN LATERAL (SELECT r.snapshot::jsonb->'fx_return_basis') b(value)
  CROSS JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'pages') p(value)
  WHERE l.currency='BYN' AND l.original_amount IS NULL AND e.id=l.entry_id
    AND e.operation='customer_return' AND e.rule_version='fx-return-v1:'||r.basis_digest
    AND r.organization_id=e.organization_id AND r.source=split_part(e.source,':part:',1)
    AND p.value->'entry_id'=to_jsonb(e.id) AND p.value->>'digest'=e.digest
    AND (
      (l.account_code=b.value->'settlement'->>'account' AND l.category='asset'
       AND l.dimensions->>'settlement_document'=b.value->'settlement'->>'invoice_ref')
      OR (l.category='liability' AND l.account_code=policy.document_posting->'sales'->>'return_credit_account'
          AND l.dimensions->>'original_settlement_document'=b.value->'settlement'->>'invoice_ref'
          AND l.dimensions->>'settlement_document'='customer-return-credit:'
            ||split_part(b.value->'settlement'->>'invoice_ref',':',3)||':'||r.quality_decision_id)
    );
$fx_return$;

-- Keep returns in the same carrying position used to verify subsequent bank postings.
DO $install$
DECLARE
  definition text := pg_get_functiondef('accounting.foreign_bank_position_at_entry(accounting.entry,accounting.line,text)'::regprocedure);
  previous constant text := 'OR accounting.fx_shipment_carry_currency(history,line)=currency_code';
BEGIN
  IF cardinality(string_to_array(definition,previous))<>2 THEN
    RAISE EXCEPTION 'Unexpected foreign bank carrying position baseline';
  END IF;
  EXECUTE replace(definition,previous,previous||E'\n          OR accounting.fx_return_carry_currency(history,line)=currency_code');
END
$install$;

CREATE FUNCTION accounting.fx_return_invoice_position(anchor accounting.entry,buyer_code text,
    buyer_dimensions jsonb,fx_currency text) RETURNS TABLE(original numeric,book numeric)
LANGUAGE plpgsql STABLE AS $fx_return$
DECLARE
  probe accounting.line%ROWTYPE;
  invoice_ref text := buyer_dimensions->>'settlement_document';
BEGIN
  IF EXISTS (
    SELECT 1 FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
    WHERE e.organization_id=anchor.organization_id AND e.id<anchor.id AND e.posting_date>anchor.posting_date
      AND l.account_code ~ '^62([.]|$)' AND l.dimensions->>'settlement_document'=invoice_ref
  ) THEN
    RAISE EXCEPTION 'Foreign return requires reconciliation of a later invoice movement';
  END IF;
  -- Before using the shared valuation, ensure every relevant ledger line is
  -- attached to its protected source. Unclassified BYN legs are ambiguous.
  IF EXISTS (
    SELECT 1 FROM accounting.entry e
    JOIN accounting.line l ON l.entry_id=e.id
    LEFT JOIN accounting.bank_import_receipt bank ON bank.entry_id=e.id AND bank.organization_id=e.organization_id
    LEFT JOIN accounting.fx_revaluation_receipt fx ON fx.entry_id=e.id AND fx.organization_id=e.organization_id
    WHERE e.organization_id=anchor.organization_id AND e.id<anchor.id AND e.posting_date<=anchor.posting_date
      AND l.account_code ~ '^62([.]|$)' AND l.dimensions->>'settlement_document'=invoice_ref
      AND (
        l.account_code<>buyer_code OR l.dimensions::jsonb IS DISTINCT FROM buyer_dimensions
        OR l.category<>'asset' OR l.cash
        OR CASE
          WHEN e.rule_version='bank-fx-v1' THEN (
            bank.snapshot->'source_snapshot'->>'currency'=fx_currency
            AND bank.snapshot->'source_snapshot'->>'direction'='receipt'
            AND nullif(buyer_dimensions->>'counterparty_unp','') IS NOT NULL
            AND bank.snapshot->'source_snapshot'->>'payer_unp'=buyer_dimensions->>'counterparty_unp'
            AND bank.posting->'lines'->1->>'currency'=fx_currency
            AND bank.posting::jsonb->'lines'->1->'dimensions'=buyer_dimensions
            AND ((l.currency=fx_currency AND l.side='credit')
                 OR (l.currency='BYN' AND 3=(SELECT count(*) FROM accounting.line ordinal_line
                  WHERE ordinal_line.entry_id=e.id AND ordinal_line.id<=l.id)))) IS NOT TRUE
          WHEN starts_with(e.rule_version,'fx-shipment-v1:') THEN NOT EXISTS (
            SELECT 1 FROM accounting.shipment_accounting_receipt s
            JOIN accounting.source_control c
              ON (c.organization_id,c.source,c.version,c.entry_id)=(s.organization_id,s.source,1,s.anchor_entry_id)
            CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'pages') p(value)
            WHERE s.organization_id=e.organization_id AND s.source=split_part(e.source,':part:',1)
              AND s.command->>'format'='fx-shipment-v1'
              AND s.snapshot->'fx_basis'->'valuation'->>'currency'=fx_currency
              AND 'sales:document:'||(s.snapshot->'fx_basis'->'valuation'->>'invoice_id')=invoice_ref
              AND p.value->'entry_id'=to_jsonb(e.id) AND p.value->>'digest'=e.digest
              AND ((l.currency=fx_currency AND l.side='debit') OR
                   accounting.fx_shipment_carry_currency(e,l)=fx_currency)
          )
          WHEN e.operation='fx_revaluation' THEN NOT EXISTS (
            SELECT 1 FROM jsonb_array_elements(fx.snapshot::jsonb->'adjustments') WITH ORDINALITY p(value,n)
            WHERE l.currency='BYN' AND p.value->>'currency'=fx_currency AND p.value->>'account'=buyer_code
              AND p.value->'dimensions'=buyer_dimensions
              AND 2*p.n-1=(SELECT count(*) FROM accounting.line ordinal_line
                           WHERE ordinal_line.entry_id=e.id AND ordinal_line.id<=l.id)
          )
          WHEN starts_with(e.rule_version,'fx-return-v1:') THEN NOT (
            accounting.fx_return_carry_currency(e,l) IS NOT DISTINCT FROM fx_currency
            OR (l.currency=fx_currency AND l.side='credit' AND EXISTS (
              SELECT 1 FROM accounting.shipment_return_accounting_receipt s
              JOIN accounting.source_control c
                ON (c.organization_id,c.source,c.version,c.entry_id)=(s.organization_id,s.source,1,s.anchor_entry_id)
              CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'pages') p(value)
              WHERE s.organization_id=e.organization_id AND s.source=split_part(e.source,':part:',1)
                AND e.rule_version='fx-return-v1:'||s.basis_digest
                AND s.snapshot->'fx_return_basis'->'settlement'->>'currency'=fx_currency
                AND s.snapshot->'fx_return_basis'->'settlement'->>'invoice_ref'=invoice_ref
                AND p.value->'entry_id'=to_jsonb(e.id) AND p.value->>'digest'=e.digest
            )))
          ELSE true
        END
      )
  ) THEN
    RAISE EXCEPTION 'Foreign return debt history contains an unverified invoice movement';
  END IF;

  probe.account_code := buyer_code;
  probe.dimensions := buyer_dimensions;
  RETURN QUERY SELECT * FROM accounting.foreign_bank_position_at_entry(anchor,probe,fx_currency);
END
$fx_return$;

-- Determine the cumulative original and BYN reduction from the sealed act
-- and the quantity approved for this return, before trusting the journal.
CREATE FUNCTION accounting.validate_fx_return_commercial(r accounting.shipment_return_accounting_receipt,
    shipment accounting.shipment_accounting_receipt,policy accounting.policy,
    buyer_code text,refund_code text) RETURNS void
LANGUAGE plpgsql AS $fx_return$
DECLARE
  basis jsonb := r.snapshot->'fx_return_basis';
  original_basis jsonb := shipment.snapshot->'fx_basis';
  exchange_result numeric := (basis->'settlement'->>'exchange_result_byn')::numeric;
  act_key integer;
  totals record;
BEGIN
  SELECT act_id INTO STRICT act_key FROM wms.shipment_return_intake WHERE id=r.intake_id;
  IF EXISTS (
    SELECT 1 FROM wms.shipment_return_intake w
    WHERE w.organization_id=r.organization_id AND w.act_id=act_key
      AND w.id<r.intake_id AND NOT EXISTS (
        SELECT 1 FROM accounting.shipment_return_accounting_receipt prior
        WHERE prior.organization_id=r.organization_id AND prior.shipment_receipt_id=shipment.id
          AND prior.intake_id=w.id AND prior.anchor_entry_id<r.anchor_entry_id
          AND prior.posting_date<=r.posting_date
      )
  ) THEN
    RAISE EXCEPTION 'Foreign return requires every earlier intake to be posted first';
  END IF;
  IF EXISTS (
    SELECT 1 FROM wms.shipment_return_quality_decision_line q
    LEFT JOIN wms.physical_shipment_line l ON l.act_id=act_key AND l.source=q.line_source
    WHERE q.decision_id=r.quality_decision_id AND l.id IS NULL
  ) THEN
    RAISE EXCEPTION 'Foreign return QC cannot be assigned to an original invoice line';
  END IF;

  IF EXISTS (
    WITH current_quantity AS (
      SELECT original_line.line_no,sum(q.expected_quantity) AS received
      FROM wms.shipment_return_quality_decision_line q
      JOIN wms.physical_shipment_line original_line ON original_line.act_id=act_key AND original_line.source=q.line_source
      WHERE q.decision_id=r.quality_decision_id GROUP BY original_line.line_no
    ), prior_quantity AS (
      SELECT original_line.line_no,sum(rl.quantity) AS received
      FROM accounting.shipment_return_accounting_receipt prior
      JOIN accounting.shipment_return_accounting_line rl ON rl.receipt_id=prior.id
      JOIN wms.physical_shipment_line original_line ON original_line.act_id=act_key AND original_line.source=rl.line_source
      WHERE prior.shipment_receipt_id=shipment.id AND prior.organization_id=r.organization_id
        AND prior.anchor_entry_id<r.anchor_entry_id AND prior.posting_date<=r.posting_date
      GROUP BY original_line.line_no
    ), underlying AS (
      SELECT cq.line_no,cq.received AS quantity,coalesce(prior.received,0) AS previous_quantity,
             frozen.quantity AS full_quantity,frozen.gross,frozen.net,frozen.gross_byn,frozen.net_byn
      FROM current_quantity cq
      LEFT JOIN prior_quantity prior USING(line_no)
      LEFT JOIN jsonb_to_recordset(original_basis->'valuation'->'lines')
        frozen(line_no int, quantity numeric, gross numeric, net numeric, gross_byn numeric, net_byn numeric)
        USING(line_no)
    ), cumulative_gross AS (
      SELECT u.*,
        accounting.fx_shipment_share(gross*100,previous_quantity,full_quantity) AS old_gross,
        accounting.fx_shipment_share(gross*100,previous_quantity+quantity,full_quantity) AS new_gross,
        accounting.fx_shipment_share(gross_byn*100,previous_quantity,full_quantity) AS old_gross_byn,
        accounting.fx_shipment_share(gross_byn*100,previous_quantity+quantity,full_quantity) AS new_gross_byn
      FROM underlying u
    ), deltas AS (
      SELECT g.line_no,g.quantity,g.previous_quantity,g.full_quantity,
             (new_gross-old_gross)/100 AS gross_original,
             (new_gross_byn-old_gross_byn)/100 AS gross_byn,
             (accounting.fx_shipment_share(net*100,new_gross,gross*100)
              -accounting.fx_shipment_share(net*100,old_gross,gross*100))/100 AS net_original,
             (accounting.fx_shipment_share(net_byn*100,new_gross_byn,gross_byn*100)
              -accounting.fx_shipment_share(net_byn*100,old_gross_byn,gross_byn*100))/100 AS net_byn
      FROM cumulative_gross g
    ), expected AS (
      SELECT line_no,quantity,previous_quantity,gross_original,net_original,gross_original-net_original AS vat_original,
             gross_byn,net_byn,gross_byn-net_byn AS vat_byn
      FROM deltas WHERE full_quantity>0 AND quantity>0 AND previous_quantity+quantity<=full_quantity
        AND net_original>=0 AND gross_original>=net_original AND net_byn>=0 AND gross_byn>=net_byn
    ), claimed AS (
      SELECT * FROM jsonb_to_recordset(basis->'commercial_lines') l(line_no int,quantity numeric,previous_quantity numeric,
        gross_original numeric,net_original numeric,vat_original numeric,gross_byn numeric,net_byn numeric,vat_byn numeric)
    )
    (SELECT * FROM expected EXCEPT ALL SELECT * FROM claimed)
    UNION ALL (SELECT * FROM claimed EXCEPT ALL SELECT * FROM expected)
    UNION ALL (SELECT line_no,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL
               FROM underlying WHERE (full_quantity>0 AND quantity>0 AND previous_quantity+quantity<=full_quantity) IS NOT TRUE)
  ) THEN
    RAISE EXCEPTION 'Foreign return commercial amounts differ from the original invoice line and QC quantity';
  END IF;

  SELECT sum(gross_original) AS gross_original,sum(net_original) AS net_original,sum(vat_original) AS vat_original,
         sum(gross_byn) AS gross_byn,sum(net_byn) AS net_byn,sum(vat_byn) AS vat_byn
    INTO totals FROM jsonb_to_recordset(basis->'commercial_lines')
      c(gross_original numeric,net_original numeric,vat_original numeric,gross_byn numeric,net_byn numeric,vat_byn numeric);
  IF ROW(totals.gross_original,totals.net_original,totals.vat_original,totals.gross_byn,totals.net_byn,totals.vat_byn)
     IS DISTINCT FROM ROW((basis->'totals'->>'gross_original')::numeric,(basis->'totals'->>'net_original')::numeric,
       (basis->'totals'->>'vat_original')::numeric,(basis->'totals'->>'gross_byn')::numeric,
       (basis->'totals'->>'net_byn')::numeric,(basis->'totals'->>'vat_byn')::numeric) THEN
    RAISE EXCEPTION 'Foreign return commercial totals differ from the verified invoice lines';
  END IF;

  IF EXISTS (
    WITH frozen AS (
      SELECT a.* FROM jsonb_to_recordset(original_basis->'draft_lines')
        a(line_no int,role text,account text,"side" text,dimensions jsonb)
      WHERE a.role IN ('sales_revenue','vat_on_revenue','vat_payable')
    ), expected AS (
      SELECT f.account,
             CASE f.side WHEN 'credit' THEN 'debit' ELSE 'credit' END AS side,
             CASE f.role WHEN 'sales_revenue' THEN c.gross_byn ELSE c.vat_byn END AS amount,
             f.dimensions,NULL::numeric AS quantity
      FROM frozen f JOIN jsonb_to_recordset(basis->'commercial_lines')
        c(line_no int,gross_byn numeric,vat_byn numeric) USING(line_no)
      WHERE CASE f.role WHEN 'sales_revenue' THEN c.gross_byn ELSE c.vat_byn END>0
      UNION ALL
      SELECT x.account,x.side,x.amount,x.dimensions,x.quantity
      FROM jsonb_to_recordset(basis->'return_lines') c(
        restored_cost_byn numeric,quantity numeric,inventory_account text,inventory_dimensions jsonb,
        expense_account text,expense_dimensions jsonb)
      CROSS JOIN LATERAL (VALUES
        (c.inventory_account,'debit',c.restored_cost_byn,c.inventory_dimensions,c.quantity),
        (c.expense_account,'credit',c.restored_cost_byn,c.expense_dimensions,NULL::numeric)
      ) x(account,side,amount,dimensions,quantity)
    ), actual AS (
      SELECT l.account_code AS account,l.side,l.amount,l.dimensions::jsonb,l.quantity
      FROM jsonb_array_elements(r.snapshot::jsonb->'pages') p(value)
      JOIN accounting.line l ON l.entry_id=(p.value->>'entry_id')::integer
      WHERE l.account_code IS DISTINCT FROM buyer_code AND l.account_code IS DISTINCT FROM refund_code
    ), difference AS (
      SELECT * FROM actual EXCEPT ALL SELECT * FROM expected
    ), exchange_contract AS (
      SELECT
        CASE WHEN exchange_result>0 THEN policy.currency_revaluation->>'gain_account'
             ELSE policy.currency_revaluation->>'loss_account' END AS account,
        CASE WHEN exchange_result>0 THEN 'credit' ELSE 'debit' END AS side,
        coalesce(policy.currency_revaluation::jsonb->(
          CASE WHEN exchange_result>0 THEN 'gain_dimensions' ELSE 'loss_dimensions' END),'{}'::jsonb) AS dimensions
    )
    (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
    UNION ALL (
      SELECT d.* FROM difference d CROSS JOIN exchange_contract c
      WHERE exchange_result=0 OR d.amount<=0 OR d.quantity IS NOT NULL
         OR ROW(d.account,d.side,d.dimensions) IS DISTINCT FROM ROW(c.account,c.side,c.dimensions)
    )
    UNION ALL (
      SELECT NULL,NULL,NULL,NULL,NULL FROM difference HAVING coalesce(sum(amount),0)<>abs(exchange_result)
    )
  ) THEN
    RAISE EXCEPTION 'Foreign return journal differs from its expected sales, VAT, cost and exchange lines';
  END IF;
END
$fx_return$;

CREATE FUNCTION accounting.validate_fx_return_expense_debits(expense accounting.late_cost_receipt)
RETURNS void LANGUAGE plpgsql AS $fx_return$
DECLARE
  sources jsonb;
  primary_sources jsonb;
  cost_basis text;
  capitalized_cents numeric := (expense.command::jsonb#>>'{allocation,capitalizable_amount_byn}')::numeric*100;
BEGIN
  SELECT rev.document::jsonb->'receipt_lines',policy.late_cost_allocation::jsonb->>'basis'
  INTO STRICT sources,cost_basis
  FROM procurement.additional_expense_revision rev
  JOIN procurement.additional_expense_document doc ON doc.id=rev.expense_id
  JOIN accounting.entry e ON e.id=expense.entry_id AND e.organization_id=doc.organization_id
  JOIN accounting.policy policy ON policy.id=e.policy_id AND policy.organization_id=e.organization_id
  JOIN accounting.source_control c ON c.entry_id=e.id AND c.organization_id=e.organization_id
    AND c.source=e.source AND c.version=e.source_version
  WHERE rev.expense_id=expense.expense_id AND rev.version=expense.source_version
    AND e.organization_id=expense.organization_id AND e.operation='inventory_late_cost'
    AND e.source='procurement:additional-expense:'||expense.expense_id
    AND e.source_version=expense.source_version AND e.digest=expense.digest
    AND policy.late_cost_allocation::jsonb->>'rounding'='largest_remainder_cent';
  IF (cost_basis IN ('quantity','received_value') AND capitalized_cents>0 AND capitalized_cents<'Infinity'::numeric
      AND capitalized_cents=trunc(capitalized_cents)) IS NOT TRUE THEN
    RAISE EXCEPTION 'Foreign return late expense requires a supported posted allocation basis';
  END IF;

  -- Use posted receipt accounts and analytics for both history and remaining value.
  SELECT jsonb_agg(to_jsonb(source_line)) INTO primary_sources FROM (
      SELECT s.receipt_id,s.version,s.line_number,acquisition.account_code,
             acquisition.dimensions::jsonb AS dimensions,acquisition.quantity AS received_quantity,
             acquisition.amount AS received_value
      FROM jsonb_to_recordset(sources) s(receipt_id integer,version integer,line_number integer)
      JOIN accounting.entry anchor ON anchor.id=expense.entry_id
      LEFT JOIN procurement.receipt_posting booked ON booked.receipt_id=s.receipt_id AND booked.version=s.version
      LEFT JOIN procurement.receipt_revision rev ON rev.receipt_id=booked.receipt_id AND rev.version=booked.version
      LEFT JOIN accounting.entry origin ON origin.id=booked.entry_id AND origin.digest=booked.digest
        AND origin.organization_id=expense.organization_id AND origin.operation='inventory_purchase'
        AND (origin.posting_date,origin.id)<=(anchor.posting_date,anchor.id) AND origin.id<anchor.id
      LEFT JOIN LATERAL (
        SELECT l.* FROM accounting.line l WHERE l.entry_id=origin.id ORDER BY l.id
        OFFSET (SELECT coalesce(sum(1+CASE WHEN (p.item->>'vat_amount')::numeric>0 THEN 1 ELSE 0 END),0)
          FROM jsonb_array_elements(rev.document::jsonb->'items') WITH ORDINALITY p(item,position)
          WHERE p.position<s.line_number)
        LIMIT 1
      ) acquisition ON rev.document::jsonb->'items'->(s.line_number-1) IS NOT NULL
        AND s.line_number>0 AND acquisition.category='asset' AND acquisition.side='debit'
        AND acquisition.currency='BYN' AND acquisition.quantity>0 AND acquisition.amount>0 AND NOT acquisition.cash
  ) source_line;

  -- Reported destinations cannot select, reclassify or omit the movements to verify.
  IF primary_sources IS NULL OR EXISTS (
    WITH source_lines AS (
      SELECT * FROM jsonb_to_recordset(primary_sources)
        s(receipt_id integer,version integer,line_number integer,account_code text,dimensions jsonb,
          received_quantity numeric,received_value numeric)
    ), expected AS (
      SELECT s.receipt_id,s.version,s.line_number,
             CASE WHEN movement.operation='inventory_issue' AND starts_with(movement.source,'production:material:')
               THEN 'production' ELSE 'disposed' END AS destination,
             movement.id AS entry_id,
             (SELECT count(*) FROM accounting.line l WHERE l.entry_id=movement.id AND l.id<=disposal.id) AS position,
             disposal.quantity, debit.account_code AS expense_account,debit.dimensions::jsonb AS expense_dimensions
      FROM source_lines s
      JOIN accounting.line disposal ON disposal.account_code=s.account_code AND disposal.dimensions::jsonb=s.dimensions
      JOIN accounting.entry movement ON movement.id=disposal.entry_id AND movement.organization_id=expense.organization_id
      JOIN accounting.entry anchor ON anchor.id=expense.entry_id
      LEFT JOIN LATERAL (
        SELECT l.account_code,l.dimensions,l.side,l.currency,l.quantity,l.amount
        FROM accounting.line l WHERE l.entry_id=movement.id AND l.id<disposal.id ORDER BY l.id DESC LIMIT 1
      ) debit ON debit.side='debit' AND debit.currency='BYN' AND debit.quantity IS NULL AND debit.amount=disposal.amount
      WHERE disposal.side='credit' AND disposal.category='asset' AND disposal.currency='BYN'
        AND disposal.quantity>0 AND NOT disposal.cash
        AND movement.id<anchor.id AND movement.posting_date<=anchor.posting_date
        AND movement.operation IN ('inventory_sale','inventory_issue')
    ), reported AS (
      SELECT (s.value->>'receipt_id')::integer,(s.value->>'version')::integer,(s.value->>'line_number')::integer,
             s.value->>'destination',
             CASE WHEN jsonb_typeof(d.value->'entry_id')='number' THEN (d.value->>'entry_id')::integer END,
             CASE WHEN jsonb_typeof(d.value->'inventory_line')='number' THEN (d.value->>'inventory_line')::bigint END,
             (d.value->>'quantity')::numeric,d.value->>'expense_account',d.value->'expense_dimensions'
      FROM jsonb_array_elements(expense.calculation::jsonb->'shares') s(value)
      CROSS JOIN LATERAL jsonb_array_elements(CASE s.value->>'destination'
        WHEN 'disposed' THEN s.value->'expense_destinations' WHEN 'production' THEN s.value->'production_origins' END) d(value)
    ), destination_quantities AS (
      SELECT s.receipt_id,s.version,s.line_number,s.received_quantity,s.received_value,
             coalesce(sum(e.quantity) FILTER (WHERE e.destination='disposed'),0) AS disposed,
             coalesce(sum(e.quantity) FILTER (WHERE e.destination='production'),0) AS production
      FROM source_lines s LEFT JOIN expected e USING (receipt_id,version,line_number)
      GROUP BY s.receipt_id,s.version,s.line_number,s.received_quantity,s.received_value
    ), weighted AS (
      SELECT q.*,CASE cost_basis WHEN 'quantity' THEN received_quantity ELSE received_value END AS weight
      FROM destination_quantities q
    ), quotas AS (
      SELECT w.receipt_id,w.version,w.line_number,d.kind,d.destination,d.quantity,
             capitalized_cents*w.weight*d.quantity AS numerator,
             w.received_quantity*(SELECT sum(weight) FROM weighted) AS denominator
      FROM weighted w CROSS JOIN LATERAL (VALUES
        (0,'remaining',w.received_quantity-w.disposed-w.production),
        (1,'disposed',w.disposed),(2,'production',w.production)
      ) d(kind,destination,quantity)
    ), shares AS (
      SELECT q.*,div(q.numerator,nullif(q.denominator,0)) AS cents,
             mod(q.numerator,nullif(q.denominator,0)) AS remainder
      FROM quotas q
    ), ranked AS (
      SELECT s.*,capitalized_cents-sum(s.cents) OVER () AS cents_left FROM shares s
    ), expected_shares AS (
      -- Cross-multiply exact remainders. Decimal division can reorder ties.
      SELECT p.receipt_id,p.version,p.line_number,p.destination,p.quantity,
             p.cents+CASE WHEN p.cents_left>0 AND p.remainder>0 AND (
               SELECT count(*) FROM ranked q
               WHERE q.remainder*p.denominator>p.remainder*q.denominator
                  OR (q.remainder*p.denominator=p.remainder*q.denominator
                      AND (q.receipt_id,q.version,q.line_number,q.kind)<(p.receipt_id,p.version,p.line_number,p.kind))
             )<p.cents_left THEN 1 ELSE 0 END AS allocated_cents
      FROM ranked p
    ), reported_shares AS (
      SELECT receipt_id,version,line_number,destination,quantity,amount_byn*100 AS allocated_cents
      FROM jsonb_to_recordset(expense.calculation::jsonb->'shares')
        s(receipt_id integer,version integer,line_number integer,destination text,quantity numeric,amount_byn numeric)
    )
    SELECT 1 FROM source_lines WHERE account_code IS NULL
    UNION ALL SELECT 1 FROM expected WHERE expense_account IS NULL OR expense_dimensions IS NULL
      OR split_part(expense_account,'.',1) NOT IN ('20','44','90','91')
      OR (split_part(expense_account,'.',1)='20') IS DISTINCT FROM (destination='production')
    UNION ALL SELECT 1 FROM (SELECT * FROM expected EXCEPT ALL SELECT * FROM reported) missing
    UNION ALL SELECT 1 FROM (SELECT * FROM reported EXCEPT ALL SELECT * FROM expected) extra
    UNION ALL SELECT 1 FROM expected_shares WHERE quantity<0
    UNION ALL SELECT 1 FROM (SELECT * FROM expected_shares EXCEPT ALL SELECT * FROM reported_shares) missing_shares
    UNION ALL SELECT 1 FROM (SELECT * FROM reported_shares EXCEPT ALL SELECT * FROM expected_shares) extra_shares
  ) THEN
    RAISE EXCEPTION 'Foreign return late expense allocation differs from actual disposal history';
  END IF;

  -- Reproduce the per-disposal cent allocation from the posted quantities.
  -- Equal remainders use the same immutable entry and line order as Python.
  IF EXISTS (
    WITH dispositions AS (
      SELECT value AS share,position
      FROM jsonb_array_elements(expense.calculation::jsonb->'shares') WITH ORDINALITY s(value,position)
      WHERE value->>'destination' IN ('disposed','production')
    ), parts AS (
      SELECT s.position,(s.share->>'quantity')::numeric AS total_quantity,
             (s.share->>'amount_byn')::numeric*100 AS total_cents,
             (d.value->>'entry_id')::integer AS disposal_entry,(d.value->>'inventory_line')::integer AS disposal_line,
             (d.value->>'amount_byn')::numeric*100 AS claimed_cents,
             (d.value->>'quantity')::numeric AS claimed_quantity,ledger.quantity,
             count(*) OVER (PARTITION BY s.position,d.value->>'entry_id',d.value->>'inventory_line') AS copies
      FROM dispositions s CROSS JOIN LATERAL jsonb_array_elements(CASE s.share->>'destination'
        WHEN 'disposed' THEN s.share->'expense_destinations' ELSE s.share->'production_origins' END) d(value)
      LEFT JOIN accounting.entry movement ON movement.id=(d.value->>'entry_id')::integer
      JOIN accounting.entry expense_entry ON expense_entry.id=expense.entry_id
      LEFT JOIN LATERAL (
        SELECT l.* FROM accounting.line l WHERE l.entry_id=movement.id ORDER BY l.id
        OFFSET greatest((d.value->>'inventory_line')::integer-1,0) LIMIT 1
      ) ledger ON ledger.category='asset' AND ledger.side='credit' AND ledger.currency='BYN'
       AND ledger.quantity>0 AND NOT ledger.cash
       AND movement.organization_id=expense.organization_id AND movement.id<expense_entry.id
       AND movement.posting_date<=expense_entry.posting_date
       AND movement.operation IN ('inventory_sale','inventory_issue')
    ), quotients AS (
      SELECT p.*,div(total_cents*quantity,nullif(total_quantity,0)) AS base_cents,
             mod(total_cents*quantity,nullif(total_quantity,0)) AS remainder
      FROM parts p
    ), allocated AS (
      SELECT q.*,
             total_cents-sum(base_cents) OVER (PARTITION BY position) AS cents_left,
             sum(quantity) OVER (PARTITION BY position) AS covered_quantity,
             row_number() OVER (PARTITION BY position ORDER BY remainder DESC,disposal_entry,disposal_line) AS rank
      FROM quotients q
    )
    SELECT 1 FROM allocated a
    WHERE a.copies<>1 OR (a.disposal_line>1 AND a.total_quantity>0 AND a.total_cents>=0) IS NOT TRUE
       OR a.quantity IS NULL OR a.claimed_quantity IS DISTINCT FROM a.quantity
       OR a.covered_quantity IS DISTINCT FROM a.total_quantity
       OR a.claimed_cents IS DISTINCT FROM a.base_cents+CASE WHEN a.rank<=a.cents_left THEN 1 ELSE 0 END
  ) THEN
    RAISE EXCEPTION 'Foreign return late expense allocation differs from its posted debits or disposal quantities';
  END IF;

  -- Preserve the V1/V2 ledger order as well as the counts and amounts.
  IF EXISTS (
    WITH shares AS (
      SELECT value AS share FROM jsonb_array_elements(expense.calculation::jsonb->'shares')
    ), expected AS (
      SELECT source.account_code AS account,source.dimensions,
             (s.share->>'amount_byn')::numeric AS amount,
             (s.share->>'receipt_id')::integer AS receipt_id,(s.share->>'version')::integer AS version,
             (s.share->>'line_number')::integer AS line_number,0 AS kind,0 AS entry_key,0 AS line_key
      FROM shares s
      CROSS JOIN jsonb_to_recordset(primary_sources)
        source(receipt_id integer,version integer,line_number integer,account_code text,dimensions jsonb)
      WHERE s.share->>'destination'='remaining' AND (s.share->>'amount_byn')::numeric>0
        AND ROW(source.receipt_id,source.version,source.line_number)
          = ROW((s.share->>'receipt_id')::integer,(s.share->>'version')::integer,(s.share->>'line_number')::integer)
      UNION ALL
      SELECT d.value->>'expense_account',d.value->'expense_dimensions',(d.value->>'amount_byn')::numeric,
             (s.share->>'receipt_id')::integer,(s.share->>'version')::integer,(s.share->>'line_number')::integer,
             CASE WHEN s.share->>'destination'='disposed' THEN 1 ELSE 2 END,
             (d.value->>'entry_id')::integer,(d.value->>'inventory_line')::integer
      FROM shares s CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN s.share->>'destination'='production' THEN s.share->'production_origins'
             ELSE s.share->'expense_destinations' END) d(value)
      WHERE s.share->>'destination' IN ('disposed','production') AND (d.value->>'amount_byn')::numeric>0
      UNION ALL
      SELECT item->>'account',item->'dimensions',(item->>'amount_byn')::numeric,
             NULL,NULL,NULL,3,position::integer,0
      FROM jsonb_array_elements(expense.command::jsonb->'accounts'->'excluded_costs') WITH ORDINALITY c(item,position)
    ), projected AS (
      SELECT account,dimensions,amount,
             row_number() OVER (ORDER BY receipt_id,version,line_number,kind,entry_key,line_key) AS position
      FROM expected
    ), booked AS (
      SELECT l.account_code,l.dimensions::jsonb,l.amount,row_number() OVER (ORDER BY l.id) AS position
      FROM accounting.line l WHERE l.entry_id=expense.entry_id AND l.side='debit'
    )
    (SELECT * FROM projected EXCEPT ALL SELECT * FROM booked)
    UNION ALL (SELECT * FROM booked EXCEPT ALL SELECT * FROM projected)
  ) THEN
    RAISE EXCEPTION 'Foreign return late expense allocation differs from its posted debits';
  END IF;
END
$fx_return$;

-- Reconstruct allocated expenses from the verified expense receipt and the
-- exact original inventory ledger ordinal, never from the new return claim.
CREATE FUNCTION accounting.fx_return_late_costs(r accounting.shipment_return_accounting_receipt,
    shipment accounting.shipment_accounting_receipt)
RETURNS TABLE(line_source text,origin_lot text,amount_byn numeric)
LANGUAGE plpgsql AS $fx_return$
DECLARE
  original_basis jsonb := shipment.snapshot->'fx_basis';
  original_pages jsonb := shipment.snapshot->'pages';
  posted_expense record;
  expense_receipt accounting.late_cost_receipt%ROWTYPE;
  disposal accounting.line%ROWTYPE;
  original_expense accounting.line%ROWTYPE;
  verified_expenses integer[] := '{}';
BEGIN
  IF EXISTS (
    SELECT 1 FROM accounting.late_pool_package pkg
    JOIN accounting.entry e ON e.id=pkg.late_entry_id AND e.organization_id=r.organization_id
    CROSS JOIN LATERAL jsonb_array_elements(pkg.calculation->'destinations') d(value)
    WHERE pkg.organization_id=r.organization_id AND e.posting_date<=r.posting_date AND e.id<r.anchor_entry_id
      AND d.value->>'kind'='entry' AND (d.value->>'delta_byn')::numeric<>0
      AND original_pages @> jsonb_build_array(jsonb_build_object('entry_id',d.value->'identity'))
  ) THEN
    RAISE EXCEPTION 'Foreign return requires late pool attribution to the original inventory line';
  END IF;

  FOR expense_receipt IN
    SELECT expense.* FROM accounting.late_cost_receipt expense
    JOIN accounting.entry e ON e.id=expense.entry_id AND e.organization_id=expense.organization_id
    JOIN procurement.additional_expense_revision rev ON rev.expense_id=expense.expense_id
      AND rev.version=expense.source_version
    WHERE expense.organization_id=r.organization_id AND e.posting_date<=r.posting_date AND e.id<r.anchor_entry_id
      AND EXISTS (
        SELECT 1 FROM jsonb_array_elements(original_basis->'inventory_cost'->'lots') lot(value)
        CROSS JOIN LATERAL jsonb_to_recordset(rev.document::jsonb->'receipt_lines')
          source(receipt_id integer,version integer,line_number integer)
        WHERE ROW(source.receipt_id,source.version,source.line_number)=ROW(
          (lot.value->'acquisition'->>'receipt_id')::integer,(lot.value->'acquisition'->>'version')::integer,
          (lot.value->'acquisition'->>'line_number')::integer)
      )
  LOOP
    PERFORM accounting.validate_fx_return_expense_debits(expense_receipt);
    verified_expenses := array_append(verified_expenses,expense_receipt.entry_id);
  END LOOP;

  FOR posted_expense IN
    SELECT e.id AS expense_entry,
           (s.value->>'receipt_id')::integer AS purchase_id,(s.value->>'version')::integer AS purchase_version,
           (s.value->>'line_number')::integer AS purchase_position,(d.value->>'entry_id')::integer AS shipment_page,
           (d.value->>'inventory_line')::integer AS inventory_position,(d.value->>'amount_byn')::numeric AS amount,
           d.value->>'expense_account' AS expense_account,d.value->'expense_dimensions' AS expense_dimensions
    FROM accounting.late_cost_receipt expense
    JOIN accounting.entry e ON e.id=expense.entry_id AND e.organization_id=expense.organization_id
    CROSS JOIN LATERAL jsonb_array_elements(expense.calculation::jsonb->'shares') s(value)
    CROSS JOIN LATERAL jsonb_array_elements(s.value->'expense_destinations') d(value)
    WHERE expense.organization_id=r.organization_id AND e.operation='inventory_late_cost'
      AND e.posting_date<=r.posting_date AND e.id<r.anchor_entry_id
      AND s.value->>'destination'='disposed' AND (d.value->>'amount_byn')::numeric<>0
      AND original_pages @> jsonb_build_array(jsonb_build_object('entry_id',(d.value->>'entry_id')::integer))
  LOOP
    IF (posted_expense.inventory_position>1 AND posted_expense.purchase_id>0 AND posted_expense.purchase_version>0
        AND posted_expense.purchase_position>0 AND posted_expense.amount>0
        AND posted_expense.amount<'Infinity'::numeric) IS NOT TRUE
       OR NOT posted_expense.expense_entry=ANY(verified_expenses) THEN
      RAISE EXCEPTION 'Foreign return has an unverified late cost receipt';
    END IF;

    SELECT l.* INTO STRICT disposal FROM accounting.line l WHERE l.entry_id=posted_expense.shipment_page
      ORDER BY l.id OFFSET posted_expense.inventory_position-1 LIMIT 1;
    SELECT l.* INTO STRICT original_expense FROM accounting.line l WHERE l.entry_id=disposal.entry_id AND l.id<disposal.id
      ORDER BY l.id DESC LIMIT 1;
    IF (disposal.side='credit' AND disposal.category='asset' AND disposal.currency='BYN'
        AND disposal.quantity>0 AND NOT disposal.cash) IS NOT TRUE
       OR original_expense.side IS DISTINCT FROM 'debit' OR original_expense.category IS DISTINCT FROM 'expense'
       OR original_expense.amount IS DISTINCT FROM disposal.amount OR original_expense.quantity IS NOT NULL
       OR original_expense.account_code IS DISTINCT FROM posted_expense.expense_account
       OR original_expense.dimensions::jsonb IS DISTINCT FROM posted_expense.expense_dimensions THEN
      RAISE EXCEPTION 'Foreign return late cost must identify the original inventory credit line';
    END IF;

    SELECT a.value->>'line_source',lot.value->>'lot' INTO STRICT line_source,origin_lot
    FROM jsonb_array_elements(original_basis->'inventory_cost'->'lots') lot(value)
    CROSS JOIN LATERAL jsonb_array_elements(lot.value->'allocations') a(value)
    WHERE lot.value->'inventory_dimensions' IS NOT DISTINCT FROM disposal.dimensions::jsonb
      AND lot.value->>'account'=disposal.account_code
      AND (lot.value->>'quantity')::numeric=disposal.quantity
      AND (lot.value->>'cost_byn')::numeric=disposal.amount
      AND (lot.value->'acquisition'->>'receipt_id')::integer=posted_expense.purchase_id
      AND (lot.value->'acquisition'->>'version')::integer=posted_expense.purchase_version
      AND (lot.value->'acquisition'->>'line_number')::integer=posted_expense.purchase_position
      AND lot.value->'acquisition'->>'source_line'=format('procurement:receipt:%s:%s:%s',
          posted_expense.purchase_id,posted_expense.purchase_version,posted_expense.purchase_position);
    amount_byn := posted_expense.amount;
    RETURN NEXT;
  END LOOP;
END
$fx_return$;

CREATE FUNCTION accounting.validate_fx_return_cost(r accounting.shipment_return_accounting_receipt,
    shipment accounting.shipment_accounting_receipt) RETURNS void
LANGUAGE plpgsql AS $fx_return$
DECLARE
  basis jsonb := r.snapshot->'fx_return_basis';
  original_basis jsonb := shipment.snapshot->'fx_basis';
  q wms.shipment_return_quality_decision_line%ROWTYPE;
  posted accounting.shipment_return_accounting_line%ROWTYPE;
  original_mapping record;
  original_inventory record;
  prior record;
  late_sources jsonb;
  claim jsonb;
  sold numeric;
  late_cost numeric;
  previous_cost numeric;
  previous_late numeric;
  original_delta numeric;
  late_delta numeric;
  restored_sum numeric := 0;
  expected_quantity numeric;
  source_line_no integer;
  inventory_dimensions jsonb;
  accepted_count integer := 0;
BEGIN
  SELECT coalesce(jsonb_agg(to_jsonb(t)),'[]'::jsonb) INTO late_sources
  FROM accounting.fx_return_late_costs(r,shipment) t;
  FOR q IN SELECT * FROM wms.shipment_return_quality_decision_line WHERE decision_id=r.quality_decision_id LOOP
    accepted_count := accepted_count+1;
    expected_quantity := q.ready_for_available_stock_quantity;
    SELECT p.line_no INTO STRICT source_line_no FROM wms.physical_shipment_line p
      JOIN wms.shipment_return_intake i ON i.act_id=p.act_id WHERE i.id=r.intake_id AND p.source=q.line_source;
    SELECT (a.value->>'qty')::numeric INTO STRICT sold
    FROM jsonb_array_elements(original_basis->'inventory_cost'->'lots') lot(value)
    CROSS JOIN LATERAL jsonb_array_elements(lot.value->'allocations') a(value)
    WHERE lot.value->>'lot'=q.lot AND lot.value->>'warehouse'=q.warehouse AND lot.value->>'sku_code'=q.sku_code
      AND a.value->>'line_source'=q.line_source AND a.value->>'receipt_line_id'=q.receipt_line_id::text
      AND a.value->>'source_movement_id'=q.source_movement_id::text;

    SELECT m.value->>'account' AS inventory_account,m.value->>'expense_account' AS expense_account,
           m.value->'expense_dimensions' AS expense_dimensions,(m.value->>'cost_byn')::numeric AS initial_cost
      INTO STRICT original_mapping
    FROM jsonb_array_elements(shipment.snapshot::jsonb->'mapping') m(value)
    WHERE m.value->>'line_source'=q.line_source AND m.value->>'lot'=q.lot AND (m.value->>'quantity')::numeric=sold;

    SELECT DISTINCT l.account_code,l.dimensions::jsonb,l.quantity,l.amount INTO STRICT original_inventory
    FROM jsonb_array_elements(shipment.snapshot::jsonb->'pages') page(value)
    JOIN accounting.line l ON l.entry_id=(page.value->>'entry_id')::integer
    WHERE l.side='credit' AND l.category='asset' AND l.currency='BYN' AND l.quantity>0 AND NOT l.cash
      AND l.account_code=original_mapping.inventory_account
      AND l.dimensions->>'lot'=q.lot AND l.dimensions->>'warehouse'=q.warehouse AND l.dimensions->>'sku'=q.sku_code;

    SELECT coalesce(sum(t.amount_byn),0) INTO late_cost
    FROM jsonb_to_recordset(late_sources) t(line_source text,origin_lot text,amount_byn numeric)
    WHERE t.line_source=q.line_source AND t.origin_lot=q.lot;

    SELECT coalesce(sum(l.quantity),0) AS quantity,coalesce(sum(l.original_cogs_byn),0) AS original_cogs,
           coalesce(sum(l.late_cogs_byn),0) AS late_cogs INTO prior
    FROM accounting.shipment_return_accounting_receipt p
    JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=p.id
    WHERE p.organization_id=r.organization_id AND p.shipment_receipt_id=shipment.id
      AND p.anchor_entry_id<r.anchor_entry_id AND p.posting_date<=r.posting_date
      AND l.line_source=q.line_source AND l.original_lot=q.lot AND l.receipt_line_id=q.receipt_line_id
      AND l.source_movement_id=q.source_movement_id;

    previous_cost := accounting.fx_shipment_share(original_mapping.initial_cost*100,prior.quantity,sold);
    previous_late := accounting.fx_shipment_share(late_cost*100,prior.quantity,sold);
    IF (sold>0 AND expected_quantity=q.expected_quantity AND expected_quantity>0
        AND prior.quantity+expected_quantity<=sold AND original_mapping.initial_cost>=0) IS NOT TRUE
       OR previous_cost IS DISTINCT FROM prior.original_cogs*100 OR previous_late IS DISTINCT FROM prior.late_cogs*100 THEN
      RAISE EXCEPTION 'Foreign return prior quantity or lot cost differs from its confirmed basis';
    END IF;
    original_delta := (accounting.fx_shipment_share(original_mapping.initial_cost*100,prior.quantity+expected_quantity,sold)
                       -previous_cost)/100;
    late_delta := (accounting.fx_shipment_share(late_cost*100,prior.quantity+expected_quantity,sold)-previous_late)/100;
    inventory_dimensions := original_inventory.dimensions||jsonb_build_object(
      'lot','return:'||q.id,'original_lot',q.lot,'original_line_source',q.line_source,
      'original_receipt_line_id',q.receipt_line_id::text,'original_source_movement_id',q.source_movement_id::text,
      'return_quality_line_id',q.id::text);
    SELECT l.* INTO STRICT posted FROM accounting.shipment_return_accounting_line l
      WHERE l.receipt_id=r.id AND l.quality_line_id=q.id;
    SELECT c.value INTO STRICT claim FROM jsonb_array_elements(basis->'return_lines') c(value)
      WHERE c.value->'quality_line_id'=to_jsonb(q.id);
    IF ROW(original_delta,late_delta,original_delta+late_delta,expected_quantity)
       IS DISTINCT FROM ROW(posted.original_cogs_byn,posted.late_cogs_byn,posted.restored_cost_byn,posted.quantity)
       OR ROW(original_delta,late_delta,original_delta+late_delta,expected_quantity,prior.quantity)
         IS DISTINCT FROM ROW((claim->>'original_cogs_byn')::numeric,(claim->>'late_cogs_byn')::numeric,
          (claim->>'restored_cost_byn')::numeric,(claim->>'quantity')::numeric,(claim->>'previous_quantity')::numeric)
       OR claim->'inventory_dimensions' IS DISTINCT FROM inventory_dimensions
       OR claim->>'inventory_account' IS DISTINCT FROM original_mapping.inventory_account
       OR claim->>'expense_account' IS DISTINCT FROM original_mapping.expense_account
       OR claim->'expense_dimensions' IS DISTINCT FROM original_mapping.expense_dimensions
       OR posted.line_no IS DISTINCT FROM source_line_no
       OR (claim->>'line_no')::integer IS DISTINCT FROM source_line_no
       OR (claim->>'intake_line_id')::integer IS DISTINCT FROM q.intake_line_id
       OR claim->>'line_source' IS DISTINCT FROM q.line_source OR claim->>'lot' IS DISTINCT FROM q.lot
       OR (claim->>'receipt_line_id')::integer IS DISTINCT FROM q.receipt_line_id
       OR (claim->>'source_movement_id')::integer IS DISTINCT FROM q.source_movement_id
       OR claim->>'warehouse' IS DISTINCT FROM q.warehouse OR (claim->>'warehouse_id')::integer IS DISTINCT FROM q.warehouse_id
       OR claim->>'sku_code' IS DISTINCT FROM q.sku_code OR claim->>'unit' IS DISTINCT FROM q.unit
       OR claim->>'internal_lot_id' IS DISTINCT FROM posted.internal_lot_id THEN
      RAISE EXCEPTION 'Foreign return restored cost differs from its verified original lot and late expenses';
    END IF;
    restored_sum := restored_sum+original_delta+late_delta;
  END LOOP;
  IF accepted_count=0 OR accepted_count IS DISTINCT FROM jsonb_array_length(basis->'return_lines')
     OR restored_sum IS DISTINCT FROM (basis->'totals'->>'restored_cost_byn')::numeric THEN
    RAISE EXCEPTION 'Foreign return restored cost does not cover every accepted quality line';
  END IF;
END
$fx_return$;

CREATE FUNCTION accounting.validate_fx_return_package(receipt_key integer) RETURNS void
LANGUAGE plpgsql AS $fx_return$
DECLARE
  r accounting.shipment_return_accounting_receipt%ROWTYPE;
  shipment accounting.shipment_accounting_receipt%ROWTYPE;
  e accounting.entry%ROWTYPE;
  basis jsonb;
  pages jsonb;
  page jsonb;
  policy accounting.policy%ROWTYPE;
  original_policy accounting.policy%ROWTYPE;
  quote public.audit_log%ROWTYPE;
  settlement jsonb;
  valuation jsonb;
  buyer jsonb;
  debt_dimensions jsonb;
  refund_dimensions jsonb;
  buyer_code text;
  refund_code text;
  currency_code text;
  debt_nominal numeric;
  debt_book numeric;
  refund_nominal numeric;
  refund_book numeric;
  exchange_result numeric;
  official_rate numeric;
  quoted_scale integer;
  posted record;
  invoice_position record;
  nominal_to_debt numeric;
  gross_book numeric;
  n integer := 0;
  expected_source text;
  line_digest text;
BEGIN
  SELECT * INTO STRICT r FROM accounting.shipment_return_accounting_receipt WHERE id=receipt_key;
  SELECT * INTO STRICT shipment FROM accounting.shipment_accounting_receipt WHERE id=r.shipment_receipt_id;
  basis := r.snapshot->'fx_return_basis';
  IF shipment.command->>'format' IS DISTINCT FROM 'fx-shipment-v1' THEN
    IF (r.snapshot::jsonb ? 'fx_return_basis') THEN
      RAISE EXCEPTION 'Foreign return package requires a foreign shipment';
    END IF;
    RETURN;
  END IF;

  PERFORM 1 FROM accounting.organization WHERE id=r.organization_id FOR UPDATE;
  pages := r.snapshot->'pages';
  settlement := basis->'settlement';
  valuation := shipment.snapshot->'fx_basis'->'valuation';
  currency_code := valuation->>'currency';
  SELECT * INTO policy FROM accounting.policy WHERE organization_id=r.organization_id
    AND effective_from<=r.posting_date ORDER BY effective_from DESC LIMIT 1;
  SELECT * INTO STRICT original_policy FROM accounting.policy WHERE id=(valuation->>'policy_id')::integer;
  buyer_code := original_policy.document_posting->'sales'->>'buyer_account';
  refund_code := policy.document_posting->'sales'->>'return_credit_account';
  IF jsonb_typeof(basis) IS DISTINCT FROM 'object'
     OR (currency_code IN ('USD','EUR')) IS NOT TRUE
     OR settlement->>'currency' IS DISTINCT FROM currency_code
     OR settlement->>'on' IS DISTINCT FROM to_char(r.posting_date,'YYYY-MM-DD')
     OR settlement->>'account' IS DISTINCT FROM buyer_code
     OR settlement->>'invoice_ref' IS DISTINCT FROM 'sales:document:'||(valuation->>'invoice_id')
     OR policy.normative_verified IS NOT TRUE
     OR r.policy_id IS DISTINCT FROM policy.id
     OR basis->'organization_id' IS DISTINCT FROM to_jsonb(r.organization_id)
     OR basis->>'actor' IS DISTINCT FROM r.actor
     OR basis->>'source' IS DISTINCT FROM r.source
     OR basis->>'source_key' IS DISTINCT FROM r.source_key
     OR basis->'shipment_receipt_id' IS DISTINCT FROM to_jsonb(r.shipment_receipt_id)
     OR basis->>'shipment_receipt_basis_digest' IS DISTINCT FROM shipment.basis_digest
     OR basis->>'act_digest' IS DISTINCT FROM r.act_digest
     OR basis->'intake_id' IS DISTINCT FROM to_jsonb(r.intake_id)
     OR basis->>'intake_request_key' IS DISTINCT FROM r.intake_request_key
     OR basis->>'intake_digest' IS DISTINCT FROM r.intake_digest
     OR basis->'quality_decision_id' IS DISTINCT FROM to_jsonb(r.quality_decision_id)
     OR basis->>'quality_digest' IS DISTINCT FROM r.quality_digest
     OR basis->'baseline_record_id' IS DISTINCT FROM to_jsonb(r.baseline_record_id)
     OR basis->>'baseline_record_digest' IS DISTINCT FROM r.baseline_record_digest
     OR basis->>'request_key' IS DISTINCT FROM r.request_key
     OR basis->>'posting_date' IS DISTINCT FROM to_char(r.posting_date,'YYYY-MM-DD')
     OR basis->'policy_id' IS DISTINCT FROM to_jsonb(r.policy_id)
     OR basis->'commercial_lines' IS DISTINCT FROM r.snapshot::jsonb->'commercial_lines'
     OR basis->'totals' IS DISTINCT FROM r.snapshot::jsonb->'totals'
     OR settlement IS DISTINCT FROM r.snapshot::jsonb->'receivable'
     OR jsonb_typeof(basis->'journal_account_versions') IS DISTINCT FROM 'object'
     OR accounting.financial_sha(basis) IS DISTINCT FROM r.basis_digest
     OR accounting.financial_sha(jsonb_build_object(
         'organization_id',r.organization_id,'source_key',r.source_key,'intake_request_key',r.intake_request_key,
         'actor',r.actor,'command',(r.snapshot::jsonb->'command')-'expected_basis_digest'))
          IS DISTINCT FROM basis->>'command_digest'
     OR accounting.financial_sha(jsonb_build_object(
         'command_digest',basis->>'command_digest','expected_basis_digest',r.basis_digest))
          IS DISTINCT FROM r.request_digest
     OR r.snapshot->'command'->>'expected_basis_digest' IS DISTINCT FROM r.basis_digest
     OR accounting.financial_sha(jsonb_build_object(
         'snapshot',r.snapshot::jsonb,'request_digest',r.request_digest)) IS DISTINCT FROM r.digest
     OR jsonb_typeof(pages) IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'Foreign return receipt does not match its confirmed package';
  END IF;
  IF jsonb_array_length(pages) NOT BETWEEN 1 AND 100 THEN
    RAISE EXCEPTION 'Foreign return requires between 1 and 100 journal pages';
  END IF;
  buyer := valuation->'transaction_basis';
  debt_dimensions := jsonb_strip_nulls(jsonb_build_object(
    'counterparty',buyer->>'buyer_name','counterparty_id',buyer->>'buyer_id',
    'counterparty_unp',nullif(buyer->>'buyer_unp',''),'contract',buyer->>'contract_number',
    'contract_id',buyer->>'contract_id','contract_version',buyer->>'contract_version',
    'contract_source','sales','contract_title','Договор продажи',
    'settlement_document',settlement->>'invoice_ref'));
  refund_dimensions := debt_dimensions||jsonb_build_object(
    'original_settlement_document',settlement->>'invoice_ref',
    'settlement_document','customer-return-credit:'||(valuation->>'invoice_id')||':'||r.quality_decision_id,
    'original_invoice_version',valuation->>'invoice_version');
  debt_nominal := (settlement->>'debt_reduction_original')::numeric;
  debt_book := (settlement->>'debt_reduction_byn')::numeric;
  refund_nominal := (settlement->>'refund_liability_original')::numeric;
  refund_book := (settlement->>'refund_liability_byn')::numeric;
  exchange_result := (settlement->>'exchange_result_byn')::numeric;
  gross_book := (basis->'totals'->>'gross_byn')::numeric;
  IF (debt_nominal>=0 AND debt_book>=0 AND refund_nominal>=0 AND refund_book>=0 AND gross_book>=0
      AND greatest(debt_nominal,debt_book,refund_nominal,refund_book,gross_book)<'Infinity'::numeric
      AND exchange_result>'-Infinity'::numeric AND exchange_result<'Infinity'::numeric) IS NOT TRUE
     OR debt_nominal+refund_nominal IS DISTINCT FROM (basis->'totals'->>'gross_original')::numeric
     OR exchange_result IS DISTINCT FROM gross_book-debt_book-refund_book
     OR (debt_nominal=0 AND debt_book<>0) OR (refund_nominal=0 AND refund_book<>0)
     OR (refund_nominal>0 AND (refund_code IS NULL OR refund_code=buyer_code
         OR refund_code=policy.currency_revaluation->>'customer_advance_account')) THEN
    RAISE EXCEPTION 'Foreign return settlement amounts do not reconcile';
  END IF;
  SELECT * INTO STRICT e FROM accounting.entry WHERE id=r.anchor_entry_id;
  SELECT * INTO STRICT invoice_position FROM accounting.fx_return_invoice_position(e,buyer_code,debt_dimensions,currency_code);
  IF NOT EXISTS (
    SELECT 1 FROM sales.deal_document d WHERE d.id=(valuation->>'invoice_id')::integer AND d.kind='invoice'
      AND d.snapshot_json->>'organization_id'=r.organization_id::text
      AND d.version=(valuation->>'invoice_version')::integer
      AND d.content_sha256=valuation->>'invoice_sha256'
      AND (invoice_position.original=0 OR d.status<>'paid')
  ) THEN
    RAISE EXCEPTION 'Foreign return requires the exact issued invoice and a consistent paid status';
  END IF;
  nominal_to_debt := least(invoice_position.original,debt_nominal+refund_nominal);
  IF (invoice_position.original>=0 AND invoice_position.book>=0
      AND (invoice_position.original<>0 OR invoice_position.book=0)) IS NOT TRUE
     OR invoice_position.original IS DISTINCT FROM (settlement->>'debt_before_original')::numeric
     OR invoice_position.book IS DISTINCT FROM (settlement->>'debt_before_byn')::numeric
     OR debt_nominal IS DISTINCT FROM nominal_to_debt
     OR debt_book IS DISTINCT FROM accounting.fx_shipment_share(
          invoice_position.book*100,nominal_to_debt,invoice_position.original)/100
     OR invoice_position.original-debt_nominal IS DISTINCT FROM (settlement->>'debt_after_original')::numeric
     OR invoice_position.book-debt_book IS DISTINCT FROM (settlement->>'debt_after_byn')::numeric THEN
    RAISE EXCEPTION 'Foreign return allocation differs from the verified invoice debt';
  END IF;
  IF debt_nominal+refund_nominal>0 THEN
    SELECT * INTO quote FROM public.audit_log
      WHERE action='currency.nbrb.quote'
        AND entity_ref='nbrb:'||currency_code||':'||to_char(r.posting_date,'YYYY-MM-DD')
      ORDER BY id LIMIT 1;
    official_rate := (quote.detail->>'official_rate')::numeric;
    quoted_scale := (quote.detail->>'scale')::integer;
    IF quote.actor IS DISTINCT FROM 'nbrb'
       OR (official_rate>0 AND official_rate<'Infinity'::numeric AND quoted_scale>0) IS NOT TRUE
       OR basis->'journal_quote' IS DISTINCT FROM quote.detail::jsonb||jsonb_build_object('audit_id',quote.id)
       OR refund_book IS DISTINCT FROM round(refund_nominal*official_rate/quoted_scale,2) THEN
      RAISE EXCEPTION 'Foreign return requires the saved posting-day rate';
    END IF;
  END IF;

  FOR page IN SELECT value FROM jsonb_array_elements(pages) LOOP
    n := n+1;
    expected_source := r.source||CASE WHEN n=1 THEN '' ELSE ':part:'||n END;
    SELECT * INTO STRICT e FROM accounting.entry WHERE id=(page->>'entry_id')::integer;
    IF e.organization_id<>r.organization_id OR e.source<>expected_source OR e.source_version<>1
       OR e.operation<>'customer_return' OR e.rule_version IS DISTINCT FROM 'fx-return-v1:'||r.basis_digest
       OR e.document_date<>r.document_date OR e.operation_date<>r.operation_date OR e.posting_date<>r.posting_date
       OR e.policy_id<>r.policy_id OR e.actor<>r.actor OR e.opening OR e.correction_of IS NOT NULL
       OR (n=1 AND e.id<>r.anchor_entry_id)
       OR e.digest IS DISTINCT FROM page->>'digest'
       OR e.digest IS DISTINCT FROM accounting.financial_sha(page->'posting')
       OR accounting.posting_body_projection(accounting.financial_posting_body(e.id),false)
          IS DISTINCT FROM accounting.posting_body_projection(page->'posting',false)
       OR (SELECT sum(CASE WHEN side='debit' THEN amount ELSE -amount END) FROM accounting.line
           WHERE entry_id=e.id) IS DISTINCT FROM 0::numeric
       OR EXISTS (
         SELECT 1 FROM accounting.line l JOIN accounting.account a ON a.id=l.account_id
         WHERE l.entry_id=e.id AND (
            l.cash OR a.cash OR l.cash_activity IS NOT NULL OR l.category<>a.category
            OR (a.quantity_tracking IS DISTINCT FROM (l.quantity IS NOT NULL))
            OR a.organization_id<>r.organization_id OR a.code<>l.account_code
            OR EXISTS (SELECT 1 FROM jsonb_array_elements_text(a.required_dimensions::jsonb) d
                       WHERE NOT (l.dimensions::jsonb ? d.value))
            OR a.id IS DISTINCT FROM (basis->'journal_account_versions'->>l.account_code)::integer
            OR a.id IS DISTINCT FROM (SELECT v.id FROM accounting.account v
               WHERE v.organization_id=r.organization_id AND v.code=l.account_code AND v.valid_from<=r.posting_date
               ORDER BY v.valid_from DESC, v.id DESC LIMIT 1)
            OR (l.account_code=buyer_code AND (l.dimensions::jsonb IS DISTINCT FROM debt_dimensions
                OR l.category<>'asset' OR NOT a.currency_tracking))
            OR (l.account_code=refund_code AND (l.dimensions::jsonb IS DISTINCT FROM refund_dimensions
                OR l.category<>'liability' OR NOT a.currency_tracking))
            OR (l.currency='BYN' AND (l.original_amount IS NOT NULL OR l.rate IS NOT NULL OR l.rate_scale IS NOT NULL
                OR l.rate_date IS NOT NULL OR l.rate_source IS NOT NULL))
            OR (l.currency<>'BYN' AND (
                (l.account_code=buyer_code OR l.account_code=refund_code) IS NOT TRUE
                OR NOT a.currency_tracking OR l.currency<>currency_code OR l.side<>'credit'
                OR (l.original_amount>0 AND l.original_amount<'Infinity'::numeric) IS NOT TRUE
                OR l.rate IS DISTINCT FROM official_rate OR l.rate_scale IS DISTINCT FROM quoted_scale
                OR l.rate_date IS DISTINCT FROM r.posting_date OR l.rate_source IS DISTINCT FROM 'NBRB:'||quote.id
                OR l.amount IS DISTINCT FROM round(l.original_amount*official_rate/quoted_scale,2)))
            OR l.amount<0 OR (l.currency='BYN' AND l.amount=0) OR l.amount>='Infinity'::numeric
          )
       ) THEN
      RAISE EXCEPTION 'Foreign return journal page differs from its receipt';
    END IF;
  END LOOP;

  SELECT accounting.financial_sha(jsonb_agg(l.value ORDER BY p.position,l.position)) INTO line_digest
    FROM jsonb_array_elements(pages) WITH ORDINALITY p(value,position)
    CROSS JOIN LATERAL jsonb_array_elements(p.value->'posting'->'lines') WITH ORDINALITY l(value,position);
  IF line_digest IS NULL OR line_digest IS DISTINCT FROM basis->>'journal_lines_digest'
     OR n IS DISTINCT FROM (SELECT count(*) FROM accounting.entry
          WHERE organization_id=r.organization_id AND (source=r.source OR starts_with(source,r.source||':part:'))) THEN
    RAISE EXCEPTION 'Foreign return journal lines or page coverage differ from the confirmed package';
  END IF;
  PERFORM accounting.validate_fx_return_commercial(r,shipment,policy,buyer_code,refund_code);
  PERFORM accounting.validate_fx_return_cost(r,shipment);

  SELECT coalesce(sum(l.original_amount) FILTER (WHERE l.account_code=buyer_code AND l.currency=currency_code),0) AS debt_nominal,
         coalesce(sum(CASE WHEN l.side='credit' THEN l.amount ELSE -l.amount END)
                   FILTER (WHERE l.account_code=buyer_code),0) AS debt_book,
         coalesce(sum(l.original_amount) FILTER (WHERE l.account_code=refund_code AND l.currency=currency_code),0) AS refund_nominal,
         coalesce(sum(CASE WHEN l.side='credit' THEN l.amount ELSE -l.amount END)
                   FILTER (WHERE l.account_code=refund_code),0) AS refund_book
    INTO posted FROM jsonb_array_elements(pages) p(value)
    JOIN accounting.line l ON l.entry_id=(p.value->>'entry_id')::integer;
  IF ROW(posted.debt_nominal,posted.debt_book,posted.refund_nominal,posted.refund_book)
     IS DISTINCT FROM ROW(debt_nominal,debt_book,refund_nominal,refund_book) THEN
    RAISE EXCEPTION 'Foreign return ledger does not match the nominal and carrying amounts';
  END IF;
END
$fx_return$;

CREATE FUNCTION accounting.require_fx_return_receipt_package() RETURNS trigger
LANGUAGE plpgsql AS $fx_return$
BEGIN
  PERFORM accounting.validate_fx_return_package(NEW.id);
  RETURN NEW;
END
$fx_return$;

CREATE FUNCTION accounting.require_fx_return_entry_package() RETURNS trigger
LANGUAGE plpgsql AS $fx_return$
BEGIN
  IF starts_with(NEW.rule_version,'fx-return-v1:') OR EXISTS (
     SELECT 1 FROM accounting.line WHERE entry_id=NEW.id AND currency<>'BYN'
  ) OR (starts_with(NEW.source,'accounting:shipment-return:') AND EXISTS (
     SELECT 1 FROM accounting.shipment_accounting_receipt s
     WHERE s.organization_id=NEW.organization_id
       AND s.source='wms:physical-shipment:'||NEW.organization_id||':'||split_part(NEW.source,':',4)
       AND s.command->>'format'='fx-shipment-v1'
  )) OR EXISTS (
     SELECT 1 FROM accounting.shipment_return_accounting_receipt r
     WHERE r.organization_id=NEW.organization_id
       AND r.source=split_part(NEW.source,':part:',1) AND r.snapshot::jsonb ? 'fx_return_basis'
  ) THEN
    IF NEW.operation IS DISTINCT FROM 'customer_return'
       OR NOT starts_with(NEW.rule_version,'fx-return-v1:')
       OR NOT EXISTS (
         SELECT 1 FROM accounting.shipment_return_accounting_receipt r
         WHERE r.organization_id=NEW.organization_id
           AND r.source=split_part(NEW.source,':part:',1)
           AND NEW.rule_version='fx-return-v1:'||r.basis_digest
           AND jsonb_typeof(r.snapshot::jsonb->'fx_return_basis')='object'
           AND r.snapshot::jsonb->'pages' @> jsonb_build_array(jsonb_build_object('entry_id',NEW.id))
       ) THEN
      RAISE EXCEPTION 'Foreign return journal requires a matching receipt page';
    END IF;
  END IF;
  RETURN NEW;
END
$fx_return$;

CREATE CONSTRAINT TRIGGER require_fx_return_entry_package
AFTER INSERT ON accounting.entry DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NEW.operation='customer_return' OR starts_with(NEW.rule_version,'fx-return-v1:')
                   OR starts_with(NEW.source,'accounting:shipment-return:'))
EXECUTE FUNCTION accounting.require_fx_return_entry_package();

CREATE CONSTRAINT TRIGGER require_fx_return_receipt_package
AFTER INSERT ON accounting.shipment_return_accounting_receipt DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION accounting.require_fx_return_receipt_package();

CREATE FUNCTION accounting.guard_final_fx_return_line() RETURNS trigger
LANGUAGE plpgsql AS $fx_return$
BEGIN
  IF EXISTS (
    SELECT 1 FROM accounting.entry e
    JOIN accounting.shipment_return_accounting_receipt r
      ON r.organization_id=e.organization_id AND r.source=split_part(e.source,':part:',1)
    WHERE e.id=NEW.entry_id AND r.snapshot::jsonb ? 'fx_return_basis'
  ) THEN
    RAISE EXCEPTION 'Foreign return receipt journal lines are finalized';
  END IF;
  RETURN NEW;
END
$fx_return$;

CREATE TRIGGER guard_final_fx_return_line
BEFORE INSERT ON accounting.line FOR EACH ROW EXECUTE FUNCTION accounting.guard_final_fx_return_line();

CREATE FUNCTION accounting.guard_fx_return_correction() RETURNS trigger
LANGUAGE plpgsql AS $fx_return$
BEGIN
  IF EXISTS (SELECT 1 FROM accounting.entry e
    WHERE e.id=NEW.correction_of AND starts_with(e.rule_version,'fx-return-v1:')) THEN
    RAISE EXCEPTION 'Foreign return requires a dedicated correction';
  END IF;
  RETURN NEW;
END
$fx_return$;

CREATE TRIGGER guard_fx_return_correction
BEFORE INSERT ON accounting.entry FOR EACH ROW WHEN (NEW.correction_of IS NOT NULL)
EXECUTE FUNCTION accounting.guard_fx_return_correction();
