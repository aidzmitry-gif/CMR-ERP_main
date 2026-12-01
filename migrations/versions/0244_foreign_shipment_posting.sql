-- Keep the validated BYN implementation intact. The verification-only variant
-- excludes exactly the new act and its pages when it runs from the receipt guard.
DO $install$
DECLARE
  original text := pg_get_functiondef('accounting.verify_fx_shipment_value(integer,integer,jsonb)'::regprocedure);
  legacy text := pg_get_functiondef('accounting.validate_shipment_receipt(integer)'::regprocedure);
  signature constant text := 'accounting.verify_fx_shipment_value(org integer, act_key integer, review jsonb)';
  legacy_sig constant text := 'accounting.validate_shipment_receipt(receipt_id integer)';
  receipt_where constant text := 'AND a.id<=act.id AND r.organization_id=org';
  entry_where constant text := 'WHERE e.organization_id=org AND l.dimensions';
BEGIN
  IF strpos(original,signature)=0 OR strpos(legacy,legacy_sig)=0
     OR cardinality(string_to_array(original,receipt_where))<>2
     OR cardinality(string_to_array(original,entry_where))<>2 THEN
    RAISE EXCEPTION 'Unexpected foreign shipment verification baseline';
  END IF;
  EXECUTE replace(legacy,legacy_sig,'accounting.validate_legacy_shipment_receipt(receipt_id integer)');
  EXECUTE replace(replace(replace(original,signature,
      'accounting.verify_fx_shipment_value_for_write(org integer, act_key integer, review jsonb, current_source text)'),
      receipt_where, receipt_where||' AND r.source<>current_source'),
      entry_where, 'WHERE e.organization_id=org AND e.source<>current_source'
         ||' AND NOT starts_with(e.source,current_source||'':part:'') AND l.dimensions');
END
$install$;

CREATE FUNCTION accounting.validate_foreign_shipment_receipt(receipt_id integer) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
  r accounting.shipment_accounting_receipt;
  act wms.physical_shipment_act;
  policy accounting.policy;
  page_entry accounting.entry;
  page_line accounting.line;
  proof_line jsonb;
  book_source jsonb;
  page jsonb;
  expected_page jsonb;
  basis jsonb;
  valuation jsonb;
  snapshot jsonb;
  settings jsonb;
  buyer jsonb;
  account_category text;
  derived_turnover numeric := 0;
  totals jsonb;
  n int := 0;
  k int;
  expected_source text;
  currency_code text;
  advance_code text;
  buyer_code text;
  revenue_code text;
  vat_revenue_code text;
  vat_code text;
  expense_code text;
  dims jsonb;
  expected_rule text;
  commercial jsonb;
