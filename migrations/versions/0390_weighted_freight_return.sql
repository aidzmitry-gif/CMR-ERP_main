CREATE FUNCTION accounting.weighted_freight_return_sources(
  org integer, shipment_id integer, line_source text, inventory_code text,
  inventory_dimensions jsonb, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql AS $sources$
DECLARE saved jsonb; expense record; evidence jsonb; replay jsonb; parts jsonb; result jsonb := '[]';
        issue_qty numeric; booked numeric; delta numeric; valid boolean; slice_count integer; slice_qty numeric;
        site text := inventory_dimensions->>'warehouse'; product text := inventory_dimensions->>'sku';
BEGIN
  SELECT snapshot::jsonb INTO STRICT saved FROM accounting.shipment_accounting_receipt
   WHERE id=shipment_id AND organization_id=org;
  FOR expense IN
    SELECT p.id AS package_id,p.late_entry_id,e.posting_date,p.calculation::jsonb AS calculation
    FROM accounting.late_pool_package p
    JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=org
    WHERE p.organization_id=org AND e.posting_date<=cutoff AND (before_entry IS NULL OR e.id<before_entry)
      AND EXISTS (
        SELECT 1 FROM jsonb_array_elements(p.calculation::jsonb->'destinations') d(value)
        WHERE d.value->>'kind'='weighted_shipment' AND d.value->'identity'=to_jsonb(shipment_id)
          AND (d.value->>'delta_byn')::numeric<>0
      ) AND EXISTS (
        SELECT 1 FROM jsonb_array_elements(p.calculation::jsonb->'source_apportionment') s(value)
        JOIN accounting.line l ON l.id=(s.value->>'source_line_id')::integer
          AND l.entry_id=(s.value->>'source_entry_id')::integer AND l.account_code=inventory_code
        WHERE (s.value->>'amount_byn')::numeric>0 AND l.dimensions->>'warehouse'=site AND l.dimensions->>'sku'=product
      )
    ORDER BY e.posting_date,e.id
  LOOP
    PERFORM accounting.verify_late_pool_package(expense.package_id);
    replay := accounting.itemized_pool_destinations(org,expense.posting_date,expense.late_entry_id,
        inventory_code,site,product,'weighted_average',expense.calculation->'source_apportionment');
    SELECT coalesce(sum((value->>'delta_byn')::numeric),0)*100 INTO delta FROM jsonb_array_elements(replay)
    WHERE value->>'kind'='weighted_shipment' AND value->'identity'=to_jsonb(shipment_id);
    IF delta=0 THEN CONTINUE; END IF;
    IF EXISTS (
      SELECT 1 FROM accounting.pool_expense_reversal rev
      JOIN accounting.entry e ON e.id=rev.entry_id AND e.organization_id=org
      WHERE rev.organization_id=org AND rev.original_entry_id=expense.late_entry_id
        AND e.posting_date<=cutoff AND (before_entry IS NULL OR e.id<before_entry)
    ) THEN RAISE EXCEPTION 'Weighted freight return after reversal requires a separate valuation'; END IF;
    SELECT groups.evidence INTO STRICT evidence
    FROM accounting.weighted_physical_expense_groups(org,inventory_code,site,product,
          expense.posting_date,expense.late_entry_id) groups
    WHERE groups.evidence->'receipt_id'=to_jsonb(shipment_id);
    SELECT sum((value->>'qty')::numeric),sum((value->>'booked')::numeric) INTO issue_qty,booked
    FROM jsonb_array_elements(evidence->'origins');
    IF booked+delta<0 OR trunc(delta)<>delta THEN
      RAISE EXCEPTION 'Weighted return freight differs from the replayed allocation';
    END IF;
    WITH origins AS (
      SELECT value->'dimensions' AS dimensions,position,(value->>'qty')::numeric AS qty,
        sum((value->>'qty')::numeric) OVER (ORDER BY position) AS issued
      FROM jsonb_array_elements(evidence->'origins') WITH ORDINALITY origin(value,position)
    ), mapped AS (
      SELECT m.value,origin.dimensions,origin.position,origin.qty AS origin_qty,
        (m.value->>'quantity')::numeric AS qty,(m.value->>'cost_byn')::numeric*100 AS original,
        row_number() OVER (PARTITION BY origin.position ORDER BY accounting.financial_canonical(m.value-'cost_byn') COLLATE "C") AS part_no,
        div(booked*origin.issued,issue_qty)-div(booked*(origin.issued-origin.qty),issue_qty) AS old_lot,
        div((booked+delta)*origin.issued,issue_qty)-div((booked+delta)*(origin.issued-origin.qty),issue_qty) AS new_lot
      FROM origins origin
      JOIN jsonb_array_elements(saved->'mapping') m(value)
        ON m.value->>'account'=inventory_code AND m.value->>'lot'=origin.dimensions->>'lot'
      JOIN jsonb_array_elements(saved#>'{act,snapshot,lines}') physical(value)
        ON physical.value->>'source'=m.value->>'line_source'
        AND physical.value->>'warehouse'=site AND physical.value->>'sku_code'=product
    ), boundaries AS (
      SELECT mapped.*,sum(qty) OVER (PARTITION BY position ORDER BY part_no) AS through_qty FROM mapped
    ), shares AS (
      SELECT dimensions AS inventory_dims,value->>'line_source' AS physical_line,part_no,qty,original,
        value->>'expense_account' AS account,value->'expense_dimensions' AS dimensions,
        div(old_lot*through_qty,origin_qty)-div(old_lot*(through_qty-qty),origin_qty) AS before_share,
        div(new_lot*through_qty,origin_qty)-div(new_lot*(through_qty-qty),origin_qty) AS after_share
      FROM boundaries
    ), actual AS (
      SELECT account,dimensions,sum(after_share-before_share) AS cents
      FROM shares GROUP BY account,dimensions
    ), expected AS (
      SELECT value->>'account' AS account,value->'dimensions' AS dimensions,(value->>'delta_byn')::numeric*100 AS cents
      FROM jsonb_array_elements(replay) WHERE value->>'kind'='weighted_shipment'
       AND value->'identity'=to_jsonb(shipment_id)
    ), target AS (
      SELECT account,dimensions,min(part_no) AS first_part,sum(qty) AS quantity,sum(original) AS original,
        sum(after_share-before_share) AS difference
      FROM shares WHERE physical_line=line_source AND inventory_dims=inventory_dimensions
      GROUP BY account,dimensions
    )
    SELECT
      (SELECT bool_and(original=before_share) AND sum(qty)=issue_qty AND sum(original)=booked FROM shares)
      AND NOT EXISTS ((SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
                       UNION ALL (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)),
      CASE WHEN coalesce(bool_or(difference<>0),false) THEN jsonb_agg(jsonb_build_object(
        'account',account,'dimensions',dimensions,'quantity',quantity::text,
        'original_byn',(original/100)::numeric(20,2)::text,'delta_byn',(difference/100)::numeric(20,2)::text
      ) ORDER BY first_part) ELSE NULL END
    INTO valid,parts FROM target;
    IF valid IS NOT TRUE THEN RAISE EXCEPTION 'Weighted return analytical allocation differs from its ledger'; END IF;
    IF parts IS NOT NULL THEN
      SELECT count(*),sum((slice.value->>'qty')::numeric) INTO slice_count,slice_qty
      FROM jsonb_array_elements(saved#>'{act,snapshot,lines}') physical(value)
      CROSS JOIN LATERAL jsonb_array_elements(physical.value->'origin_slices') slice(value)
      JOIN wms.receipt_line incoming ON incoming.id=(slice.value->>'receipt_line_id')::integer
        AND incoming.batch_ref=inventory_dimensions->>'lot'
      WHERE physical.value->>'source'=line_source AND physical.value->>'warehouse'=site
        AND physical.value->>'sku_code'=product;
      IF slice_count<>1 OR slice_qty IS DISTINCT FROM (
        SELECT sum((part.value->>'quantity')::numeric) FROM jsonb_array_elements(parts) part(value)
      ) THEN RAISE EXCEPTION 'Weighted freight return requires an exact physical acquisition slice'; END IF;
      result := result||jsonb_build_object('expense_entry_id',expense.late_entry_id,
                                          'posting_date',expense.posting_date::text,'parts',parts);
    END IF;
  END LOOP;
  RETURN result;
END
$sources$;
