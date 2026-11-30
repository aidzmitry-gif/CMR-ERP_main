CREATE FUNCTION accounting.signed_fifo_ordinary_sale_shares(
  org integer, package_key integer, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql AS $ordinary$
DECLARE p accounting.late_pool_package; original accounting.entry; scope record; event jsonb;
        restored jsonb; returned jsonb; destination accounting.line; returned_stock accounting.line;
        events jsonb := '[]'; result jsonb := '[]'; delta numeric; returned_amount numeric;
BEGIN
  SELECT * INTO STRICT p FROM accounting.late_pool_package WHERE id=package_key AND organization_id=org;
  SELECT * INTO STRICT original FROM accounting.entry WHERE id=p.late_entry_id AND organization_id=org;
  IF NOT EXISTS (
    SELECT 1 FROM jsonb_array_elements(p.calculation->'destinations') d(item)
    WHERE d.item->>'kind'='entry' AND (d.item->>'delta_byn')::numeric<>0
  ) THEN RETURN result; END IF;

  FOR scope IN
    SELECT DISTINCT l.account_code AS account,l.dimensions->>'warehouse' AS warehouse,l.dimensions->>'sku' AS sku
    FROM jsonb_array_elements(p.calculation->'source_apportionment') input(item)
    JOIN accounting.line l ON l.id=(input.item->>'source_line_id')::integer
      AND l.entry_id=(input.item->>'source_entry_id')::integer
    WHERE (input.item->>'amount_byn')::numeric>0
  LOOP
    events := events||accounting.fifo_registration_layer_destinations(org,original.posting_date,original.id,
      scope.account,scope.warehouse,scope.sku,'fifo',p.calculation->'source_apportionment');
  END LOOP;

  -- The original registration's verified aggregate must describe the same
  -- destinations as these individual source portions.
  IF EXISTS (
    WITH portions AS (
      SELECT item->'identity' AS identity,item->>'account' AS account,item->'dimensions' AS dims,
             sum((item->>'delta_byn')::numeric) AS amount
      FROM jsonb_array_elements(events) d(item) WHERE item->>'kind'='entry'
      GROUP BY 1,2,3 HAVING sum((item->>'delta_byn')::numeric)<>0
    ), registered AS (
      SELECT item->'identity' AS identity,item->>'account' AS account,item->'dimensions' AS dims,
             sum((item->>'delta_byn')::numeric) AS amount
      FROM jsonb_array_elements(p.calculation->'destinations') d(item) WHERE item->>'kind'='entry'
      GROUP BY 1,2,3 HAVING sum((item->>'delta_byn')::numeric)<>0
    )
    (SELECT * FROM portions EXCEPT ALL SELECT * FROM registered)
    UNION ALL
    (SELECT * FROM registered EXCEPT ALL SELECT * FROM portions)
  ) THEN RAISE EXCEPTION 'Mixed reversal ordinary portions do not match their registered destinations'; END IF;

  FOR event IN SELECT item FROM jsonb_array_elements(events) d(item)
    WHERE item->>'kind'='entry' AND (item->>'delta_byn')::numeric<>0
  LOOP
    delta := (event->>'delta_byn')::numeric;
    IF delta<=0 THEN RAISE EXCEPTION 'Ordinary FIFO issue lacks a positive verified share'; END IF;
    restored := accounting.fifo_reversal_return_shares(org,original.id,
      (event->>'shipment_credit_line_id')::integer,cutoff,before_entry,event);
    SELECT coalesce(sum((item->>'credit_byn')::numeric),0) INTO returned_amount
    FROM jsonb_array_elements(restored) d(item);
    IF returned_amount>delta THEN RAISE EXCEPTION 'Ordinary FIFO returns exceed the original sale share'; END IF;
    FOR returned IN SELECT value FROM jsonb_array_elements(restored) LOOP
      SELECT * INTO STRICT returned_stock FROM accounting.line
        WHERE id=(returned->>'source_line_id')::integer AND entry_id=(returned->>'source_entry_id')::integer;
      result := result||jsonb_build_object(
        'kind','inventory','account',returned_stock.account_code,'dimensions',returned_stock.dimensions,
        'source_entry_id',returned_stock.entry_id,'source_line_id',returned_stock.id,
        'acquisition_entry_id',event->'source_entry_id','acquisition_line_id',event->'source_line_id',
        'side','credit','amount_byn',(returned->>'credit_byn')::numeric(20,2)::text);
    END LOOP;
    IF returned_amount=delta THEN CONTINUE; END IF;
    SELECT l.* INTO STRICT destination FROM accounting.line l
      JOIN accounting.entry e ON e.id=l.entry_id AND e.organization_id=org
      WHERE e.id=(event->>'identity')::integer AND l.side='debit' AND l.category='expense'
        AND l.account_code=event->>'account' AND l.dimensions::jsonb=event->'dimensions'
        AND (event->>'shipment_credit_line_id' IS NULL OR l.id=(SELECT max(preceding.id)
          FROM accounting.line preceding WHERE preceding.entry_id=l.entry_id
            AND preceding.id<(event->>'shipment_credit_line_id')::integer));
    result := result||jsonb_build_object(
      'kind','sold','account',destination.account_code,'dimensions',destination.dimensions,
      'source_entry_id',destination.entry_id,'source_line_id',destination.id,
      'acquisition_entry_id',event->'source_entry_id','acquisition_line_id',event->'source_line_id',
      'shipment_credit_line_id',event->'shipment_credit_line_id',
      'side','credit','amount_byn',(delta-returned_amount)::numeric(20,2)::text);
  END LOOP;
  RETURN result;
END
$ordinary$;
