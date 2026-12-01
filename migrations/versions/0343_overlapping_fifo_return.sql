CREATE FUNCTION accounting.compensated_split_return_history(
  org integer, return_key integer, quality_key integer, correction_key integer
) RETURNS jsonb LANGUAGE plpgsql AS $history$
DECLARE recorded accounting.shipment_return_accounting_receipt;
        corrected_on date; package_key integer; posted_groups jsonb; share jsonb; adjusted_groups jsonb;
BEGIN
  SELECT * INTO STRICT recorded FROM accounting.shipment_return_accounting_receipt
    WHERE id=return_key AND organization_id=org;
  SELECT p.id,e.posting_date INTO STRICT package_key,corrected_on
    FROM accounting.pool_expense_reversal rev
    JOIN accounting.entry e ON e.id=rev.entry_id AND e.organization_id=rev.organization_id
    JOIN accounting.late_pool_package p ON p.organization_id=rev.organization_id AND p.late_entry_id=rev.original_entry_id
    WHERE rev.organization_id=org AND rev.entry_id=correction_key AND rev.basis->>'method'='signed_fifo';
  SELECT item->'groups' INTO STRICT posted_groups FROM jsonb_array_elements(recorded.snapshot::jsonb->'split_cogs') item
    WHERE (item->>'quality_line_id')::integer=quality_key;
  IF recorded.anchor_entry_id>correction_key AND recorded.posting_date>=corrected_on THEN
    RETURN posted_groups;
  END IF;
  IF recorded.anchor_entry_id>=correction_key OR recorded.posting_date>corrected_on THEN
    RAISE EXCEPTION 'FIFO return and expense reversal are out of sequence';
  END IF;
  share := accounting.split_return_expense_share(org,package_key,return_key,quality_key);
  SELECT jsonb_agg(g.item||jsonb_build_object('adjusted_byn',(
          (g.item->>'adjusted_byn')::numeric-(delta.item->>'amount_byn')::numeric)::numeric(20,2)::text)
        ORDER BY g.ord) INTO adjusted_groups
  FROM jsonb_array_elements(posted_groups) WITH ORDINALITY g(item,ord)
  JOIN jsonb_array_elements(share->'groups') WITH ORDINALITY delta(item,ord)
    ON delta.ord=g.ord AND (delta.item->'account',delta.item->'dimensions')=(g.item->'account',g.item->'dimensions');
  IF adjusted_groups IS NULL OR jsonb_array_length(adjusted_groups)<>jsonb_array_length(posted_groups) THEN
    RAISE EXCEPTION 'Compensated FIFO return history lacks its exact expense groups';
  END IF;
  RETURN adjusted_groups;
END
$history$;

CREATE OR REPLACE FUNCTION accounting.split_return_groups_after_reversal(
  org integer, shipment_key integer, line_source text, inventory_code text,
  inventory_dimensions jsonb, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql AS $after$
DECLARE relevant_count integer; correction_count integer; correction integer; corrected_on date;
        omitted_package integer; latest_posting date; latest_entry integer; signed boolean; source_groups jsonb;
BEGIN
  WITH affecting_packages AS (
    SELECT DISTINCT p.id,e.id AS expense_entry,e.posting_date AS expense_date,
      r.id AS correction_entry,r.posting_date AS correction_date,rev.basis->>'method' AS method
    FROM accounting.late_pool_package p
    JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=p.organization_id
    CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'pools') pool(item)
    CROSS JOIN LATERAL jsonb_array_elements(pool.item->'movements') move(item)
    LEFT JOIN accounting.pool_expense_reversal rev ON rev.organization_id=org AND rev.original_entry_id=e.id
    LEFT JOIN accounting.entry r ON r.id=rev.entry_id AND r.organization_id=org
      AND r.posting_date<=cutoff AND r.id<before_entry
    WHERE p.organization_id=org AND e.posting_date<=cutoff AND e.id<before_entry
      AND move.item->>'kind'='shipment_split' AND (move.item->>'receipt_id')::integer=shipment_key
      AND jsonb_array_length(coalesce(move.item->'destinations','[]'::jsonb))>0
      AND move.item#>>'{baseline,layers,0,inventory_account}'=inventory_code
      AND move.item#>'{baseline,layers,0,inventory_dimensions}'=inventory_dimensions
  )
  SELECT count(*),count(correction_entry),max(correction_entry),max(correction_date),
         max(id) FILTER (WHERE correction_entry IS NOT NULL),max(expense_date),max(expense_entry),
         bool_and(method='signed_fifo') FILTER (WHERE correction_entry IS NOT NULL)
    INTO relevant_count,correction_count,correction,corrected_on,omitted_package,latest_posting,latest_entry,signed
    FROM affecting_packages;
  IF correction IS NULL THEN RETURN NULL; END IF;
  IF relevant_count NOT IN (1,2) OR correction_count<>1 OR signed IS DISTINCT FROM true
     OR latest_entry>=correction OR latest_posting>corrected_on THEN
    RAISE EXCEPTION 'FIFO split return after overlapping expense corrections requires a separate valuation review';
  END IF;

  PERFORM accounting.verify_pool_expense_reversal(correction);
  IF relevant_count=2 THEN
    -- Only the counterfactual kernel is used. It skips this expense and does
    -- not visit the after-reversal dispatcher again.
    source_groups := accounting.shipment_return_split_groups(org,shipment_key,line_source,inventory_code,
      inventory_dimensions,corrected_on,correction,omitted_package);
    IF source_groups IS NULL THEN
      RAISE EXCEPTION 'The active FIFO expense lacks a verified return basis after reversal';
    END IF;
    RETURN source_groups||jsonb_build_object('reversal_entry_id',correction,'overlapping_reversal',true);
  END IF;

  source_groups := accounting.shipment_return_split_groups(
    org,shipment_key,line_source,inventory_code,inventory_dimensions,corrected_on,correction,NULL::integer);
  IF source_groups IS NULL THEN RETURN 'null'::jsonb; END IF;
  RETURN source_groups||jsonb_build_object('reversal_entry_id',correction,'groups',(
    SELECT jsonb_agg(g.item||jsonb_build_object('adjusted_cents',g.item->'original_cents') ORDER BY g.ordinal)
    FROM jsonb_array_elements(source_groups->'groups') WITH ORDINALITY g(item,ordinal)
  ));
END
$after$;
