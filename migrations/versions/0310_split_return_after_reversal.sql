CREATE FUNCTION accounting.split_return_groups_after_reversal(
  org integer, shipment_key integer, line_source text, inventory_code text,
  inventory_dimensions jsonb, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql AS $after$
DECLARE relevant_count integer; correction integer; corrected_on date; signed boolean; source_groups jsonb;
BEGIN
  WITH affecting_packages AS (
    SELECT DISTINCT p.id,rev.entry_id,r.posting_date,rev.basis->>'method' AS method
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
  SELECT count(*),max(entry_id) FILTER (WHERE posting_date IS NOT NULL),max(posting_date),
         bool_and(method='signed_fifo') FILTER (WHERE posting_date IS NOT NULL)
    INTO relevant_count,correction,corrected_on,signed FROM affecting_packages;
  IF correction IS NULL THEN RETURN NULL; END IF;
  IF relevant_count<>1 OR signed IS DISTINCT FROM true THEN
    RAISE EXCEPTION 'FIFO split return after overlapping expense corrections requires a separate valuation review';
  END IF;

  -- This replay only reads returns before the correction anchor. Their dated
  -- verification therefore never traverses this correction again.
  PERFORM accounting.verify_pool_expense_reversal(correction);
  source_groups := accounting.shipment_return_split_groups(
    org,shipment_key,line_source,inventory_code,inventory_dimensions,corrected_on,correction,NULL::integer);
  -- SQL NULL delegates to the live-expense path. JSON null means this
  -- correction was verified, but it did not affect the given physical row.
  IF source_groups IS NULL THEN RETURN 'null'::jsonb; END IF;
  RETURN source_groups||jsonb_build_object('reversal_entry_id',correction,'groups',(
    SELECT jsonb_agg(g.item||jsonb_build_object('adjusted_cents',g.item->'original_cents') ORDER BY g.ordinal)
    FROM jsonb_array_elements(source_groups->'groups') WITH ORDINALITY g(item,ordinal)
  ));
END
$after$;
