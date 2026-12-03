CREATE FUNCTION accounting.validate_weighted_shipment_costs(receipt_id integer) RETURNS void
LANGUAGE plpgsql AS $verify$
DECLARE
  r accounting.shipment_accounting_receipt;
  policy accounting.policy;
  pool record;
  bucket record;
  cost_row record;
  cost jsonb;
  layer jsonb;
  proof jsonb;
  posting_day date;
  pool_quantity numeric;
  pool_value numeric;
  selected_quantity numeric;
  selected_value numeric;
  issue_quantity numeric;
  issue_cents numeric;
  lot_cents numeric;
  cumulative numeric;
  assigned numeric;
  target numeric;
  cost_count integer;
  bucket_count integer;
BEGIN
  SELECT * INTO STRICT r
    FROM accounting.shipment_accounting_receipt
    WHERE id=receipt_id;
  posting_day := (r.command->>'posting_date')::date;

  IF r.command->>'recognition' IS DISTINCT FROM 'sale_on_shipment'
     OR r.command->>'cost_allocation' IS DISTINCT FROM 'cumulative_floor_last'
     OR r.command->>'vat_rounding' IS DISTINCT FROM 'frozen_invoice_cumulative_gross_v1'
     OR r.command->>'policy_id' IS NULL
     OR jsonb_typeof(r.snapshot::jsonb->'costs') IS DISTINCT FROM 'array'
     OR jsonb_typeof(r.snapshot::jsonb->'mapping') IS DISTINCT FROM 'array'
     OR jsonb_typeof(r.command::jsonb->'allocations') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'Weighted shipment requires a frozen invoice and complete cost evidence';
  END IF;

  SELECT * INTO policy
    FROM accounting.policy
    WHERE organization_id=r.organization_id AND effective_from<=posting_day
    ORDER BY effective_from DESC LIMIT 1;
  IF policy.id IS NULL OR policy.id<>(r.command->>'policy_id')::integer
     OR policy.inventory_method IS DISTINCT FROM 'weighted_average' THEN
    RAISE EXCEPTION 'Weighted shipment policy is not applicable';
  END IF;

  IF EXISTS (
    (SELECT value-'cost_byn' FROM jsonb_array_elements(r.snapshot::jsonb->'mapping')
      EXCEPT ALL SELECT value FROM jsonb_array_elements(r.command::jsonb->'allocations'))
    UNION ALL
    (SELECT value FROM jsonb_array_elements(r.command::jsonb->'allocations')
      EXCEPT ALL SELECT value-'cost_byn' FROM jsonb_array_elements(r.snapshot::jsonb->'mapping'))
  ) THEN
    RAISE EXCEPTION 'Weighted shipment mapping differs from approved allocation inputs';
  END IF;

  FOR cost_row IN
    SELECT value AS allocation
    FROM jsonb_array_elements(r.snapshot::jsonb->'mapping')
  LOOP
    IF cost_row.allocation->>'expense_account' !~ '^90[.]4([.]|$)' THEN
      RAISE EXCEPTION 'Weighted shipment allocation requires an expense account under 90.4';
    END IF;
    PERFORM accounting.shipment_account_contract(
      r.organization_id,
      cost_row.allocation->>'expense_account',
      posting_day,
      cost_row.allocation->'expense_dimensions',
      'expense',
      false
    );
  END LOOP;

  SELECT count(*) INTO cost_count
    FROM jsonb_array_elements(r.snapshot::jsonb->'costs');
  SELECT count(*) INTO bucket_count
    FROM (
      SELECT DISTINCT m.value->>'account',m.value->>'lot',p.warehouse,p.sku_code
      FROM jsonb_array_elements(r.snapshot::jsonb->'mapping') m(value)
      JOIN wms.physical_shipment_line p ON p.source=m.value->>'line_source'
      JOIN wms.physical_shipment_act a ON a.id=p.act_id
      WHERE a.organization_id=r.organization_id
        AND 'wms:physical-shipment:'||a.organization_id||':'||a.source_key=r.source
    ) buckets;
  IF cost_count=0 OR cost_count<>bucket_count THEN
    RAISE EXCEPTION 'Weighted shipment cost evidence must cover every physical lot once';
  END IF;

  FOR pool IN
    SELECT m.value->>'account' AS account,
           p.warehouse,
           p.sku_code,
           sum((m.value->>'quantity')::numeric) AS issue_quantity
    FROM jsonb_array_elements(r.snapshot::jsonb->'mapping') m(value)
    JOIN wms.physical_shipment_line p ON p.source=m.value->>'line_source'
    JOIN wms.physical_shipment_act a ON a.id=p.act_id
    WHERE a.organization_id=r.organization_id
      AND 'wms:physical-shipment:'||a.organization_id||':'||a.source_key=r.source
    GROUP BY m.value->>'account',p.warehouse,p.sku_code
    ORDER BY m.value->>'account',p.warehouse,p.sku_code
  LOOP
    IF pool.account !~ '^41([.]|$)' OR nullif(pool.warehouse,'') IS NULL
       OR nullif(pool.sku_code,'') IS NULL OR pool.issue_quantity<=0 THEN
      RAISE EXCEPTION 'Weighted shipment pool identity or quantity is invalid';
    END IF;

    IF EXISTS (
      SELECT 1
      FROM accounting.line l
      JOIN accounting.entry e ON e.id=l.entry_id
      WHERE e.organization_id=r.organization_id
        AND e.id<r.anchor_entry_id
        AND l.account_code=pool.account
        AND l.dimensions->>'sku'=pool.sku_code
        AND (nullif(l.dimensions->>'warehouse','') IS NULL
             OR nullif(l.dimensions->>'lot','') IS NULL)
    ) THEN
      RAISE EXCEPTION 'Weighted shipment pool has unresolved inventory dimensions';
    END IF;

    IF EXISTS (
      SELECT 1
      FROM accounting.line l
      JOIN accounting.entry e ON e.id=l.entry_id
      WHERE e.organization_id=r.organization_id
        AND e.id<r.anchor_entry_id
        AND l.account_code=pool.account
        AND l.dimensions->>'warehouse'=pool.warehouse
        AND l.dimensions->>'sku'=pool.sku_code
        AND e.posting_date>posting_day
    ) THEN
      RAISE EXCEPTION 'Weighted shipment has later inventory movements in its pool';
    END IF;

    IF EXISTS (
      SELECT 1
      FROM accounting.line l
      JOIN accounting.entry e ON e.id=l.entry_id
      WHERE e.organization_id=r.organization_id
        AND e.id<r.anchor_entry_id
        AND e.posting_date<=posting_day
        AND l.account_code=pool.account
        AND l.dimensions->>'warehouse'=pool.warehouse
        AND l.dimensions->>'sku'=pool.sku_code
        AND (e.operation IS DISTINCT FROM 'inventory_purchase'
             OR l.side IS DISTINCT FROM 'debit'
             OR l.category IS DISTINCT FROM 'asset'
             OR l.cash
             OR l.currency IS DISTINCT FROM 'BYN'
             OR l.amount<=0
             OR l.quantity IS NULL OR l.quantity<=0)
         AND NOT (
           e.operation='customer_return' AND e.source_version=1 AND e.correction_of IS NULL
           AND l.side='debit' AND l.category='asset' AND NOT l.cash AND l.currency='BYN'
           AND l.amount>0 AND l.quantity>0
           AND EXISTS (
             SELECT 1
             FROM accounting.shipment_return_accounting_line returned
             JOIN accounting.shipment_return_accounting_receipt receipt ON receipt.id=returned.receipt_id
             JOIN accounting.entry anchor ON anchor.id=receipt.anchor_entry_id
               AND anchor.organization_id=receipt.organization_id AND anchor.source=receipt.source
               AND anchor.operation='customer_return' AND anchor.posting_date=receipt.posting_date
             JOIN accounting.source_control control ON control.organization_id=receipt.organization_id
               AND control.source=receipt.source AND control.version=1 AND control.entry_id=anchor.id
             CROSS JOIN LATERAL jsonb_array_elements(receipt.snapshot::jsonb->'pages')
               WITH ORDINALITY AS page(value, position)
             WHERE receipt.organization_id=r.organization_id AND receipt.posting_date=e.posting_date
               AND receipt.anchor_entry_id<=e.id AND (page.value->>'entry_id')::integer=e.id
               AND page.value->>'digest'=e.digest
               AND e.source=CASE WHEN page.position=1 THEN receipt.source
                                 ELSE receipt.source||':part:'||page.position END
               AND returned.accounting_entry_id=e.id AND returned.accounting_line_id=l.id
               AND returned.quantity=l.quantity AND returned.restored_cost_byn=l.amount
               AND returned.restored_cost_byn=returned.original_cogs_byn+returned.late_cogs_byn
               AND returned.warehouse=pool.warehouse AND returned.sku_code=pool.sku_code
               AND l.dimensions->>'lot'=returned.internal_lot_id
               AND l.dimensions->>'return_quality_line_id'=returned.quality_line_id::text
           )
         )
        AND NOT (
          e.operation='inventory_sale'
          AND l.side='credit' AND l.category='asset' AND NOT l.cash AND l.currency='BYN'
          AND l.amount>0 AND l.quantity>0
          AND EXISTS (
            SELECT 1
            FROM accounting.shipment_accounting_receipt previous
            JOIN accounting.source_control control ON control.organization_id=previous.organization_id
              AND control.source=previous.source AND control.version=1
              AND control.entry_id=previous.anchor_entry_id
            CROSS JOIN LATERAL jsonb_array_elements(previous.snapshot::jsonb->'costs') c(value)
            CROSS JOIN LATERAL jsonb_array_elements(previous.snapshot::jsonb->'pages') page(value)
            CROSS JOIN LATERAL jsonb_array_elements(page.value->'posting'->'lines') posted_line(value)
            WHERE previous.organization_id=r.organization_id
              AND previous.anchor_entry_id<r.anchor_entry_id
              AND (e.source=previous.source OR starts_with(e.source,previous.source||':part:'))
              AND (page.value->>'entry_id')::integer=e.id
              AND page.value->>'digest'=e.digest
              AND posted_line.value->>'account'=l.account_code
              AND posted_line.value->>'side'=l.side
              AND (posted_line.value->>'amount')::numeric IS NOT DISTINCT FROM l.amount
              AND (posted_line.value->>'quantity')::numeric IS NOT DISTINCT FROM l.quantity
              AND posted_line.value->'dimensions' IS NOT DISTINCT FROM l.dimensions::jsonb
              AND c.value->>'method'='weighted_average'
              AND c.value->>'account'=l.account_code
              AND c.value->'inventory_dimensions'=l.dimensions::jsonb
              AND (c.value->>'issue_cost_byn')::numeric>0
              AND (c.value->>'issue_quantity')::numeric>0
              AND (c.value->>'issue_cost_byn')::numeric=(
                SELECT coalesce(sum(history_line.amount),0)
                FROM accounting.line history_line
                JOIN accounting.entry history_entry ON history_entry.id=history_line.entry_id
                WHERE history_entry.organization_id=previous.organization_id
                  AND (history_entry.source=previous.source
                    OR starts_with(history_entry.source,previous.source||':part:'))
                  AND history_line.account_code=c.value->>'account'
                  AND history_line.side='credit'
                  AND history_line.dimensions::jsonb=c.value->'inventory_dimensions'
              )
              AND (c.value->>'issue_quantity')::numeric=(
                SELECT coalesce(sum(history_line.quantity),0)
                FROM accounting.line history_line
                JOIN accounting.entry history_entry ON history_entry.id=history_line.entry_id
                WHERE history_entry.organization_id=previous.organization_id
                  AND (history_entry.source=previous.source
                    OR starts_with(history_entry.source,previous.source||':part:'))
                  AND history_line.account_code=c.value->>'account'
                  AND history_line.side='credit'
                  AND history_line.dimensions::jsonb=c.value->'inventory_dimensions'
              )
          )
        )
    ) THEN
      RAISE EXCEPTION 'Weighted shipment pool contains unsupported historical movements';
    END IF;

    IF EXISTS (
      SELECT 1
      FROM accounting.inventory_zero_value_disposal_receipt z
      CROSS JOIN LATERAL jsonb_array_elements(coalesce(z.command::jsonb->'inventory_layers','[]'::jsonb)) s(value)
      WHERE z.organization_id=r.organization_id
        AND z.registration_token<r.anchor_entry_id
        AND s.value->>'inventory_account'=pool.account
        AND s.value->'inventory_dimensions'->>'warehouse'=pool.warehouse
        AND s.value->'inventory_dimensions'->>'sku'=pool.sku_code
    ) THEN
      RAISE EXCEPTION 'Weighted shipment pool contains an unsupported zero-value disposal';
    END IF;

    IF EXISTS (
      SELECT 1
      FROM accounting.wms_shipment_quantity_history(r.organization_id,pool.account) q
      WHERE q.entry_id<r.anchor_entry_id
        AND q.posting_date<=posting_day
        AND q.dimensions->>'warehouse'=pool.warehouse
        AND q.dimensions->>'sku'=pool.sku_code
    ) THEN
      RAISE EXCEPTION 'Weighted shipment pool contains an unsupported quantity-only shipment';
    END IF;

    SELECT coalesce(sum(l.quantity*CASE WHEN l.side='debit' THEN 1 ELSE -1 END),0),
           coalesce(sum(l.amount*CASE WHEN l.side='debit' THEN 1 ELSE -1 END),0)
      INTO pool_quantity,pool_value
    FROM accounting.line l
    JOIN accounting.entry e ON e.id=l.entry_id
    WHERE e.organization_id=r.organization_id
      AND e.id<r.anchor_entry_id AND e.posting_date<=posting_day
      AND l.account_code=pool.account
      AND l.dimensions->>'warehouse'=pool.warehouse
      AND l.dimensions->>'sku'=pool.sku_code
      AND l.category='asset' AND NOT l.cash AND l.currency='BYN'
      AND l.quantity IS NOT NULL;
    IF pool_quantity<=0 OR pool_value<0 OR pool.issue_quantity>pool_quantity THEN
      RAISE EXCEPTION 'Weighted shipment pool has an invalid signed monetary balance';
    END IF;
    issue_cents := accounting.round_itemized_cost(pool_value*100,pool.issue_quantity,pool_quantity);
    IF issue_cents<=0 THEN
      RAISE EXCEPTION 'Weighted shipment does not have a positive independently verifiable cost';
    END IF;

    FOR bucket IN
      SELECT m.value->>'account' AS account,
             m.value->>'lot' AS lot,
             p.warehouse,
             p.sku_code,
             sum((m.value->>'quantity')::numeric) AS quantity,
             sum((m.value->>'cost_byn')::numeric) AS mapped_cost
      FROM jsonb_array_elements(r.snapshot::jsonb->'mapping') m(value)
      JOIN wms.physical_shipment_line p ON p.source=m.value->>'line_source'
      JOIN wms.physical_shipment_act a ON a.id=p.act_id
      WHERE a.organization_id=r.organization_id
        AND 'wms:physical-shipment:'||a.organization_id||':'||a.source_key=r.source
        AND m.value->>'account'=pool.account
        AND p.warehouse=pool.warehouse AND p.sku_code=pool.sku_code
      GROUP BY m.value->>'account',m.value->>'lot',p.warehouse,p.sku_code
      ORDER BY m.value->>'lot'
    LOOP
      IF nullif(bucket.lot,'') IS NULL OR bucket.quantity<=0 THEN
        RAISE EXCEPTION 'Weighted shipment lot identity or quantity is invalid';
      END IF;
      SELECT count(*) INTO cost_count
      FROM jsonb_array_elements(r.snapshot::jsonb->'costs') c(value)
      WHERE c.value->>'account'=bucket.account
        AND c.value->'inventory_dimensions'->>'warehouse'=bucket.warehouse
        AND c.value->'inventory_dimensions'->>'sku'=bucket.sku_code
        AND c.value->'inventory_dimensions'->>'lot'=bucket.lot;
      IF cost_count<>1 THEN
        RAISE EXCEPTION 'Weighted shipment lot must have exactly one cost record';
      END IF;
      SELECT c.value INTO STRICT cost
      FROM jsonb_array_elements(r.snapshot::jsonb->'costs') c(value)
      WHERE c.value->>'account'=bucket.account
        AND c.value->'inventory_dimensions'->>'warehouse'=bucket.warehouse
        AND c.value->'inventory_dimensions'->>'sku'=bucket.sku_code
        AND c.value->'inventory_dimensions'->>'lot'=bucket.lot;

      IF cost->>'method' IS DISTINCT FROM 'weighted_average'
         OR cost->>'account' IS DISTINCT FROM bucket.account
         OR (cost->>'policy_id')::integer IS DISTINCT FROM policy.id
         OR (cost->>'issue_quantity')::numeric IS DISTINCT FROM bucket.quantity
         OR (cost->>'book_quantity')::numeric IS DISTINCT FROM pool_quantity
         OR (cost->>'book_value_byn')::numeric IS DISTINCT FROM pool_value THEN
        RAISE EXCEPTION 'Weighted shipment lot cost evidence differs from its accounting pool';
      END IF;
      IF jsonb_typeof(cost->'dimensions') IS DISTINCT FROM 'object'
         OR cost->'dimensions' IS DISTINCT FROM cost->'inventory_dimensions'
         OR cost->'inventory_dimensions'->>'warehouse' IS DISTINCT FROM bucket.warehouse
         OR cost->'inventory_dimensions'->>'sku' IS DISTINCT FROM bucket.sku_code
         OR cost->'inventory_dimensions'->>'lot' IS DISTINCT FROM bucket.lot THEN
        RAISE EXCEPTION 'Weighted shipment inventory dimensions differ from the physical lot';
      END IF;
      IF jsonb_typeof(cost->'inventory_layers') IS DISTINCT FROM 'array'
         OR jsonb_array_length(cost->'inventory_layers')<>1
         OR jsonb_typeof(cost->'warehouse_sources') IS DISTINCT FROM 'array'
         OR jsonb_typeof(cost->'acquisition') IS DISTINCT FROM 'object'
         OR nullif(cost->>'basis_digest','') IS NULL THEN
        RAISE EXCEPTION 'Weighted shipment lot lacks verified source evidence';
      END IF;
      layer := cost->'inventory_layers'->0;
      IF (layer->>'quantity')::numeric IS DISTINCT FROM bucket.quantity
         OR (layer->>'amount_byn')::numeric IS DISTINCT FROM (cost->>'issue_cost_byn')::numeric
         OR layer->'dimensions' IS DISTINCT FROM cost->'inventory_dimensions'
         OR layer->>'lot' IS DISTINCT FROM bucket.lot
         OR (layer->>'source_entry_id')::integer IS NULL
         OR (layer->>'source_line_id')::integer IS NULL THEN
        RAISE EXCEPTION 'Weighted shipment selected origin differs from the physical lot';
      END IF;

      IF cost#>>'{acquisition,kind}'='customer_return' THEN
        proof := accounting.read_monetary_return_fifo_source(
          r.organization_id,
          (cost#>>'{acquisition,admission_line_id}')::integer,
          posting_day,
          r.anchor_entry_id
        );
        IF proof IS NULL
           OR proof->>'account_code' IS DISTINCT FROM bucket.account
           OR proof->'inventory_dimensions' IS DISTINCT FROM cost->'inventory_dimensions'
           OR proof->>'entry_id' IS DISTINCT FROM layer->>'source_entry_id'
           OR proof->>'line_id' IS DISTINCT FROM layer->>'source_line_id'
           OR proof->>'admission_id' IS DISTINCT FROM cost#>>'{acquisition,admission_id}'
           OR proof->>'quality_line_id' IS DISTINCT FROM cost#>>'{acquisition,quality_line_id}'
           OR proof->>'accounting_receipt_id' IS DISTINCT FROM cost#>>'{acquisition,accounting_receipt_id}'
           OR proof->>'line_id' IS DISTINCT FROM cost#>>'{acquisition,accounting_line_id}'
           OR bucket.quantity>(proof->>'quantity')::numeric
           OR NOT EXISTS (
             SELECT 1 FROM accounting.quantity_return_act_slices(
               r.organization_id, (r.snapshot::jsonb#>>'{act,act_id}')::integer, proof
             ) s
             HAVING bool_and(s.exact_origin IS TRUE) AND sum(s.quantity)=bucket.quantity
           ) THEN
          RAISE EXCEPTION 'Weighted shipment return origin is not independently verified';
        END IF;
      ELSE
        proof := accounting.wms_shipment_quantity_origin(
          r.organization_id,
          (r.snapshot::jsonb#>>'{act,act_id}')::integer,
          (layer->>'source_entry_id')::integer,
          (layer->>'source_line_id')::integer,
          bucket.quantity
        );
        IF proof IS NULL
           OR proof->>'account' IS DISTINCT FROM bucket.account
           OR proof->'inventory_dimensions' IS DISTINCT FROM cost->'inventory_dimensions'
           OR (proof->>'quantity')::numeric IS DISTINCT FROM bucket.quantity
           OR cost#>>'{acquisition,receipt_id}' IS DISTINCT FROM proof->>'procurement_receipt_id'
           OR cost#>>'{acquisition,version}' IS DISTINCT FROM proof->>'procurement_version'
           OR cost#>>'{acquisition,line_number}' IS NULL
           OR NOT EXISTS (
             SELECT 1
             FROM jsonb_array_elements(r.snapshot::jsonb#>'{act,snapshot,lines}') physical(value)
             CROSS JOIN LATERAL jsonb_array_elements(coalesce(physical.value->'origin_slices','[]'::jsonb)) s(value)
             JOIN wms.receipt_line rl ON rl.id=(s.value->>'receipt_line_id')::integer
             JOIN wms.primary_receipt_binding b ON b.organization_id=r.organization_id
               AND b.receipt_id=rl.receipt_id
               AND b.source_receipt_id=(proof->>'procurement_receipt_id')::integer
               AND b.source_version=(proof->>'procurement_version')::integer
             CROSS JOIN LATERAL jsonb_array_elements(b.line_bindings::jsonb) link(value)
             WHERE physical.value->>'source'=(cost->'warehouse_sources'->0->>'line_source')
               AND rl.batch_ref=bucket.lot AND rl.sku_code=bucket.sku_code
               AND (link.value->>'receipt_line_id')::integer=rl.id
               AND (link.value->>'position')::integer=(cost#>>'{acquisition,line_number}')::integer
               AND link.value->>'source_line'='procurement:receipt:'||b.source_receipt_id||':'||
                   b.source_version||':'||(link.value->>'position')
           ) THEN
          RAISE EXCEPTION 'Weighted shipment purchase origin is not independently verified';
        END IF;
      END IF;

      IF bucket.quantity > (
        SELECT coalesce(sum(CASE WHEN l.side='debit' THEN l.quantity ELSE -l.quantity END),0)
        FROM accounting.line l
        JOIN accounting.entry e ON e.id=l.entry_id
        WHERE e.organization_id=r.organization_id AND e.id<r.anchor_entry_id AND e.posting_date<=posting_day
          AND l.account_code=bucket.account AND l.dimensions::jsonb=cost->'inventory_dimensions'
      ) THEN
        RAISE EXCEPTION 'Weighted shipment exceeds the book quantity of its physical lot';
      END IF;

      IF EXISTS (
        (SELECT value FROM jsonb_array_elements(cost->'warehouse_sources')
          EXCEPT ALL
         SELECT jsonb_build_object(
                  'line_source',physical.value->>'source',
                  'qty',s.value->>'qty',
                  'receipt_line_id',(s.value->>'receipt_line_id')::integer,
                  'source_movement_id',(s.value->>'source_movement_id')::integer)
         FROM jsonb_array_elements(r.snapshot::jsonb#>'{act,snapshot,lines}') physical(value)
         CROSS JOIN LATERAL jsonb_array_elements(coalesce(physical.value->'origin_slices','[]'::jsonb)) s(value)
         JOIN wms.receipt_line rl ON rl.id=(s.value->>'receipt_line_id')::integer
         WHERE physical.value->>'source' IN (
           SELECT p.source FROM wms.physical_shipment_line p
           WHERE p.act_id=(r.snapshot::jsonb#>>'{act,act_id}')::integer
             AND p.warehouse=bucket.warehouse AND p.sku_code=bucket.sku_code)
           AND rl.batch_ref=bucket.lot AND rl.sku_code=bucket.sku_code)
        UNION ALL
        (SELECT jsonb_build_object(
                  'line_source',physical.value->>'source',
                  'qty',s.value->>'qty',
                  'receipt_line_id',(s.value->>'receipt_line_id')::integer,
                  'source_movement_id',(s.value->>'source_movement_id')::integer)
         FROM jsonb_array_elements(r.snapshot::jsonb#>'{act,snapshot,lines}') physical(value)
         CROSS JOIN LATERAL jsonb_array_elements(coalesce(physical.value->'origin_slices','[]'::jsonb)) s(value)
         JOIN wms.receipt_line rl ON rl.id=(s.value->>'receipt_line_id')::integer
         WHERE physical.value->>'source' IN (
           SELECT p.source FROM wms.physical_shipment_line p
           WHERE p.act_id=(r.snapshot::jsonb#>>'{act,act_id}')::integer
             AND p.warehouse=bucket.warehouse AND p.sku_code=bucket.sku_code)
           AND rl.batch_ref=bucket.lot AND rl.sku_code=bucket.sku_code)
        EXCEPT ALL SELECT value FROM jsonb_array_elements(cost->'warehouse_sources')
      ) THEN
        RAISE EXCEPTION 'Weighted shipment origin slices differ from the accepted WMS act';
      END IF;

      IF EXISTS (
        WITH mapped AS (
          SELECT m.value->>'line_source' AS line_source,
                 sum((m.value->>'quantity')::numeric) AS quantity
          FROM jsonb_array_elements(r.snapshot::jsonb->'mapping') m(value)
          JOIN wms.physical_shipment_line p ON p.source=m.value->>'line_source'
            AND p.act_id=(r.snapshot::jsonb#>>'{act,act_id}')::integer
          WHERE m.value->>'account'=bucket.account AND m.value->>'lot'=bucket.lot
            AND p.warehouse=bucket.warehouse AND p.sku_code=bucket.sku_code
          GROUP BY m.value->>'line_source'
        ), sourced AS (
          SELECT value->>'line_source' AS line_source,
                 sum((value->>'qty')::numeric) AS quantity
          FROM jsonb_array_elements(cost->'warehouse_sources')
          GROUP BY value->>'line_source'
        )
        (SELECT * FROM mapped EXCEPT ALL SELECT * FROM sourced)
        UNION ALL
        (SELECT * FROM sourced EXCEPT ALL SELECT * FROM mapped)
      ) THEN
        RAISE EXCEPTION 'Weighted shipment mapping quantity differs from its physical lot';
      END IF;

      lot_cents := (cost->>'issue_cost_byn')::numeric*100;
      IF lot_cents<=0 OR lot_cents<>trunc(lot_cents)
         OR bucket.mapped_cost IS DISTINCT FROM lot_cents/100 THEN
        RAISE EXCEPTION 'Weighted shipment mapped cost differs from its rounded lot share';
      END IF;
      cumulative:=0;
      assigned:=0;
      FOR cost_row IN
        SELECT m.value AS allocation
        FROM jsonb_array_elements(r.snapshot::jsonb->'mapping') m(value)
        JOIN wms.physical_shipment_line p ON p.source=m.value->>'line_source'
          AND p.act_id=(r.snapshot::jsonb#>>'{act,act_id}')::integer
        WHERE m.value->>'account'=bucket.account AND m.value->>'lot'=bucket.lot
          AND p.warehouse=bucket.warehouse AND p.sku_code=bucket.sku_code
        ORDER BY accounting.financial_canonical(m.value-'cost_byn') COLLATE "C"
      LOOP
        cumulative:=cumulative+(cost_row.allocation->>'quantity')::numeric;
        target:=div(lot_cents*cumulative,bucket.quantity);
        IF (cost_row.allocation->>'cost_byn')::numeric*100 IS DISTINCT FROM target-assigned THEN
          RAISE EXCEPTION 'Weighted shipment cent allocation differs from its deterministic lot split';
        END IF;
        assigned:=target;
      END LOOP;
    END LOOP;

    cumulative:=0;
    assigned:=0;
    FOR cost_row IN
      SELECT c.value AS weighted_cost
      FROM jsonb_array_elements(r.snapshot::jsonb->'costs') c(value)
      CROSS JOIN LATERAL jsonb_array_elements(c.value->'inventory_layers') s(value)
      JOIN accounting.line l ON l.id=(s.value->>'source_line_id')::integer
        AND l.entry_id=(s.value->>'source_entry_id')::integer
      JOIN accounting.entry e ON e.id=l.entry_id
      WHERE c.value->>'account'=pool.account
        AND c.value->'inventory_dimensions'->>'warehouse'=pool.warehouse
        AND c.value->'inventory_dimensions'->>'sku'=pool.sku_code
        AND e.organization_id=r.organization_id
      ORDER BY e.posting_date,e.id,l.id
    LOOP
      cumulative:=cumulative+(cost_row.weighted_cost->>'issue_quantity')::numeric;
      target:=div(issue_cents*cumulative,pool.issue_quantity);
      IF (cost_row.weighted_cost->>'issue_cost_byn')::numeric*100 IS DISTINCT FROM target-assigned THEN
        RAISE EXCEPTION 'Weighted shipment origin shares differ from chronological pool distribution';
      END IF;
      assigned:=target;
    END LOOP;

    SELECT coalesce(sum((c.value->>'issue_quantity')::numeric),0),
           coalesce(sum((c.value->>'issue_cost_byn')::numeric),0)
      INTO selected_quantity,selected_value
    FROM jsonb_array_elements(r.snapshot::jsonb->'costs') c(value)
    WHERE c.value->>'account'=pool.account
      AND c.value->'inventory_dimensions'->>'warehouse'=pool.warehouse
      AND c.value->'inventory_dimensions'->>'sku'=pool.sku_code;
    IF selected_quantity<>pool.issue_quantity OR selected_value*100<>issue_cents
       OR cumulative<>pool.issue_quantity OR assigned<>issue_cents THEN
      RAISE EXCEPTION 'Weighted shipment source shares do not conserve the pool cost';
    END IF;
  END LOOP;

  IF EXISTS (
    WITH wanted AS (
      SELECT account,side,sum(amount) AS amount,sum(quantity) AS quantity,dimensions
      FROM (
        SELECT c.value->>'account' AS account,'credit'::text AS side,
               (c.value->>'issue_cost_byn')::numeric AS amount,
               (c.value->>'issue_quantity')::numeric AS quantity,
               c.value->'inventory_dimensions' AS dimensions
        FROM jsonb_array_elements(r.snapshot::jsonb->'costs') c(value)
        UNION ALL
        SELECT m.value->>'expense_account','debit'::text,
               (m.value->>'cost_byn')::numeric,NULL::numeric,m.value->'expense_dimensions'
        FROM jsonb_array_elements(r.snapshot::jsonb->'mapping') m(value)
      ) portions
      GROUP BY account,side,dimensions
      HAVING sum(amount)>0
    ), actual AS (
      SELECT l.account_code AS account,l.side,sum(l.amount) AS amount,
             sum(l.quantity) AS quantity,l.dimensions::jsonb AS dimensions
      FROM accounting.line l
      JOIN accounting.entry e ON e.id=l.entry_id
      WHERE e.organization_id=r.organization_id
        AND (e.source=r.source OR starts_with(e.source,r.source||':part:'))
        AND l.account_code~'^(41|90[.]4)([.]|$)'
      GROUP BY l.account_code,l.side,l.dimensions::jsonb
    )
    (SELECT * FROM wanted EXCEPT ALL SELECT * FROM actual)
    UNION ALL
    (SELECT * FROM actual EXCEPT ALL SELECT * FROM wanted)
  ) THEN
    RAISE EXCEPTION 'Weighted shipment inventory and expense ledger coverage differs';
  END IF;
END
$verify$;
