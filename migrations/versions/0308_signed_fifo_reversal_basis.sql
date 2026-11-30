-- Retain the complete booked source map for a group whose original expense delta
-- was zero but whose post-return reversal amount moved by rounding.
DO $patch$
DECLARE body text := pg_get_functiondef(
    'accounting.fifo_shipment_split_delta(integer,integer,text,jsonb,date,integer,numeric,numeric)'::regprocedure);
    argument_end constant text := 'new_cents numeric)';
    nonzero_only constant text := 'USING (account,dimensions) WHERE g.delta<>0)';
BEGIN
  IF cardinality(string_to_array(body,argument_end))<>2
     OR cardinality(string_to_array(body,nonzero_only))<>2 THEN
    RAISE EXCEPTION 'Unexpected FIFO shipment split source definition';
  END IF;
  EXECUTE replace(replace(body,argument_end,'new_cents numeric, include_unchanged boolean)'),
                  nonzero_only,'USING (account,dimensions) WHERE include_unchanged OR g.delta<>0)');
END
$patch$;

CREATE FUNCTION accounting.split_pool_reversal_basis(
  org integer, expense_key integer, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql AS $basis$
DECLARE package accounting.late_pool_package; original accounting.entry; bookkeeping accounting.line;
        stock_source accounting.line; payable accounting.line;
        movement jsonb; layer jsonb; split_rows jsonb; group_row jsonb; return_row record;
        share jsonb; shifted jsonb; link jsonb; trace jsonb; row_value jsonb; anchor integer; shipment_key integer;
        scope record; pool_overlay jsonb; overlay jsonb := '[]'; expected jsonb := '[]'; events jsonb;
        delta numeric; total numeric; original_entry integer; original_line integer; expense_line_count integer;
BEGIN
  SELECT * INTO STRICT package FROM accounting.late_pool_package WHERE organization_id=org AND late_entry_id=expense_key;
  SELECT * INTO STRICT original FROM accounting.entry WHERE organization_id=org AND id=expense_key;
  IF cutoff IS NULL OR before_entry IS NULL OR cutoff<original.posting_date OR before_entry<=original.id
     OR package.calculation#>>'{document,expense_scope}' IS DISTINCT FROM 'itemized_inventory'
     OR package.calculation#>>'{document,currency}' IS DISTINCT FROM 'BYN'
     OR package.calculation->>'inventory_method' IS DISTINCT FROM 'fifo'
     OR EXISTS (SELECT 1 FROM accounting.late_pool_output_cost_link WHERE package_id=package.id) THEN
    RAISE EXCEPTION 'Unsupported signed FIFO expense basis';
  END IF;
  PERFORM accounting.verify_late_pool_package(package.id);
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(package.calculation->'destinations') item
    WHERE item->>'kind' NOT IN ('inventory','shipment_split')
      AND (item->>'delta_byn')::numeric IS DISTINCT FROM 0
  ) THEN
    RAISE EXCEPTION 'Signed reversal requires a separate check for other original expense destinations';
  END IF;

  FOR movement IN
    SELECT m.item FROM jsonb_array_elements(package.calculation->'pools') pool
    CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') AS m(item)
    WHERE m.item->>'kind'='shipment_split' AND jsonb_array_length(m.item->'destinations')>0
  LOOP
    layer := movement#>'{baseline,layers,0}';
    shipment_key := (movement->>'receipt_id')::integer;
    SELECT anchor_entry_id INTO STRICT anchor FROM accounting.shipment_accounting_receipt
      WHERE organization_id=org AND id=shipment_key;
    split_rows := accounting.fifo_shipment_split_delta(org,shipment_key,
      layer->>'inventory_account',layer->'inventory_dimensions',original.posting_date,original.id,
      (movement#>>'{baseline,amount_byn}')::numeric*100,
      (movement#>>'{prospective,amount_byn}')::numeric*100,true);
    shifted := '[]';
    FOR return_row IN
      SELECT h.id AS receipt_id,l.quality_line_id
      FROM accounting.shipment_return_accounting_receipt h
      JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
      JOIN accounting.line returned_stock ON returned_stock.id=l.accounting_line_id
        AND returned_stock.entry_id=l.accounting_entry_id
      WHERE h.organization_id=org AND h.shipment_receipt_id=shipment_key
        AND h.posting_date<=cutoff AND h.anchor_entry_id<before_entry
        AND returned_stock.account_code=layer->>'inventory_account'
        AND l.original_lot=layer#>>'{inventory_dimensions,lot}'
        AND l.warehouse=layer#>>'{inventory_dimensions,warehouse}'
        AND l.sku_code=layer#>>'{inventory_dimensions,sku}'
      ORDER BY h.posting_date,h.anchor_entry_id,l.id
    LOOP
      share := accounting.split_return_expense_share(org,package.id,return_row.receipt_id,return_row.quality_line_id);
      link := jsonb_build_object('receipt_id',return_row.receipt_id,
        'entry_id',share->'source_entry_id','line_id',share->'source_line_id',
        'quality_line_id',return_row.quality_line_id);
      shifted := shifted||jsonb_build_object('link',link,'groups',share->'groups');
      IF (share->>'amount_byn')::numeric<>0 THEN
        SELECT * INTO STRICT stock_source FROM accounting.line
          WHERE id=(share->>'source_line_id')::integer AND entry_id=(share->>'source_entry_id')::integer;
        IF stock_source.account_code IS DISTINCT FROM layer->>'inventory_account'
           OR (stock_source.dimensions->>'warehouse',stock_source.dimensions->>'sku') IS DISTINCT FROM
              (layer#>>'{inventory_dimensions,warehouse}',layer#>>'{inventory_dimensions,sku}')
           OR EXISTS (SELECT 1 FROM jsonb_array_elements(overlay) item
                      WHERE item->'source_line_id'=share->'source_line_id') THEN
          RAISE EXCEPTION 'Signed FIFO return overlay lacks an exact and unique stock debit';
        END IF;
        overlay := overlay||jsonb_build_object(
          'source_entry_id',share->'source_entry_id','source_line_id',share->'source_line_id',
          'amount_byn',-(share->>'amount_byn')::numeric,
          'acquisition_entry_id',layer->'source_entry_id','acquisition_line_id',layer->'source_line_id',
          'account',stock_source.account_code,'warehouse',stock_source.dimensions->>'warehouse',
          'sku',stock_source.dimensions->>'sku');
      END IF;
    END LOOP;
    FOR group_row IN SELECT value FROM jsonb_array_elements(split_rows) LOOP
      SELECT coalesce(sum((item->>'amount_byn')::numeric),0),
             coalesce(jsonb_agg(s.value->'link'||jsonb_build_object('expense_byn',item->'amount_byn')
                              ORDER BY s.ord),'[]'::jsonb)
        INTO delta,trace
      FROM jsonb_array_elements(shifted) WITH ORDINALITY s(value,ord)
      CROSS JOIN LATERAL jsonb_array_elements(s.value->'groups') item
      WHERE item->'account'=group_row->'account' AND item->'dimensions'=group_row->'dimensions'
        AND (item->>'amount_byn')::numeric<>0;
      delta := (group_row->>'delta_byn')::numeric-delta;
      IF delta<>0 THEN
        expected := expected||jsonb_build_object(
          'kind','sold','account',group_row->'account','dimensions',group_row->'dimensions',
          'side',CASE WHEN delta>0 THEN 'credit' ELSE 'debit' END,'amount_byn',abs(delta)::numeric(20,2)::text,
          'shipment_receipt_id',shipment_key,'shipment_entry_id',anchor,
          'inventory_source_entry_id',layer->'source_entry_id','inventory_source_line_id',layer->'source_line_id',
          'acquisition_entry_id',layer->'source_entry_id','acquisition_line_id',layer->'source_line_id',
          'original_booked',group_row->'booked','returns',trace);
      END IF;
    END LOOP;
  END LOOP;
  IF shipment_key IS NULL THEN
    RAISE EXCEPTION 'Signed reversal requires a verified analytical FIFO issue';
  END IF;

  FOR scope IN
    SELECT DISTINCT l.account_code AS account,l.dimensions->>'warehouse' AS warehouse,l.dimensions->>'sku' AS sku
      FROM jsonb_array_elements(package.calculation->'source_apportionment') item
      JOIN accounting.line l ON l.id=(item->>'source_line_id')::integer AND l.entry_id=(item->>'source_entry_id')::integer
      WHERE (item->>'amount_byn')::numeric>0
  LOOP
    SELECT coalesce(jsonb_agg(item),'[]'::jsonb) INTO pool_overlay FROM jsonb_array_elements(overlay) item
     WHERE (item->>'account',item->>'warehouse',item->>'sku')=(scope.account,scope.warehouse,scope.sku);
    events := accounting.fifo_reversal_destinations(org,cutoff,before_entry,
      scope.account,scope.warehouse,scope.sku,'fifo',pool_overlay,original.id);
    FOR row_value IN SELECT value FROM jsonb_array_elements(events)
      WHERE (value->>'delta_byn')::numeric<>0
    LOOP
      delta := -(row_value->>'delta_byn')::numeric;
      SELECT * INTO STRICT stock_source FROM accounting.line WHERE id=(row_value->>'source_line_id')::integer
        AND entry_id=(row_value->>'source_entry_id')::integer;
      SELECT item INTO link FROM jsonb_array_elements(pool_overlay) item
        WHERE item->'source_line_id'=row_value->'source_line_id';
      original_entry := coalesce((link->>'acquisition_entry_id')::integer,stock_source.entry_id);
      original_line := coalesce((link->>'acquisition_line_id')::integer,stock_source.id);
      IF row_value->>'kind'='inventory' THEN
        bookkeeping := stock_source;
      ELSIF row_value->>'kind'='entry' THEN
        IF EXISTS (
          SELECT 1 FROM accounting.shipment_accounting_receipt s
          JOIN accounting.entry e ON e.organization_id=org AND e.id=(row_value->>'identity')::integer
            AND s.source=split_part(e.source,':part:',1)
          JOIN accounting.shipment_return_accounting_receipt r ON r.shipment_receipt_id=s.id AND r.organization_id=org
          JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=r.id
          WHERE s.organization_id=org AND r.posting_date<=cutoff AND r.anchor_entry_id<before_entry
            AND (l.warehouse,l.sku_code,l.original_lot)=(stock_source.dimensions->>'warehouse',
                stock_source.dimensions->>'sku',stock_source.dimensions->>'lot')
        ) THEN
          RAISE EXCEPTION 'Signed reversal requires a separate check for a return after the later issue';
        END IF;
        SELECT * INTO STRICT bookkeeping FROM accounting.line l
          WHERE l.entry_id=(row_value->>'identity')::integer AND l.side='debit' AND l.category='expense'
            AND l.account_code=row_value->>'account' AND l.dimensions::jsonb=row_value->'dimensions'
            AND (row_value->>'shipment_credit_line_id' IS NULL OR l.id=(
              SELECT max(prior.id) FROM accounting.line prior
              WHERE prior.entry_id=l.entry_id AND prior.id<(row_value->>'shipment_credit_line_id')::integer));
      ELSE
        RAISE EXCEPTION 'Unsupported movement in signed FIFO reversal';
      END IF;
      trace := '{}'::jsonb;
      IF row_value->>'kind'='entry' THEN
        trace := jsonb_build_object('shipment_credit_line_id',row_value->'shipment_credit_line_id');
        IF link IS NOT NULL THEN
          trace := trace||jsonb_build_object('inventory_source_entry_id',stock_source.entry_id,
                                            'inventory_source_line_id',stock_source.id);
        END IF;
      END IF;
      expected := expected||(jsonb_build_object(
        'kind',CASE WHEN row_value->>'kind'='inventory' THEN 'inventory' ELSE 'sold' END,
        'source_entry_id',bookkeeping.entry_id,'source_line_id',bookkeeping.id,
        'account',bookkeeping.account_code,'dimensions',bookkeeping.dimensions,
        'side',CASE WHEN delta>0 THEN 'credit' ELSE 'debit' END,'amount_byn',abs(delta)::numeric(20,2)::text,
        'acquisition_entry_id',original_entry,'acquisition_line_id',original_line)||trace);
    END LOOP;
  END LOOP;

  SELECT * INTO STRICT payable FROM accounting.line WHERE entry_id=original.id ORDER BY id DESC LIMIT 1;
  expense_line_count := jsonb_array_length(package.command#>'{accounts,excluded_costs}');
  FOR bookkeeping IN SELECT * FROM accounting.line WHERE entry_id=original.id ORDER BY id DESC OFFSET 1 LIMIT expense_line_count
  LOOP
    IF bookkeeping.side<>'debit' OR bookkeeping.account_code !~ '^(18|44|90|91)([.]|$)' THEN
      RAISE EXCEPTION 'Unverified period expense or input tax in signed reversal';
    END IF;
    expected := expected||jsonb_build_object(
      'kind',CASE WHEN bookkeeping.account_code ~ '^18([.]|$)' THEN 'vat' ELSE 'period' END,
      'source_entry_id',bookkeeping.entry_id,'source_line_id',bookkeeping.id,
      'account',bookkeeping.account_code,'dimensions',bookkeeping.dimensions,
      'side','credit','amount_byn',bookkeeping.amount::numeric(20,2)::text);
  END LOOP;
  SELECT sum((item->>'amount_byn')::numeric*CASE WHEN item->>'side'='credit' THEN 1 ELSE -1 END)
    INTO total FROM jsonb_array_elements(expected) item;
  IF payable.account_code !~ '^60([.]|$)' OR payable.side<>'credit' OR total IS DISTINCT FROM payable.amount THEN
    RAISE EXCEPTION 'Signed FIFO lines do not reconcile to the original supplier amount';
  END IF;
  RETURN jsonb_build_object('lines',expected,'supplier_line_id',payable.id,
                            'original_supplier_byn',payable.amount::numeric(20,2)::text);
END
$basis$;

CREATE FUNCTION accounting.validate_split_pool_reversal_basis(
  org integer, expense_key integer, cutoff date, before_entry integer, submitted jsonb
) RETURNS void LANGUAGE plpgsql AS $compare$
DECLARE expected jsonb;
BEGIN
  IF expense_key IS NULL OR cutoff IS NULL
     OR submitted->'expense_entry_id' IS DISTINCT FROM to_jsonb(expense_key)
     OR submitted->'as_of' IS DISTINCT FROM to_jsonb(to_char(cutoff,'YYYY-MM-DD'))
     OR jsonb_typeof(submitted->'lines') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'Signed FIFO reversal basis differs from the requested expense or date';
  END IF;
  expected := accounting.split_pool_reversal_basis(org,expense_key,cutoff,before_entry);
  IF submitted->'supplier_line_id' IS DISTINCT FROM expected->'supplier_line_id'
     OR submitted->'original_supplier_byn' IS DISTINCT FROM expected->'original_supplier_byn'
     OR EXISTS (
       (SELECT value FROM jsonb_array_elements(expected->'lines')
        EXCEPT ALL SELECT value FROM jsonb_array_elements(submitted->'lines'))
       UNION ALL
       (SELECT value FROM jsonb_array_elements(submitted->'lines')
        EXCEPT ALL SELECT value FROM jsonb_array_elements(expected->'lines'))
     ) THEN
    RAISE EXCEPTION 'Signed FIFO reversal lines differ from independent ledger replay';
  END IF;
END
$compare$;