BEGIN
  SELECT * INTO STRICT r FROM accounting.shipment_accounting_receipt WHERE id=receipt_id;
  SELECT * INTO STRICT act FROM wms.physical_shipment_act a WHERE a.organization_id=r.organization_id
      AND r.source='wms:physical-shipment:'||a.organization_id||':'||a.source_key;
  PERFORM 1 FROM accounting.organization WHERE id=r.organization_id FOR UPDATE;
  snapshot := r.snapshot::jsonb;
  basis := snapshot->'fx_basis';
  valuation := basis->'valuation';
  currency_code := valuation->>'currency';
  SELECT * INTO STRICT policy FROM accounting.policy WHERE id=(valuation->>'policy_id')::int;
  settings := policy.document_posting::jsonb->'sales';
  advance_code := policy.currency_revaluation->>'customer_advance_account';
  buyer_code := settings->>'buyer_account';
  revenue_code := settings->>'revenue_account';
  vat_revenue_code := settings->>'vat_revenue_account';
  vat_code := settings->>'vat_payable_account';
  expense_code := settings->>'expense_account';
  buyer := valuation->'transaction_basis';
  dims := jsonb_strip_nulls(jsonb_build_object(
    'counterparty',buyer->>'buyer_name','counterparty_id',buyer->>'buyer_id',
    'counterparty_unp',nullif(buyer->>'buyer_unp',''),'contract',buyer->>'contract_number',
    'contract_id',buyer->>'contract_id','contract_version',buyer->>'contract_version',
    'contract_source','sales','contract_title','Договор продажи'));
  totals := basis->'totals';
  expected_rule := 'fx-shipment-v1:'||accounting.financial_sha(
      (basis-'journal_pages')||jsonb_build_object('totals',totals-ARRAY['debit_byn','credit_byn']));
  IF r.act_digest IS DISTINCT FROM act.digest
     OR r.command->>'expected_act_digest' IS DISTINCT FROM act.digest
     OR snapshot->'act' IS DISTINCT FROM jsonb_build_object(
         'act_id',act.id,'source_key',act.source_key,'request_hash',act.request_hash,'digest',act.digest,'snapshot',act.snapshot)
     OR jsonb_typeof(valuation->'earlier_acts') IS DISTINCT FROM 'array'
     OR jsonb_array_length(valuation->'earlier_acts')<>0
     OR r.basis_digest IS DISTINCT FROM accounting.financial_sha(basis)
     OR r.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
     OR r.command->>'policy_id' IS DISTINCT FROM policy.id::text
     OR r.command->>'posting_date' IS DISTINCT FROM to_char(act.operation_date,'YYYY-MM-DD')
     OR (policy.currency_revaluation::jsonb->'monetary_accounts' ? buyer_code) IS NOT TRUE
     OR (buyer_code ~ '^62([.]|$)' AND revenue_code ~ '^90[.]1([.]|$)'
          AND vat_revenue_code ~ '^90[.]2([.]|$)' AND vat_code ~ '^68([.]|$)'
          AND expense_code ~ '^90[.]4([.]|$)') IS NOT TRUE
     OR jsonb_typeof(snapshot->'pages') IS DISTINCT FROM 'array'
     OR jsonb_typeof(basis->'journal_pages') IS DISTINCT FROM 'array'
     OR jsonb_array_length(snapshot->'pages')<>jsonb_array_length(basis->'journal_pages')
     OR jsonb_array_length(snapshot->'pages')=0
     OR snapshot->'costs' IS DISTINCT FROM (SELECT jsonb_agg(value->'valuation' ORDER BY ord)
             FROM jsonb_array_elements(basis->'inventory_cost'->'lots') WITH ORDINALITY v(value,ord)) THEN
    RAISE EXCEPTION 'Foreign shipment receipt requires its exact original and reviewed journal';
  END IF;

  PERFORM accounting.verify_fx_shipment_value_for_write(r.organization_id,act.id,valuation,r.source);

  SELECT jsonb_agg(jsonb_build_object('line_no',value->'line_no','gross_byn',value->'gross_byn',
           'net_byn',value->'net_byn','vat_byn',value->'vat_byn') ORDER BY ord)
    INTO commercial FROM jsonb_array_elements(valuation->'lines') WITH ORDINALITY v(value,ord);
  IF snapshot->'commercial' IS DISTINCT FROM commercial
     OR (totals->>'net_revenue_byn')::numeric IS DISTINCT FROM (valuation->'totals'->>'net_byn')::numeric
     OR (totals->>'cost_of_sales_byn')::numeric IS DISTINCT FROM
         (SELECT sum((value->>'issue_cost_byn')::numeric) FROM jsonb_array_elements(snapshot->'costs'))
     OR (totals->>'gross_profit_byn')::numeric IS DISTINCT FROM
         (totals->>'net_revenue_byn')::numeric-(totals->>'cost_of_sales_byn')::numeric THEN
    RAISE EXCEPTION 'Foreign shipment financial result differs from the authenticated basis';
  END IF;

  -- Use the existing cost-history guard after matching the warehouse act's
  -- actual receipt slices to the allocation. The receipt cannot substitute
  -- a different lot, even one with a compatible price.
  IF EXISTS (
    WITH physical AS (
      SELECT row->>'source' AS line_source, lot.batch_ref AS lot, sum((slice->>'qty')::numeric) AS qty
       FROM jsonb_array_elements(act.snapshot::jsonb->'lines') row
       CROSS JOIN LATERAL jsonb_array_elements(row->'origin_slices') slice
       JOIN wms.receipt_line lot ON lot.id=(slice->>'receipt_line_id')::int
       GROUP BY row->>'source',lot.batch_ref
    ), mapped AS (
      SELECT row->>'line_source' AS line_source,row->>'lot' AS lot,sum((row->>'quantity')::numeric) AS qty
        FROM jsonb_array_elements(snapshot->'mapping') row
       GROUP BY row->>'line_source',row->>'lot'
    )
    (SELECT * FROM physical EXCEPT ALL SELECT * FROM mapped)
    UNION ALL
    (SELECT * FROM mapped EXCEPT ALL SELECT * FROM physical)
  ) OR EXISTS (
    SELECT 1 FROM jsonb_array_elements(snapshot->'mapping') row
      WHERE row->>'expense_account' IS DISTINCT FROM expense_code
         OR ((row->>'quantity')::numeric>0) IS NOT TRUE
  ) OR EXISTS (
    SELECT 1 FROM wms.physical_shipment_line p WHERE p.act_id=act.id
      AND p.qty IS DISTINCT FROM (SELECT sum((row->>'quantity')::numeric)
            FROM jsonb_array_elements(snapshot->'mapping') row WHERE row->>'line_source'=p.source)
  ) THEN
    RAISE EXCEPTION 'Foreign shipment allocation must cover the actual warehouse receipt slices';
  END IF;

  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(basis->'inventory_cost'->'lots') item
      LEFT JOIN accounting.line acquisition ON acquisition.id=(item->>'line_id')::int
      LEFT JOIN accounting.entry origin ON origin.id=acquisition.entry_id
    WHERE origin.organization_id IS DISTINCT FROM r.organization_id
       OR origin.id IS DISTINCT FROM (item->>'entry_id')::int
       OR origin.digest IS DISTINCT FROM item->>'entry_digest'
       OR acquisition.account_code IS DISTINCT FROM item->>'account'
       OR acquisition.side IS DISTINCT FROM 'debit' OR acquisition.quantity IS NULL
       OR acquisition.dimensions::jsonb IS DISTINCT FROM item->'valuation'->'inventory_dimensions'
       OR item->'inventory_dimensions' IS DISTINCT FROM item->'valuation'->'inventory_dimensions'
       OR item->>'basis_digest' IS DISTINCT FROM item->'valuation'->>'basis_digest'
       OR (item->>'cost_byn')::numeric IS DISTINCT FROM (item->'valuation'->>'issue_cost_byn')::numeric
       OR (item->>'quantity')::numeric IS DISTINCT FROM (item->'valuation'->>'issue_quantity')::numeric
       OR EXISTS (
         WITH expected AS (
           SELECT jsonb_build_object('line_source',physical->'source','qty',s->'qty',
                  'receipt_line_id',s->'receipt_line_id','source_movement_id',s->'source_movement_id') AS part
           FROM jsonb_array_elements(act.snapshot::jsonb->'lines') physical
           CROSS JOIN LATERAL jsonb_array_elements(physical->'origin_slices') s
           JOIN wms.receipt_line wms_line ON wms_line.id=(s->>'receipt_line_id')::int
           WHERE physical->>'warehouse'=item->>'warehouse' AND physical->>'sku_code'=item->>'sku_code'
             AND wms_line.batch_ref=item->>'lot'
         ), actual AS (SELECT value AS part FROM jsonb_array_elements(item->'allocations'))
         (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
         UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
       )
       OR EXISTS (
         SELECT 1 FROM accounting.line other JOIN accounting.entry other_entry ON other_entry.id=other.entry_id
         WHERE other_entry.organization_id=r.organization_id AND other.id<>acquisition.id
            AND other.side='debit' AND other.quantity>0 AND other.account_code=acquisition.account_code
            AND other.dimensions->>'warehouse'=item->>'warehouse'
            AND other.dimensions->>'sku'=item->>'sku_code' AND other.dimensions->>'lot'=item->>'lot'
       )
       OR NOT EXISTS (
         SELECT 1 FROM jsonb_array_elements(snapshot->'mapping') m
          JOIN wms.physical_shipment_line p ON p.act_id=act.id AND p.source=m->>'line_source'
         WHERE m->>'lot'=item->>'lot' AND m->>'account'=acquisition.account_code
            AND p.warehouse=item->>'warehouse' AND p.sku_code=item->>'sku_code'
       )
       OR EXISTS (
         SELECT 1
         FROM jsonb_array_elements(act.snapshot::jsonb->'lines') physical
         CROSS JOIN LATERAL jsonb_array_elements(physical->'origin_slices') s
         JOIN wms.receipt_line wms_line ON wms_line.id=(s->>'receipt_line_id')::int
         JOIN wms.receipt wms_receipt ON wms_receipt.id=wms_line.receipt_id
         WHERE physical->>'warehouse'=item->>'warehouse' AND physical->>'sku_code'=item->>'sku_code'
           AND wms_line.batch_ref=item->>'lot'
           AND (
             (wms_receipt.source='procurement' AND NOT EXISTS (
               SELECT 1 FROM wms.primary_receipt_binding bind
                JOIN procurement.receipt_posting booked ON booked.receipt_id=bind.source_receipt_id
                   AND booked.version=bind.source_version
                JOIN procurement.receipt_revision rev ON rev.receipt_id=booked.receipt_id AND rev.version=booked.version
                WHERE bind.receipt_id=wms_receipt.id AND bind.organization_id=r.organization_id
                  AND booked.entry_id=origin.id AND booked.digest=origin.digest
                  AND EXISTS (SELECT 1 FROM jsonb_array_elements(bind.line_bindings::jsonb) binding
                    WHERE binding->>'receipt_line_id'=wms_line.id::text
                      AND item->'acquisition' IS NOT DISTINCT FROM jsonb_build_object(
                        'receipt_id',bind.source_receipt_id,'version',bind.source_version,
                        'line_number',binding->'position','source_line',binding->'source_line')
                      AND acquisition.id=(SELECT posted_line.id FROM accounting.line posted_line
                        WHERE posted_line.entry_id=booked.entry_id ORDER BY posted_line.id
                        OFFSET (SELECT coalesce(sum(1+CASE WHEN (previous_item->>'vat_amount')::numeric>0 THEN 1 ELSE 0 END),0)
                          FROM jsonb_array_elements(rev.document::jsonb->'items') WITH ORDINALITY p(previous_item,pos)
                          WHERE pos<(binding->>'position')::int)
                        LIMIT 1))
              ))
              OR (wms_receipt.source='customer_return' AND NOT EXISTS (
                SELECT 1 FROM wms.shipment_return_stock_admission_line admitted
                WHERE admitted.organization_id=r.organization_id AND admitted.receipt_line_id=wms_line.id
                   AND admitted.source_movement_id=(s->>'source_movement_id')::int
                   AND admitted.accounting_line_id=acquisition.id
                   AND item->'acquisition' IS NOT DISTINCT FROM jsonb_build_object(
                     'kind','customer_return','admission_id',admitted.admission_id,'admission_line_id',admitted.id,
                     'quality_line_id',admitted.quality_line_id,
                     'accounting_receipt_id',(SELECT a.accounting_receipt_id FROM wms.shipment_return_stock_admission a
                                             WHERE a.id=admitted.admission_id),
                     'accounting_line_id',admitted.accounting_line_id)
              ))
              OR wms_receipt.source NOT IN ('procurement','customer_return')
           )
       )
  ) THEN
    RAISE EXCEPTION 'Foreign shipment cost must originate in the exact posted acquisition';
  END IF;

  FOR page IN SELECT value FROM jsonb_array_elements(snapshot->'pages') LOOP
    expected_page := basis->'journal_pages'->n;
    n := n+1;
    expected_source := r.source||CASE WHEN n=1 THEN '' ELSE ':part:'||n END;
    SELECT * INTO STRICT page_entry FROM accounting.entry WHERE id=(page->>'entry_id')::int;
    IF page-'entry_id' IS DISTINCT FROM expected_page
       OR page_entry.organization_id<>r.organization_id OR page_entry.source<>expected_source OR page_entry.source_version<>1
       OR page_entry.operation<>'inventory_sale' OR page_entry.rule_version IS DISTINCT FROM expected_rule
       OR page_entry.operation_date<>act.operation_date OR page_entry.posting_date<>act.operation_date OR page_entry.document_date<>act.operation_date
       OR page_entry.policy_id<>policy.id OR page_entry.actor<>r.actor OR page_entry.opening OR page_entry.correction_of IS NOT NULL
       OR (n=1 AND page_entry.id<>r.anchor_entry_id)
       OR page_entry.digest IS DISTINCT FROM page->>'digest'
       OR page_entry.digest IS DISTINCT FROM accounting.financial_sha(page->'posting')
       OR accounting.posting_body_projection(accounting.financial_posting_body(page_entry.id),false)
           IS DISTINCT FROM accounting.posting_body_projection(page->'posting',false)
       OR jsonb_typeof(page->'foreign_line_basis') IS DISTINCT FROM 'array'
       OR (SELECT sum(CASE WHEN side='debit' THEN amount ELSE -amount END) FROM accounting.line
           WHERE entry_id=page_entry.id) IS DISTINCT FROM 0::numeric THEN
      RAISE EXCEPTION 'Foreign shipment journal pages are incomplete or inconsistent';
    END IF;

    k := 0;
    FOR page_line IN SELECT * FROM accounting.line WHERE entry_id=page_entry.id ORDER BY id LOOP
      k := k+1;
      SELECT value INTO proof_line FROM jsonb_array_elements(page->'foreign_line_basis')
        WHERE value->'line_number'=to_jsonb(k);
      IF page_line.cash OR page_line.cash_activity IS NOT NULL OR page_line.amount<=0 OR page_line.amount>='Infinity'::numeric THEN
        RAISE EXCEPTION 'Foreign shipment cannot create cash or invalid ledger amounts';
      END IF;
      IF page_line.side='debit' THEN derived_turnover := derived_turnover+page_line.amount; END IF;
      IF page_line.currency=currency_code AND page_line.side='debit' AND page_line.original_amount>0 AND page_line.quantity IS NULL THEN
        IF jsonb_typeof(proof_line->'invoice_line') IS DISTINCT FROM 'number'
           OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(valuation->'lines') v
                          WHERE v->'line_no'=proof_line->'invoice_line')
           OR (SELECT count(*) FROM jsonb_array_elements(page->'foreign_line_basis') v
                         WHERE v->'line_number'=to_jsonb(k))<>1 THEN
          RAISE EXCEPTION 'Foreign shipment ledger line lacks an exact invoice line';
        END IF;
        IF page_line.account_code=advance_code AND proof_line->>'role'='customer_advance' THEN
          SELECT value INTO STRICT book_source FROM jsonb_array_elements(valuation->'advance_sources')
            WHERE value->'entry_id'=proof_line->'bank_entry_id';
          IF proof_line->>'bank_receipt_digest' IS DISTINCT FROM book_source->>'digest'
             OR page_line.rate IS DISTINCT FROM (book_source->'rate'->>'rate')::numeric
             OR page_line.rate_scale IS DISTINCT FROM (book_source->'rate'->>'rate_scale')::int
             OR page_line.rate_date IS DISTINCT FROM (book_source->'rate'->>'rate_date')::date
             OR page_line.rate_source IS DISTINCT FROM book_source->'rate'->>'rate_source'
             OR page_line.dimensions::jsonb IS DISTINCT FROM dims||jsonb_build_object(
                    'settlement_document','customer-advance:fx:'||act.document_id) THEN
            RAISE EXCEPTION 'Foreign shipment advance line differs from the bank receipt';
          END IF;
          account_category := 'liability';
        ELSIF page_line.account_code=buyer_code AND proof_line->>'role'='receivable' THEN
          book_source := valuation->'shipment_rate';
          IF proof_line->'rate_audit_id' IS DISTINCT FROM book_source->'audit_id'
             OR page_line.rate IS DISTINCT FROM (book_source->>'official_rate')::numeric
             OR page_line.rate_scale IS DISTINCT FROM (book_source->>'scale')::int
             OR page_line.rate_date IS DISTINCT FROM act.operation_date
             OR page_line.rate_source IS DISTINCT FROM 'NBRB:'||(book_source->>'audit_id')
             OR page_line.dimensions::jsonb IS DISTINCT FROM dims||jsonb_build_object(
                    'settlement_document','sales:document:'||act.document_id) THEN
            RAISE EXCEPTION 'Foreign shipment debit differs from the verified shipment-day rate and buyer';
          END IF;
          account_category := 'asset';
        ELSE
          RAISE EXCEPTION 'Foreign shipment settlement ledger role is invalid';
        END IF;
        IF page_line.amount IS DISTINCT FROM accounting.fx_shipment_share(page_line.rate,page_line.original_amount*100,page_line.rate_scale)/100
          OR NOT EXISTS (SELECT 1 FROM accounting.account WHERE id=page_line.account_id AND currency_tracking) THEN
          RAISE EXCEPTION 'Foreign shipment settlement conversion differs';
        END IF;
      ELSIF page_line.currency='BYN' AND page_line.original_amount IS NULL AND page_line.rate IS NULL AND page_line.rate_scale IS NULL
           AND page_line.rate_date IS NULL AND page_line.rate_source IS NULL AND proof_line IS NULL THEN
        IF page_line.account_code ~ '^41([.]|$)' AND page_line.side='credit' AND page_line.quantity>0 THEN account_category := 'asset';
        ELSIF page_line.account_code=expense_code AND page_line.side='debit' AND page_line.quantity IS NULL THEN account_category := 'expense';
        ELSIF page_line.account_code IN (revenue_code,vat_revenue_code,vat_code) AND page_line.quantity IS NULL
             AND page_line.side=(CASE WHEN page_line.account_code=vat_revenue_code THEN 'debit' ELSE 'credit' END)
             AND page_line.dimensions->>'vat_basis'='Выпущенный счёт'
             AND EXISTS (SELECT 1 FROM jsonb_array_elements(valuation->'lines') v
                         WHERE (v->>'vat_rate')::numeric=(page_line.dimensions->>'vat_rate')::numeric) THEN
          account_category := CASE WHEN page_line.account_code=vat_code THEN 'liability' ELSE 'income' END;
        ELSE
          RAISE EXCEPTION 'Foreign shipment BYN ledger role is invalid';
        END IF;
      ELSE
        RAISE EXCEPTION 'Foreign shipment correction or currency requires separate review';
      END IF;
      IF page_line.category IS DISTINCT FROM account_category OR page_line.account_id IS DISTINCT FROM
         accounting.shipment_account_contract(r.organization_id,page_line.account_code,act.operation_date,
            page_line.dimensions::jsonb,account_category,page_line.quantity IS NOT NULL) THEN
        RAISE EXCEPTION 'Foreign shipment line must match the effective account';
      END IF;
    END LOOP;
    IF jsonb_array_length(page->'foreign_line_basis')<>(SELECT count(*) FROM accounting.line WHERE entry_id=page_entry.id
            AND currency=currency_code) THEN
      RAISE EXCEPTION 'Foreign shipment settlement lines and their evidence do not match';
    END IF;
  END LOOP;

  IF (SELECT count(*) FROM accounting.entry WHERE organization_id=r.organization_id
         AND (source=r.source OR starts_with(source,r.source||':part:')))<>n
     OR (totals->>'debit_byn')::numeric IS DISTINCT FROM derived_turnover
     OR (totals->>'credit_byn')::numeric IS DISTINCT FROM derived_turnover THEN
    RAISE EXCEPTION 'Foreign shipment journal has extra pages or incorrect turnovers';
  END IF;

  -- Independently compare the ledger positions to the verified act totals.
  IF EXISTS (
    WITH lines AS (
      SELECT l.* FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
       WHERE e.organization_id=r.organization_id AND (e.source=r.source OR starts_with(e.source,r.source||':part:'))
    ), commercial_lines AS (
      SELECT account_code,sum(amount) AS amount,sum(original_amount) AS nominal FROM lines
       WHERE account_code IN (buyer_code,advance_code) GROUP BY account_code
    ), expected AS (
      SELECT buyer_code AS code,(valuation->'totals'->>'debt_byn')::numeric AS amount,
                            (valuation->'totals'->>'debt')::numeric AS nominal
      UNION ALL
      SELECT advance_code,(valuation->'totals'->>'advance_applied_byn')::numeric,
                          (valuation->'totals'->>'advance_applied')::numeric
    )
    SELECT 1 FROM expected exp LEFT JOIN commercial_lines cl ON exp.code=cl.account_code
     WHERE ROW(exp.amount,exp.nominal) IS DISTINCT FROM ROW(coalesce(cl.amount,0),coalesce(cl.nominal,0))
  ) OR EXISTS (
    WITH expected AS (
      SELECT (v->>'vat_rate')::numeric AS rate,sum((v->>'gross_byn')::numeric) AS revenue,
         sum((v->>'vat_byn')::numeric) AS vat
      FROM jsonb_array_elements(valuation->'lines') v GROUP BY (v->>'vat_rate')::numeric
    ), accounted AS (
      SELECT (l.dimensions->>'vat_rate')::numeric AS rate,
         coalesce(sum(l.amount) FILTER (WHERE l.account_code=revenue_code),0) AS revenue,
         coalesce(sum(l.amount) FILTER (WHERE l.account_code=vat_revenue_code),0) AS vat_debit,
         coalesce(sum(l.amount) FILTER (WHERE l.account_code=vat_code),0) AS vat_credit
      FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
      WHERE e.organization_id=r.organization_id AND (e.source=r.source OR starts_with(e.source,r.source||':part:'))
        AND l.account_code IN (revenue_code,vat_revenue_code,vat_code)
      GROUP BY (l.dimensions->>'vat_rate')::numeric
    )
    SELECT 1 FROM expected f FULL JOIN accounted a USING (rate)
    WHERE ROW(coalesce(f.revenue,0),coalesce(f.vat,0),coalesce(f.vat,0))
             IS DISTINCT FROM ROW(coalesce(a.revenue,0),coalesce(a.vat_debit,0),coalesce(a.vat_credit,0))
  ) THEN
    RAISE EXCEPTION 'Foreign shipment ledger differs from the verified commercial position';
  END IF;

  IF EXISTS (
    WITH expected AS (
      SELECT (v->>'line_no')::int AS invoice_line, item.role,item.nominal,item.book
      FROM jsonb_array_elements(valuation->'lines') v
      CROSS JOIN LATERAL (VALUES
          ('receivable',(v->>'debt')::numeric,(v->>'debt_byn')::numeric),
          ('customer_advance',(v->>'advance_applied')::numeric,(v->>'advance_applied_byn')::numeric)
      ) item(role,nominal,book)
      WHERE item.nominal>0
    ), actual AS (
      SELECT (f->>'invoice_line')::int AS invoice_line, f->>'role' AS role,
             sum((payload.ledger_line->>'original_amount')::numeric) AS nominal,
             sum((payload.ledger_line->>'amount')::numeric) AS book
      FROM jsonb_array_elements(snapshot->'pages') p
      CROSS JOIN LATERAL jsonb_array_elements(p->'foreign_line_basis') f
      CROSS JOIN LATERAL (SELECT p->'posting'->'lines'->((f->>'line_number')::int-1) AS ledger_line) payload
      GROUP BY (f->>'invoice_line')::int,f->>'role'
    )
    (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
    UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
  ) THEN
    RAISE EXCEPTION 'Foreign shipment settlement attribution differs by invoice line';
  END IF;

  IF EXISTS (
    WITH expected AS (
      SELECT jsonb_build_object('role',x.role,'line_no',v->'line_no','account',x.account,'side',x.side,
         'currency',x.currency,'amount_byn',x.book,'dimensions',x.dims)
         || coalesce(x.metadata,'{}'::jsonb) AS row
      FROM jsonb_array_elements(valuation->'lines') v
      CROSS JOIN LATERAL (SELECT jsonb_build_object('vat_rate',v->'vat_rate','vat_basis','Выпущенный счёт') AS taxes) tax
      CROSS JOIN LATERAL (VALUES
        ('customer_advance',advance_code,'debit',currency_code,v->'advance_applied_byn',
          dims||jsonb_build_object('settlement_document','customer-advance:fx:'||act.document_id),
          jsonb_build_object('original_amount',v->'advance_applied'),(v->>'advance_applied')::numeric>0),
        ('receivable',buyer_code,'debit',currency_code,v->'debt_byn',
          dims||jsonb_build_object('settlement_document','sales:document:'||act.document_id),
          jsonb_build_object('original_amount',v->'debt','official_conversion_byn',v->'debt_byn',
                             'conversion_carry_byn','0.00'),(v->>'debt')::numeric>0),
        ('sales_revenue',revenue_code,'credit','BYN',v->'gross_byn',tax.taxes,NULL,
          (v->>'gross_byn')::numeric>0 OR (v->>'advance_applied')::numeric>0),
        ('vat_on_revenue',vat_revenue_code,'debit','BYN',v->'vat_byn',tax.taxes,NULL,(v->>'vat_byn')::numeric>0),
        ('vat_payable',vat_code,'credit','BYN',v->'vat_byn',tax.taxes,NULL,(v->>'vat_byn')::numeric>0)
      ) x(role,account,side,currency,book,dims,metadata,included) WHERE x.included
      UNION ALL
      SELECT jsonb_build_object('role','cost_of_sales','side','debit','account',expense_code,'currency','BYN',
         'amount_byn',v->'cost_byn','dimensions','{}'::jsonb,'cost_basis_digest',v->'basis_digest')
      FROM jsonb_array_elements(basis->'inventory_cost'->'lots') v
      UNION ALL
      SELECT jsonb_build_object('role','inventory_issue','side','credit','account',v->'account','currency','BYN',
         'amount_byn',v->'cost_byn','quantity',v->'quantity','dimensions',v->'inventory_dimensions',
         'cost_basis_digest',v->'basis_digest')
      FROM jsonb_array_elements(basis->'inventory_cost'->'lots') v
    ), actual AS (
      SELECT value AS row FROM jsonb_array_elements(basis->'draft_lines')
    )
    (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
    UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
  ) THEN
    RAISE EXCEPTION 'Foreign shipment draft differs from verified lines and amounts';
  END IF;

  IF EXISTS (
    WITH source_ranges AS (
      SELECT value->>'entry_id' AS entry_id,(value->>'amount')::numeric*100 AS nominal,
             sum((value->>'amount')::numeric*100) OVER (ORDER BY ord) AS prefix,
             sum((value->>'amount')::numeric*100) OVER () AS pool
      FROM jsonb_array_elements(valuation->'advance_sources') WITH ORDINALITY v(value,ord)
    ), source_claim AS (
      SELECT entry_id,
             accounting.fx_shipment_share((valuation->'totals'->>'advance_applied')::numeric*100,
                                           prefix-nominal,pool) AS lower_bound,
             accounting.fx_shipment_share((valuation->'totals'->>'advance_applied')::numeric*100,
                                           prefix,pool) AS upper_bound
      FROM source_ranges
    ), invoice_ranges AS (
      SELECT value->>'line_no' AS invoice_line,(value->>'advance_applied')::numeric*100 AS nominal,
             sum((value->>'advance_applied')::numeric*100) OVER (ORDER BY ord) AS prefix
      FROM jsonb_array_elements(valuation->'lines') WITH ORDINALITY v(value,ord)
    ), expected AS (
      SELECT x.invoice_line,b.entry_id,
         least(x.prefix,b.upper_bound)-greatest(x.prefix-x.nominal,b.lower_bound) AS amount
      FROM invoice_ranges x CROSS JOIN source_claim b
      WHERE least(x.prefix,b.upper_bound)>greatest(x.prefix-x.nominal,b.lower_bound)
    ), actual AS (
      SELECT f->>'invoice_line' AS invoice_line,f->>'bank_entry_id' AS entry_id,
             (payload.ledger_line->>'original_amount')::numeric*100 AS amount
      FROM jsonb_array_elements(snapshot->'pages') p
      CROSS JOIN LATERAL jsonb_array_elements(p->'foreign_line_basis') f
      CROSS JOIN LATERAL (SELECT p->'posting'->'lines'->((f->>'line_number')::int-1) AS ledger_line) payload
      WHERE f->>'role'='customer_advance'
    )
    (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
    UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
  ) THEN
    RAISE EXCEPTION 'Foreign shipment receipt order differs by invoice line and bank advance';
  END IF;

  -- Independently cap the nominal and historical amount per bank receipt.
  IF EXISTS (
    WITH sources AS (
      SELECT value AS source, sum((value->>'amount')::numeric*100) OVER (ORDER BY ord) AS prefix
      FROM jsonb_array_elements(valuation->'advance_sources') WITH ORDINALITY s(value,ord)
    ), allocation AS (
      SELECT (source->>'entry_id')::int AS entry_id, source,
         accounting.fx_shipment_share((valuation->'totals'->>'advance_applied')::numeric*100,prefix,
                   (SELECT max(prefix) FROM sources))
         - accounting.fx_shipment_share((valuation->'totals'->>'advance_applied')::numeric*100,
                   prefix-(source->>'amount')::numeric*100,(SELECT max(prefix) FROM sources)) AS nominal
      FROM sources
    ), actual AS (
      SELECT (f->>'bank_entry_id')::int AS entry_id,sum((payload.ledger_line->>'original_amount')::numeric)*100 AS nominal,
             sum((payload.ledger_line->>'amount')::numeric)*100 AS book
      FROM jsonb_array_elements(snapshot->'pages') p
      CROSS JOIN LATERAL jsonb_array_elements(p->'foreign_line_basis') f
      CROSS JOIN LATERAL (SELECT p->'posting'->'lines'->((f->>'line_number')::int-1) AS ledger_line) payload
      WHERE f->>'role'='customer_advance' GROUP BY (f->>'bank_entry_id')::int
    )
    SELECT 1 FROM allocation m FULL JOIN actual a USING (entry_id)
    WHERE ROW(coalesce(m.nominal,0),coalesce(accounting.fx_shipment_share((m.source->>'book_byn')::numeric*100,
                  m.nominal,(m.source->>'amount')::numeric*100),0))
       IS DISTINCT FROM ROW(coalesce(a.nominal,0),coalesce(a.book,0))
  ) THEN
    RAISE EXCEPTION 'Foreign shipment exceeds or substitutes a bank advance slice';
  END IF;

  PERFORM accounting.validate_shipment_costs(r.id);
END
$$;

CREATE OR REPLACE FUNCTION accounting.validate_shipment_receipt(receipt_id integer) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
  IF (SELECT command->>'format' FROM accounting.shipment_accounting_receipt WHERE id=receipt_id)='fx-shipment-v1' THEN
    PERFORM accounting.validate_foreign_shipment_receipt(receipt_id);
  ELSE
    PERFORM accounting.validate_legacy_shipment_receipt(receipt_id);
  END IF;
END
$$;

CREATE FUNCTION accounting.is_foreign_shipment_entry(entry_key integer) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT EXISTS (
    SELECT 1 FROM accounting.entry e JOIN accounting.shipment_accounting_receipt r
      ON r.organization_id=e.organization_id AND (r.source=e.source OR starts_with(e.source,r.source||':part:'))
    JOIN accounting.source_control c ON c.organization_id=r.organization_id AND c.source=r.source
        AND c.version=1 AND c.entry_id=r.anchor_entry_id
    WHERE e.id=entry_key AND r.command->>'format'='fx-shipment-v1'
      AND starts_with(e.rule_version,'fx-shipment-v1:')
  )
$$;

CREATE FUNCTION accounting.require_foreign_shipment_ledger() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF (starts_with(NEW.rule_version,'fx-shipment-v1:') OR EXISTS (
    SELECT 1 FROM wms.physical_shipment_act a JOIN sales.deal_document d ON d.id=a.document_id
    WHERE a.organization_id=NEW.organization_id AND d.snapshot_json->>'currency'<>'BYN'
      AND (NEW.source='wms:physical-shipment:'||a.organization_id||':'||a.source_key
           OR starts_with(NEW.source,'wms:physical-shipment:'||a.organization_id||':'||a.source_key||':part:'))
  )) AND NOT accounting.is_foreign_shipment_entry(NEW.id) THEN
    RAISE EXCEPTION 'Foreign shipment journal requires its complete atomic receipt';
  END IF;
  RETURN NULL;
END
$$;

CREATE CONSTRAINT TRIGGER require_foreign_shipment_ledger
AFTER INSERT ON accounting.entry DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (starts_with(NEW.source,'wms:physical-shipment:') OR starts_with(NEW.rule_version,'fx-shipment-v1:'))
EXECUTE FUNCTION accounting.require_foreign_shipment_ledger();

DO $guards$
DECLARE
  byn text := pg_get_functiondef('accounting.require_byn_whole_shipment_invoice()'::regprocedure);
  advance text := pg_get_functiondef('accounting.require_foreign_customer_advance_receipt()'::regprocedure);
BEGIN
  IF cardinality(string_to_array(byn,'IF EXISTS ('))<>2
     OR cardinality(string_to_array(advance,'IF NOT EXISTS ('))<>2 THEN
    RAISE EXCEPTION 'Unexpected BYN shipment or advance guard definition';
  END IF;
  EXECUTE replace(byn,'IF EXISTS (','IF (NEW.command->>''format'') IS DISTINCT FROM ''fx-shipment-v1'' AND EXISTS (');
  EXECUTE replace(advance,'IF NOT EXISTS (',
      'IF NOT accounting.is_foreign_shipment_entry(NEW.entry_id) AND NOT EXISTS (');
END
$guards$;
