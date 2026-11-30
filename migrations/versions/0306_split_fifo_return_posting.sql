-- Independent FIFO split-return replay and journal guard. A return with a
-- split-cost claim is accepted only when the sealed issue mapping, verified
-- late-pool packages, cumulative return boundaries, and posted lines agree.

CREATE FUNCTION accounting.split_return_group_boundary(groups jsonb, quantity numeric, full_quantity numeric,
                                                        amount_key text)
RETURNS jsonb LANGUAGE plpgsql IMMUTABLE STRICT AS $boundary$
DECLARE item jsonb; total numeric := 0; target numeric; prefix numeric := 0; assigned numeric := 0;
        amount numeric; share numeric; result jsonb := '[]'::jsonb;
BEGIN
  IF amount_key NOT IN ('original_cents','adjusted_cents') OR full_quantity<=0
     OR quantity<0 OR quantity>full_quantity OR jsonb_typeof(groups) IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'Invalid split-return cumulative boundary';
  END IF;
  SELECT coalesce(sum((g->>amount_key)::numeric),0) INTO total FROM jsonb_array_elements(groups) g;
  IF total<0 OR total>='Infinity'::numeric OR trunc(total)<>total THEN
    RAISE EXCEPTION 'Invalid split-return group total';
  END IF;
  IF total=0 THEN
    FOR item IN SELECT value FROM jsonb_array_elements(groups) LOOP
      result := result||jsonb_build_array(jsonb_build_object('account',item->'account',
        'dimensions',item->'dimensions','amount_cents',0));
    END LOOP;
    RETURN result;
  END IF;
  target := accounting.round_itemized_cost(total,quantity,full_quantity);
  FOR item IN SELECT value FROM jsonb_array_elements(groups) LOOP
    amount := (item->>amount_key)::numeric;
    IF amount<0 OR trunc(amount)<>amount THEN
      RAISE EXCEPTION 'Invalid split-return analytical group cents';
    END IF;
    prefix := prefix+amount;
    share := div(target*prefix,total)-assigned;
    assigned := assigned+share;
    result := result||jsonb_build_array(jsonb_build_object('account',item->'account',
      'dimensions',item->'dimensions','amount_cents',share));
  END LOOP;
  RETURN result;
END
$boundary$;

-- Rebuild the full original and adjusted expense groups for one physical
-- shipment row. Mappings retain source order; each verified package's full
-- lot cents are reallocated to physical rows with adjacent cumulative floors.
CREATE FUNCTION accounting.shipment_return_split_groups(
    org integer, shipment_id integer, line_source text, inventory_code text,
    inventory_dimensions jsonb, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql AS $groups$
DECLARE shipment accounting.shipment_accounting_receipt%ROWTYPE;
        cost jsonb; layer jsonb; package_row record; result jsonb; full_quantity numeric;
        issue_cents numeric; valid_replay boolean;
BEGIN
  SELECT * INTO STRICT shipment FROM accounting.shipment_accounting_receipt
    WHERE id=shipment_id AND organization_id=org;
  IF inventory_code IS NULL OR jsonb_typeof(inventory_dimensions) IS DISTINCT FROM 'object'
     OR inventory_dimensions->>'lot' IS NULL OR inventory_dimensions->>'warehouse' IS NULL
     OR inventory_dimensions->>'sku' IS NULL THEN
    RAISE EXCEPTION 'FIFO split return lacks an exact inventory lot';
  END IF;
  SELECT value INTO STRICT cost FROM jsonb_array_elements(shipment.snapshot::jsonb->'costs') value
    WHERE value->>'account'=inventory_code AND value->'inventory_dimensions'=inventory_dimensions;
  IF cost->>'method' IS DISTINCT FROM 'fifo' THEN RETURN NULL; END IF;
  IF jsonb_typeof(cost->'inventory_layers') IS DISTINCT FROM 'array'
     OR jsonb_array_length(cost->'inventory_layers')<>1 THEN
    RAISE EXCEPTION 'FIFO split return lacks one immutable acquisition layer';
  END IF;
  layer := cost->'inventory_layers'->0;
  full_quantity := (cost->>'issue_quantity')::numeric;
  issue_cents := (cost->>'issue_cost_byn')::numeric*100;
  IF full_quantity<=0 OR issue_cents<=0 OR trunc(issue_cents)<>issue_cents
     OR layer->>'source_entry_id' IS NULL OR layer->>'source_line_id' IS NULL
     OR layer->'dimensions' IS DISTINCT FROM inventory_dimensions
     OR (layer->>'quantity')::numeric IS DISTINCT FROM full_quantity
     OR (layer->>'amount_byn')::numeric*100 IS DISTINCT FROM issue_cents THEN
    RAISE EXCEPTION 'FIFO split return acquisition differs from its sealed cost row';
  END IF;

  -- Validate every relevant immutable package before reading its allocation.
  FOR package_row IN
    SELECT DISTINCT p.id,p.late_entry_id
    FROM accounting.late_pool_package p
    JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=p.organization_id
    CROSS JOIN LATERAL jsonb_array_elements(p.calculation::jsonb->'pools') WITH ORDINALITY pool(value,pn)
    CROSS JOIN LATERAL jsonb_array_elements(pool.value->'movements') WITH ORDINALITY move(value,mn)
    WHERE p.organization_id=org AND e.posting_date<=cutoff AND e.id<before_entry
      AND move.value->>'kind'='shipment_split'
      AND (move.value->>'receipt_id')::integer=shipment_id
      AND jsonb_array_length(coalesce(move.value->'destinations','[]'::jsonb))>0
      AND move.value#>>'{baseline,layers,0,inventory_account}'=inventory_code
      AND move.value#>'{baseline,layers,0,inventory_dimensions}'=inventory_dimensions
  LOOP
    IF EXISTS (SELECT 1 FROM accounting.pool_expense_reversal rev
               WHERE rev.organization_id=org AND rev.original_entry_id=package_row.late_entry_id) THEN
      RAISE EXCEPTION 'FIFO split return after a pool reversal requires a separate valuation review';
    END IF;
    PERFORM accounting.verify_late_pool_package(package_row.id);
  END LOOP;

  WITH mapping AS MATERIALIZED (
    SELECT m.value AS item,m.ordinality AS ord,m.value->>'line_source' AS physical_line,
           (m.value->>'quantity')::numeric AS qty,(m.value->>'cost_byn')::numeric*100 AS booked,
           m.value->>'expense_account' AS expense_account,
           coalesce(m.value->'expense_dimensions','{}'::jsonb) AS expense_dimensions
    FROM jsonb_array_elements(shipment.snapshot::jsonb->'mapping') WITH ORDINALITY m(value,ordinality)
    JOIN jsonb_array_elements(shipment.snapshot::jsonb#>'{act,snapshot,lines}') physical
      ON physical->>'source'=m.value->>'line_source'
    WHERE m.value->>'account'=inventory_code AND m.value->>'lot'=inventory_dimensions->>'lot'
      AND physical->>'warehouse'=inventory_dimensions->>'warehouse'
      AND physical->>'sku_code'=inventory_dimensions->>'sku'
  ), mapping_totals AS (
    SELECT coalesce(sum(qty),0) AS quantity,coalesce(sum(booked),0) AS cents FROM mapping
  ), mapping_check AS (
    SELECT bool_and(qty>0 AND booked>=0 AND trunc(booked)=booked
                    AND expense_account ~ '^90[.]4([.]|$)'
                    AND jsonb_typeof(expense_dimensions)='object') AS valid,
           max(ord) AS last_ord FROM mapping
  ), mapping_shares AS (
    SELECT m.*,sum(qty) OVER (ORDER BY ord) AS cumulative,
           sum(qty) OVER () AS total_quantity
    FROM mapping m
  ), booked_check AS (
    SELECT bool_and(booked=div(issue_cents*cumulative,total_quantity)
                               -div(issue_cents*(cumulative-qty),total_quantity)) AS valid
    FROM mapping_shares
  ), moves AS MATERIALIZED (
    SELECT p.id AS package_id,pool.ordinality AS pool_no,move.ordinality AS move_no,
           move.value AS movement,
           (move.value#>>'{baseline,amount_byn}')::numeric*100 AS before_cents,
           (move.value#>>'{prospective,amount_byn}')::numeric*100 AS after_cents,
           (move.value#>>'{baseline,quantity}')::numeric AS move_quantity,
           move.value#>'{baseline,layers,0}' AS before_layer,
           move.value#>'{prospective,layers,0}' AS after_layer
    FROM accounting.late_pool_package p
    JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=p.organization_id
    CROSS JOIN LATERAL jsonb_array_elements(p.calculation::jsonb->'pools') WITH ORDINALITY pool(value,ordinality)
    CROSS JOIN LATERAL jsonb_array_elements(pool.value->'movements') WITH ORDINALITY move(value,ordinality)
    WHERE p.organization_id=org AND e.posting_date<=cutoff AND e.id<before_entry
      AND move.value->>'kind'='shipment_split'
      AND (move.value->>'receipt_id')::integer=shipment_id
      AND jsonb_array_length(coalesce(move.value->'destinations','[]'::jsonb))>0
      AND move.value#>>'{baseline,layers,0,inventory_account}'=inventory_code
      AND move.value#>'{baseline,layers,0,inventory_dimensions}'=inventory_dimensions
  ), move_check AS (
    SELECT bool_and(
      jsonb_typeof(movement#>'{baseline,layers}')='array'
      AND jsonb_array_length(movement#>'{baseline,layers}')=1
      AND jsonb_typeof(movement#>'{prospective,layers}')='array'
      AND jsonb_array_length(movement#>'{prospective,layers}')=1
      AND movement#>>'{baseline,valuation_method}'='fifo'
      AND movement#>>'{prospective,valuation_method}'='fifo'
      AND move_quantity=full_quantity
      AND (movement#>>'{prospective,quantity}')::numeric=full_quantity
      AND before_cents>=0 AND after_cents>=0
      AND trunc(before_cents)=before_cents AND trunc(after_cents)=after_cents
      AND before_layer->>'source_entry_id'=layer->>'source_entry_id'
      AND before_layer->>'source_line_id'=layer->>'source_line_id'
      AND before_layer->>'inventory_account'=inventory_code
      AND before_layer->'inventory_dimensions'=inventory_dimensions
      AND after_layer->>'source_entry_id'=layer->>'source_entry_id'
      AND after_layer->>'source_line_id'=layer->>'source_line_id'
      AND after_layer->>'inventory_account'=inventory_code
      AND after_layer->'inventory_dimensions'=inventory_dimensions
      AND (before_layer->>'quantity')::numeric=full_quantity
      AND (after_layer->>'quantity')::numeric=full_quantity
      AND (before_layer->>'amount_byn')::numeric*100=before_cents
      AND (after_layer->>'amount_byn')::numeric*100=after_cents
    ) AS valid,count(*) AS count FROM moves
  ), movement_shares AS MATERIALIZED (
    SELECT mv.package_id,mv.pool_no,mv.move_no,mv.before_cents,mv.after_cents,
           m.ord,m.physical_line,m.expense_account,m.expense_dimensions,
           div(mv.before_cents*sum(m.qty) OVER (PARTITION BY mv.package_id,mv.pool_no,mv.move_no
                                                  ORDER BY m.ord),full_quantity)
             -div(mv.before_cents*(sum(m.qty) OVER (PARTITION BY mv.package_id,mv.pool_no,mv.move_no
                                                     ORDER BY m.ord)-m.qty),full_quantity) AS old_share,
           div(mv.after_cents*sum(m.qty) OVER (PARTITION BY mv.package_id,mv.pool_no,mv.move_no
                                                 ORDER BY m.ord),full_quantity)
             -div(mv.after_cents*(sum(m.qty) OVER (PARTITION BY mv.package_id,mv.pool_no,mv.move_no
                                                    ORDER BY m.ord)-m.qty),full_quantity) AS new_share
    FROM moves mv CROSS JOIN mapping m
  ), line_deltas AS (
    SELECT expense_account,expense_dimensions,min(ord) AS first_ord,sum(new_share-old_share) AS delta_cents
    FROM movement_shares WHERE physical_line=line_source
    GROUP BY expense_account,expense_dimensions
  ), original_groups AS (
    SELECT expense_account,expense_dimensions,min(ord) AS first_ord,sum(booked) AS original_cents
    FROM mapping WHERE physical_line=line_source GROUP BY expense_account,expense_dimensions
  ), adjusted AS (
    SELECT b.expense_account,b.expense_dimensions,b.first_ord,b.original_cents,
           b.original_cents+coalesce(d.delta_cents,0) AS adjusted_cents
    FROM original_groups b LEFT JOIN line_deltas d
      USING(expense_account,expense_dimensions)
  ), group_check AS (
    SELECT NOT EXISTS (
      SELECT 1 FROM line_deltas d WHERE NOT EXISTS (
        SELECT 1 FROM original_groups b
        WHERE b.expense_account=d.expense_account AND b.expense_dimensions=d.expense_dimensions
      )
    ) AS valid
  ), validations AS (
    SELECT (SELECT quantity FROM mapping_totals)=full_quantity AS quantity_ok,
           (SELECT cents FROM mapping_totals)=issue_cents AS total_ok,
           coalesce((SELECT valid FROM mapping_check),false) AS mapping_ok,
           coalesce((SELECT valid FROM booked_check),false) AS booked_ok,
           (SELECT count(*) FROM moves)>0 AS moves_ok,
           coalesce((SELECT valid FROM move_check),false) AS moves_valid,
           coalesce((SELECT count FROM move_check),0)>0 AS moves_count_ok,
           (SELECT coalesce(sum(qty),0) FROM mapping WHERE physical_line=line_source)>0 AS row_ok,
           (SELECT coalesce(sum(qty),0) FROM mapping WHERE physical_line=line_source) AS row_quantity,
           coalesce((SELECT valid FROM group_check),false) AS groups_ok,
           NOT EXISTS (SELECT 1 FROM adjusted WHERE adjusted_cents<0 OR adjusted_cents>='Infinity'::numeric
                       OR trunc(adjusted_cents)<>adjusted_cents) AS adjusted_ok,
           EXISTS (SELECT 1 FROM movement_shares WHERE physical_line=line_source
                   AND new_share<>old_share) AS changed_ok
  )
  SELECT (v.quantity_ok AND v.total_ok AND v.mapping_ok AND v.booked_ok
          AND v.moves_ok AND v.moves_valid AND v.moves_count_ok AND v.row_ok AND v.groups_ok
          AND v.adjusted_ok),
         CASE WHEN NOT (v.quantity_ok AND v.total_ok AND v.mapping_ok AND v.booked_ok
                         AND v.moves_ok AND v.moves_valid AND v.moves_count_ok AND v.row_ok
                         AND v.groups_ok AND v.adjusted_ok) OR NOT v.changed_ok THEN NULL
              ELSE jsonb_build_object('full_quantity',v.row_quantity::text,
                'groups',(SELECT jsonb_agg(jsonb_build_object('account',a.expense_account,
                         'dimensions',a.expense_dimensions,'original_cents',a.original_cents::text,
                         'adjusted_cents',a.adjusted_cents::text)
                        ORDER BY a.first_ord,a.expense_account,a.expense_dimensions::text)
                    FROM adjusted a)) END
    INTO valid_replay,result FROM validations v;
  IF NOT coalesce(valid_replay,false) AND EXISTS (
       SELECT 1 FROM accounting.late_pool_package p
       JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=p.organization_id
       CROSS JOIN LATERAL jsonb_array_elements(p.calculation::jsonb->'pools') pool(value)
       CROSS JOIN LATERAL jsonb_array_elements(pool.value->'movements') move(value)
       WHERE p.organization_id=org AND e.posting_date<=cutoff AND e.id<before_entry
         AND move.value->>'kind'='shipment_split'
         AND (move.value->>'receipt_id')::integer=shipment_id
         AND jsonb_array_length(coalesce(move.value->'destinations','[]'::jsonb))>0
         AND move.value#>>'{baseline,layers,0,inventory_account}'=inventory_code
         AND move.value#>'{baseline,layers,0,inventory_dimensions}'=inventory_dimensions
     ) THEN
    RAISE EXCEPTION 'FIFO split return replay is incomplete or differs from its immutable issue';
  END IF;
  RETURN result;
END
$groups$;

CREATE FUNCTION accounting.verify_split_return_journal(receipt_key integer) RETURNS void
LANGUAGE plpgsql AS $verify$
DECLARE r accounting.shipment_return_accounting_receipt%ROWTYPE;
        shipment accounting.shipment_accounting_receipt%ROWTYPE;
        returned record; prior record; page record; ship_page record; grp record; stock accounting.line%ROWTYPE;
        expense_line accounting.line%ROWTYPE; split_item jsonb; source_groups jsonb; before_original jsonb;
        before_adjusted jsonb; end_original jsonb; end_adjusted jsonb; expected_groups jsonb;
        expected_expense integer := 0; actual_expense integer; group_no integer; package_groups jsonb;
        inventory_code text; inventory_dims jsonb; full_quantity numeric; previous_quantity numeric;
        expense_account text; expense_dims jsonb; expected_stock_dims jsonb;
        page_count integer := 0; shipment_page_count integer := 0;
        expected_source text; shipment_page_source text;
BEGIN
  SELECT * INTO STRICT r FROM accounting.shipment_return_accounting_receipt WHERE id=receipt_key;
  SELECT * INTO STRICT shipment FROM accounting.shipment_accounting_receipt WHERE id=r.shipment_receipt_id;
  IF accounting.financial_sha(jsonb_build_object('snapshot',r.snapshot::jsonb,'request_digest',r.request_digest))
       IS DISTINCT FROM r.digest THEN
    RAISE EXCEPTION 'Return receipt digest differs from its immutable snapshot';
  END IF;
  IF shipment.command->>'format'='fx-shipment-v1' OR r.snapshot::jsonb ? 'fx_return_basis' THEN
    IF r.snapshot::jsonb ? 'split_cogs' THEN
      RAISE EXCEPTION 'Foreign returns cannot use the BYN split-cost package';
    END IF;
    RETURN;
  END IF;

  IF shipment.organization_id IS DISTINCT FROM r.organization_id
     OR shipment.source IS DISTINCT FROM 'wms:physical-shipment:'||r.organization_id::text||':'||r.source_key
     OR shipment.snapshot::jsonb#>>'{act,digest}' IS DISTINCT FROM shipment.act_digest
     OR accounting.financial_sha(jsonb_build_object('act_digest',shipment.act_digest,'inputs',shipment.command,
          'costs',shipment.snapshot::jsonb->'costs','mapping',shipment.snapshot::jsonb->'mapping',
          'commercial',shipment.snapshot::jsonb->'commercial')) IS DISTINCT FROM shipment.basis_digest
     OR jsonb_typeof(shipment.snapshot::jsonb->'pages') IS DISTINCT FROM 'array'
     OR jsonb_array_length(shipment.snapshot::jsonb->'pages')=0
     OR (shipment.snapshot::jsonb->'pages'->0->>'entry_id')::integer IS DISTINCT FROM shipment.anchor_entry_id THEN
    RAISE EXCEPTION 'Original shipment receipt differs from its immutable calculation basis';
  END IF;
  FOR ship_page IN SELECT value,ordinality
    FROM jsonb_array_elements(shipment.snapshot::jsonb->'pages') WITH ORDINALITY
  LOOP
    shipment_page_count := shipment_page_count+1;
    shipment_page_source := shipment.source||CASE WHEN ship_page.ordinality=1 THEN ''
                                                    ELSE ':part:'||ship_page.ordinality::text END;
    IF NOT EXISTS (
      SELECT 1 FROM accounting.entry e
      WHERE e.id=(ship_page.value->>'entry_id')::integer AND e.organization_id=r.organization_id
        AND e.source=shipment_page_source AND e.source_version=1 AND e.operation='inventory_sale'
        AND e.digest=ship_page.value->>'digest'
        AND e.digest=accounting.financial_sha(ship_page.value->'posting')
        AND accounting.posting_body_projection(accounting.financial_posting_body(e.id),false)
            IS NOT DISTINCT FROM accounting.posting_body_projection(ship_page.value->'posting',false)
    ) THEN RAISE EXCEPTION 'Original shipment journal page differs from its immutable receipt'; END IF;
  END LOOP;
  IF shipment_page_count<>(SELECT count(*) FROM accounting.entry e
      WHERE e.organization_id=r.organization_id
        AND (e.source=shipment.source OR starts_with(e.source,shipment.source||':part:')))
     OR NOT EXISTS (SELECT 1 FROM accounting.source_control c
       WHERE c.organization_id=r.organization_id AND c.source=shipment.source
         AND c.version=1 AND c.entry_id=shipment.anchor_entry_id) THEN
    RAISE EXCEPTION 'Original shipment has a missing page or source-control link';
  END IF;
  IF EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_line l
             WHERE l.receipt_id=r.id AND l.late_cogs_byn<0)
     AND NOT r.snapshot::jsonb ? 'split_cogs' THEN
    RAISE EXCEPTION 'Negative late COGS requires a verified split-cost snapshot';
  END IF;
  IF r.snapshot::jsonb ? 'split_cogs'
     AND (jsonb_typeof(r.snapshot::jsonb->'split_cogs') IS DISTINCT FROM 'array'
          OR jsonb_array_length(r.snapshot::jsonb->'split_cogs')=0) THEN
    RAISE EXCEPTION 'Split-cost snapshot must contain at least one physical return row';
  END IF;

  -- The server and its immutable receipt must expose exactly the same pages.
  FOR page IN SELECT value,ordinality FROM jsonb_array_elements(r.snapshot::jsonb->'pages') WITH ORDINALITY
  LOOP
    page_count := page_count+1;
    expected_source := r.source||CASE WHEN page.ordinality=1 THEN '' ELSE ':part:'||page.ordinality::text END;
    IF page.ordinality>100 THEN RAISE EXCEPTION 'Return journal exceeds the page limit'; END IF;
    IF r.snapshot::jsonb ? 'split_cogs' THEN
      IF page.value->'posting'->>'rule_version' IS DISTINCT FROM 'shipment-return-split-v1:'||r.basis_digest THEN
        RAISE EXCEPTION 'Every split-return journal page must use the versioned split rule';
      END IF;
    END IF;
    IF NOT EXISTS (
      SELECT 1 FROM accounting.entry e
      WHERE e.id=(page.value->>'entry_id')::integer AND e.organization_id=r.organization_id
        AND e.source=expected_source AND e.source_version=1 AND e.operation='customer_return'
        AND e.rule_version=page.value->'posting'->>'rule_version'
        AND e.digest=page.value->>'digest'
        AND e.digest=accounting.financial_sha(page.value->'posting')
        AND accounting.posting_body_projection(accounting.financial_posting_body(e.id),false)
            IS NOT DISTINCT FROM accounting.posting_body_projection(page.value->'posting',false)
        AND (page.ordinality<>1 OR e.id=r.anchor_entry_id)
        AND e.document_date=r.document_date AND e.operation_date=r.operation_date
        AND e.posting_date=r.posting_date AND e.policy_id=r.policy_id AND e.actor=r.actor
        AND NOT e.opening AND e.correction_of IS NULL
    ) THEN RAISE EXCEPTION 'Return journal page differs from its sealed receipt'; END IF;
  END LOOP;
  IF page_count=0 OR page_count<>(SELECT count(*) FROM accounting.entry e
      WHERE e.organization_id=r.organization_id AND (e.source=r.source OR starts_with(e.source,r.source||':part:'))) THEN
    RAISE EXCEPTION 'Return source has an orphan page or missing journal page';
  END IF;

  IF NOT r.snapshot::jsonb ? 'split_cogs' THEN
    -- Old BYN postings remain readable. A newly affected FIFO row cannot take
    -- the ordinary direct-expense path and thereby hide the split requirement.
    FOR returned IN
      SELECT l.*,q.line_source AS q_line_source,q.lot AS q_lot,q.warehouse AS q_warehouse,
             q.sku_code AS q_sku,q.receipt_line_id AS q_receipt_line
      FROM accounting.shipment_return_accounting_line l
      JOIN wms.shipment_return_quality_decision_line q ON q.id=l.quality_line_id
      WHERE l.receipt_id=r.id
    LOOP
      SELECT min(m.value->>'account'),count(DISTINCT m.value->>'account')
        INTO inventory_code,group_no
      FROM jsonb_array_elements(shipment.snapshot::jsonb->'mapping') m(value)
      WHERE m.value->>'line_source'=returned.line_source AND m.value->>'lot'=returned.original_lot;
      IF group_no<>1 THEN RAISE EXCEPTION 'Return source has ambiguous inventory account'; END IF;
      SELECT c.value->'inventory_dimensions' INTO inventory_dims
      FROM jsonb_array_elements(shipment.snapshot::jsonb->'costs') c(value)
      WHERE c.value->>'account'=inventory_code AND c.value->'inventory_dimensions'->>'lot'=returned.original_lot
        AND c.value->'inventory_dimensions'->>'warehouse'=returned.warehouse
        AND c.value->'inventory_dimensions'->>'sku'=returned.sku_code AND c.value->>'method'='fifo';
      IF inventory_dims IS NOT NULL AND accounting.shipment_return_split_groups(
          r.organization_id,shipment.id,returned.line_source,inventory_code,inventory_dims,r.posting_date,r.anchor_entry_id
      ) IS NOT NULL THEN
        RAISE EXCEPTION 'Return omits the required FIFO split-cost group snapshot';
      END IF;
    END LOOP;
    RETURN;
  END IF;

  IF (SELECT count(*) FROM jsonb_array_elements(r.snapshot::jsonb->'split_cogs')) <>
     (SELECT count(DISTINCT (item->>'quality_line_id')::integer)
      FROM jsonb_array_elements(r.snapshot::jsonb->'split_cogs') item) THEN
    RAISE EXCEPTION 'Duplicate quality line in split-cost snapshot';
  END IF;

  -- Every return line is checked. Split-cost groups are derived independently
  -- from immutable physical mapping and verified FIFO package movements.
  FOR returned IN
    SELECT l.*,q.line_source AS q_line_source,q.lot AS q_lot,q.warehouse AS q_warehouse,
           q.sku_code AS q_sku,q.receipt_line_id AS q_receipt_line
    FROM accounting.shipment_return_accounting_line l
    JOIN wms.shipment_return_quality_decision_line q ON q.id=l.quality_line_id
    WHERE l.receipt_id=r.id ORDER BY l.id
  LOOP
    SELECT s.value INTO split_item FROM jsonb_array_elements(r.snapshot::jsonb->'split_cogs') s(value)
      WHERE (s.value->>'quality_line_id')::integer=returned.quality_line_id;
    SELECT min(m.value->>'account'),count(DISTINCT m.value->>'account')
      INTO inventory_code,group_no
    FROM jsonb_array_elements(shipment.snapshot::jsonb->'mapping') m(value)
    WHERE m.value->>'line_source'=returned.line_source AND m.value->>'lot'=returned.original_lot;
    IF group_no<>1 THEN RAISE EXCEPTION 'Return source has ambiguous inventory account'; END IF;
    SELECT c.value->'inventory_dimensions',c.value INTO inventory_dims,source_groups
    FROM jsonb_array_elements(shipment.snapshot::jsonb->'costs') c(value)
    WHERE c.value->>'account'=inventory_code AND c.value->'inventory_dimensions'->>'lot'=returned.original_lot
      AND c.value->'inventory_dimensions'->>'warehouse'=returned.warehouse
      AND c.value->'inventory_dimensions'->>'sku'=returned.sku_code AND c.value->>'method'='fifo';
    IF inventory_dims IS NULL THEN
      package_groups := NULL;
      IF split_item IS NOT NULL OR returned.late_cogs_byn<0 THEN
        RAISE EXCEPTION 'Split-cost return lacks an exact FIFO issue';
      END IF;
      RAISE EXCEPTION 'Split-cost receipt requires the exact original inventory dimensions';
    ELSE
      package_groups := accounting.shipment_return_split_groups(r.organization_id,shipment.id,returned.line_source,
        inventory_code,inventory_dims,r.posting_date,r.anchor_entry_id);
    END IF;
    IF (package_groups IS NOT NULL) IS DISTINCT FROM (split_item IS NOT NULL) THEN
      RAISE EXCEPTION 'Split-cost snapshot does not cover exactly the affected physical return rows';
    END IF;
    IF package_groups IS NULL THEN
      IF returned.late_cogs_byn<0 THEN RAISE EXCEPTION 'Negative late COGS lacks a FIFO split proof'; END IF;
      -- An unaffected direct return line is still one contiguous expense row.
      SELECT count(*) INTO group_no FROM (
        SELECT DISTINCT m.value->>'expense_account' AS account,
               coalesce(m.value->'expense_dimensions','{}'::jsonb) AS dimensions
        FROM jsonb_array_elements(shipment.snapshot::jsonb->'mapping') m(value)
        WHERE m.value->>'line_source'=returned.line_source AND m.value->>'lot'=returned.original_lot
          AND m.value->>'account'=inventory_code
      ) groups;
      IF group_no<>1 THEN RAISE EXCEPTION 'Ordinary return has ambiguous COGS analytics'; END IF;
      SELECT DISTINCT m.value->>'expense_account',coalesce(m.value->'expense_dimensions','{}'::jsonb)
        INTO STRICT expense_account,expense_dims
      FROM jsonb_array_elements(shipment.snapshot::jsonb->'mapping') m(value)
      WHERE m.value->>'line_source'=returned.line_source AND m.value->>'lot'=returned.original_lot
        AND m.value->>'account'=inventory_code;
      SELECT l.* INTO STRICT stock FROM accounting.line l
      WHERE l.id=returned.accounting_line_id AND l.entry_id=returned.accounting_entry_id;
      expected_stock_dims := inventory_dims||jsonb_build_object(
        'lot',returned.internal_lot_id,'original_lot',returned.original_lot,
        'original_line_source',returned.line_source,
        'original_receipt_line_id',returned.receipt_line_id::text,
        'original_source_movement_id',returned.source_movement_id::text,
        'return_quality_line_id',returned.quality_line_id::text);
      IF stock.side IS DISTINCT FROM 'debit' OR stock.category IS DISTINCT FROM 'asset'
         OR stock.account_code IS DISTINCT FROM inventory_code OR stock.currency IS DISTINCT FROM 'BYN'
         OR stock.cash OR stock.quantity IS DISTINCT FROM returned.quantity
         OR stock.amount IS DISTINCT FROM returned.restored_cost_byn
         OR stock.dimensions::jsonb IS DISTINCT FROM expected_stock_dims
         OR (SELECT count(*) FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
             WHERE e.organization_id=r.organization_id
               AND (e.source=r.source OR starts_with(e.source,r.source||':part:'))
               AND l.side='debit' AND l.category='asset' AND l.quantity IS NOT NULL) <>
            (SELECT count(*) FROM accounting.shipment_return_accounting_line WHERE receipt_id=r.id)
         OR (SELECT count(*) FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
             WHERE e.organization_id=r.organization_id
               AND (e.source=r.source OR starts_with(e.source,r.source||':part:'))
               AND l.dimensions->>'return_quality_line_id'=returned.quality_line_id::text)<>1 THEN
        RAISE EXCEPTION 'Return stock debit differs from its exact original inventory account and full dimensions';
      END IF;
      SELECT next_line.* INTO STRICT expense_line FROM accounting.line next_line
      WHERE next_line.entry_id=stock.entry_id AND next_line.id>stock.id ORDER BY next_line.id LIMIT 1;
      IF expense_line.account_code IS DISTINCT FROM expense_account
         OR expense_line.dimensions::jsonb IS DISTINCT FROM expense_dims
         OR expense_line.side IS DISTINCT FROM 'credit'
         OR expense_line.amount IS DISTINCT FROM returned.restored_cost_byn
         OR expense_line.quantity IS NOT NULL OR expense_line.category IS DISTINCT FROM 'expense'
         OR expense_line.currency IS DISTINCT FROM 'BYN' OR expense_line.cash
         OR expense_line.original_amount IS NOT NULL OR expense_line.rate IS NOT NULL
         OR expense_line.rate_scale IS NOT NULL OR expense_line.rate_date IS NOT NULL
         OR expense_line.rate_source IS NOT NULL THEN
        RAISE EXCEPTION 'Ordinary return expense line differs from its exact contiguous COGS block';
      END IF;
      expected_expense := expected_expense+1;
    ELSE
      IF jsonb_typeof(split_item->'groups') IS DISTINCT FROM 'array'
         OR jsonb_array_length(split_item->'groups')=0 THEN
        RAISE EXCEPTION 'Split-cost physical row has no analytical groups';
      END IF;
      full_quantity := (package_groups->>'full_quantity')::numeric;
      source_groups := package_groups->'groups';
      SELECT coalesce(sum(l.quantity),0) INTO previous_quantity
      FROM accounting.shipment_return_accounting_receipt prior_receipt
      JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=prior_receipt.id
      WHERE prior_receipt.organization_id=r.organization_id AND prior_receipt.shipment_receipt_id=shipment.id
        AND prior_receipt.anchor_entry_id<r.anchor_entry_id AND prior_receipt.posting_date<=r.posting_date
        AND l.line_source=returned.line_source AND l.original_lot=returned.original_lot
        AND l.receipt_line_id=returned.receipt_line_id AND l.source_movement_id=returned.source_movement_id;
      IF full_quantity<=0 OR returned.quantity<=0 OR previous_quantity+returned.quantity>full_quantity THEN
        RAISE EXCEPTION 'Split-return cumulative quantity exceeds the exact physical shipment row';
      END IF;
      -- Prior quantities are accepted only when each prior native receipt proves
      -- the same two analytical boundary totals.
      FOR prior IN
        SELECT DISTINCT h.id,h.snapshot::jsonb AS snapshot
        FROM accounting.shipment_return_accounting_receipt h
        JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
        WHERE h.organization_id=r.organization_id AND h.shipment_receipt_id=shipment.id
          AND h.anchor_entry_id<r.anchor_entry_id AND h.posting_date<=r.posting_date
          AND l.line_source=returned.line_source AND l.original_lot=returned.original_lot
          AND l.receipt_line_id=returned.receipt_line_id AND l.source_movement_id=returned.source_movement_id
        ORDER BY h.id
      LOOP
        IF NOT (prior.snapshot ? 'split_cogs') OR NOT EXISTS (
          SELECT 1 FROM jsonb_array_elements(prior.snapshot->'split_cogs') p(value)
          JOIN accounting.shipment_return_accounting_line pl ON pl.receipt_id=prior.id
            AND pl.quality_line_id=(p.value->>'quality_line_id')::integer
          WHERE pl.line_source=returned.line_source AND pl.original_lot=returned.original_lot
            AND pl.receipt_line_id=returned.receipt_line_id AND pl.source_movement_id=returned.source_movement_id
        ) THEN RAISE EXCEPTION 'Prior return group history cannot be proven for this FIFO lot'; END IF;
      END LOOP;

      before_original := accounting.split_return_group_boundary(source_groups,previous_quantity,full_quantity,'original_cents');
      before_adjusted := accounting.split_return_group_boundary(source_groups,previous_quantity,full_quantity,'adjusted_cents');
      end_original := accounting.split_return_group_boundary(source_groups,previous_quantity+returned.quantity,
                                                               full_quantity,'original_cents');
      end_adjusted := accounting.split_return_group_boundary(source_groups,previous_quantity+returned.quantity,
                                                               full_quantity,'adjusted_cents');
      SELECT jsonb_agg(jsonb_build_object('account',b.value->'account','dimensions',b.value->'dimensions',
          'original_byn',(((e.value->>'amount_cents')::numeric-(b.value->>'amount_cents')::numeric)
                         /100)::numeric(20,2)::text,
          'adjusted_byn',(((f.value->>'amount_cents')::numeric-(d.value->>'amount_cents')::numeric)
                         /100)::numeric(20,2)::text)
        ORDER BY b.ordinality)
        INTO expected_groups
      FROM jsonb_array_elements(before_original) WITH ORDINALITY b(value,ordinality)
      JOIN jsonb_array_elements(end_original) WITH ORDINALITY e(value,ordinality) USING(ordinality)
      JOIN jsonb_array_elements(before_adjusted) WITH ORDINALITY d(value,ordinality) USING(ordinality)
      JOIN jsonb_array_elements(end_adjusted) WITH ORDINALITY f(value,ordinality) USING(ordinality);
      IF expected_groups IS DISTINCT FROM split_item->'groups'
         OR (SELECT sum((g->>'original_byn')::numeric) FROM jsonb_array_elements(expected_groups) g)
              IS DISTINCT FROM returned.original_cogs_byn
         OR (SELECT sum((g->>'adjusted_byn')::numeric) FROM jsonb_array_elements(expected_groups) g)
              IS DISTINCT FROM returned.restored_cost_byn
         OR returned.restored_cost_byn-returned.original_cogs_byn IS DISTINCT FROM returned.late_cogs_byn THEN
        RAISE EXCEPTION 'Split-return group amounts differ from round-then-allocate boundaries';
      END IF;

      -- Cumulative historical group amounts must equal the exact boundary at
      -- the previously returned quantity; no old ordinary row is guessed.
      IF previous_quantity>0 AND EXISTS (
        WITH expected AS (
          SELECT b.value->>'account' AS account,b.value->'dimensions' AS dimensions,
                 (b.value->>'amount_cents')::numeric AS original_cents,
                 (d.value->>'amount_cents')::numeric AS adjusted_cents
          FROM jsonb_array_elements(before_original) WITH ORDINALITY b(value,ordinality)
          JOIN jsonb_array_elements(before_adjusted) WITH ORDINALITY d(value,ordinality) USING(ordinality)
        ), actual AS (
          SELECT g.value->>'account' AS account,g.value->'dimensions' AS dimensions,
                 sum((g.value->>'original_byn')::numeric*100) AS original_cents,
                 sum((g.value->>'adjusted_byn')::numeric*100) AS adjusted_cents
          FROM accounting.shipment_return_accounting_receipt h
          JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
          CROSS JOIN LATERAL jsonb_array_elements(h.snapshot::jsonb->'split_cogs') s(value)
          CROSS JOIN LATERAL jsonb_array_elements(s.value->'groups') g(value)
          WHERE h.organization_id=r.organization_id AND h.shipment_receipt_id=shipment.id
            AND h.anchor_entry_id<r.anchor_entry_id AND h.posting_date<=r.posting_date
            AND l.quality_line_id=(s.value->>'quality_line_id')::integer
            AND l.line_source=returned.line_source AND l.original_lot=returned.original_lot
            AND l.receipt_line_id=returned.receipt_line_id AND l.source_movement_id=returned.source_movement_id
          GROUP BY g.value->>'account',g.value->'dimensions'
        )
        (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
        UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)
      ) THEN RAISE EXCEPTION 'Prior FIFO split-return group totals differ from the current proven boundary'; END IF;

      SELECT l.* INTO STRICT stock FROM accounting.line l
      WHERE l.id=returned.accounting_line_id AND l.entry_id=returned.accounting_entry_id;
      expected_stock_dims := inventory_dims||jsonb_build_object(
        'lot',returned.internal_lot_id,'original_lot',returned.original_lot,
        'original_line_source',returned.line_source,
        'original_receipt_line_id',returned.receipt_line_id::text,
        'original_source_movement_id',returned.source_movement_id::text,
        'return_quality_line_id',returned.quality_line_id::text);
      IF stock.side IS DISTINCT FROM 'debit' OR stock.category IS DISTINCT FROM 'asset'
         OR stock.account_code IS DISTINCT FROM inventory_code OR stock.currency IS DISTINCT FROM 'BYN'
         OR stock.cash OR stock.quantity IS DISTINCT FROM returned.quantity
         OR stock.amount IS DISTINCT FROM returned.restored_cost_byn
         OR stock.dimensions::jsonb IS DISTINCT FROM expected_stock_dims
         OR (SELECT count(*) FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
             WHERE e.organization_id=r.organization_id
               AND (e.source=r.source OR starts_with(e.source,r.source||':part:'))
               AND l.side='debit' AND l.category='asset' AND l.quantity IS NOT NULL) <>
            (SELECT count(*) FROM accounting.shipment_return_accounting_line WHERE receipt_id=r.id)
         OR (SELECT count(*) FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
             WHERE e.organization_id=r.organization_id
               AND (e.source=r.source OR starts_with(e.source,r.source||':part:'))
               AND l.dimensions->>'return_quality_line_id'=returned.quality_line_id::text)<>1 THEN
        RAISE EXCEPTION 'Return stock debit differs from its exact original inventory account and full dimensions';
      END IF;
      group_no := 0;
      FOR grp IN SELECT value,ordinality FROM jsonb_array_elements(expected_groups) WITH ORDINALITY LOOP
        IF (grp.value->>'adjusted_byn')::numeric=0 THEN CONTINUE; END IF;
        group_no := group_no+1;
        SELECT candidate.* INTO STRICT expense_line FROM accounting.line candidate
        WHERE candidate.entry_id=stock.entry_id AND candidate.id>stock.id
        ORDER BY candidate.id OFFSET group_no-1 LIMIT 1;
        IF expense_line.account_code IS DISTINCT FROM grp.value->>'account'
           OR expense_line.dimensions::jsonb IS DISTINCT FROM grp.value->'dimensions'
           OR expense_line.side IS DISTINCT FROM (CASE WHEN (grp.value->>'adjusted_byn')::numeric>0
                                                       THEN 'credit' ELSE 'debit' END)
           OR expense_line.amount IS DISTINCT FROM abs((grp.value->>'adjusted_byn')::numeric)
           OR expense_line.quantity IS NOT NULL OR expense_line.category IS DISTINCT FROM 'expense'
           OR expense_line.currency IS DISTINCT FROM 'BYN' OR expense_line.cash
           OR expense_line.original_amount IS NOT NULL OR expense_line.rate IS NOT NULL
           OR expense_line.rate_scale IS NOT NULL OR expense_line.rate_date IS NOT NULL
           OR expense_line.rate_source IS NOT NULL THEN
          RAISE EXCEPTION 'Split COGS line differs from its contiguous exact-dimensions group';
        END IF;
      END LOOP;
      expected_expense := expected_expense+group_no;
    END IF;
  END LOOP;
  IF EXISTS (
       SELECT 1 FROM jsonb_array_elements(r.snapshot::jsonb->'split_cogs') s(value)
       LEFT JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=r.id
         AND l.quality_line_id=(s.value->>'quality_line_id')::integer
       WHERE l.id IS NULL
     ) THEN RAISE EXCEPTION 'Split-cost snapshot has an unmatched quality line'; END IF;
  IF (SELECT count(*) FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
      WHERE e.organization_id=r.organization_id AND (e.source=r.source OR starts_with(e.source,r.source||':part:'))
        AND l.category='expense')<>expected_expense THEN
    RAISE EXCEPTION 'Split-return journal has a missing or additional expense row';
  END IF;
END
$verify$;

CREATE FUNCTION accounting.guard_split_return_line_negative() RETURNS trigger
LANGUAGE plpgsql AS $guard$
DECLARE snapshot jsonb;
BEGIN
  IF NEW.late_cogs_byn<0 THEN
    SELECT r.snapshot::jsonb INTO snapshot FROM accounting.shipment_return_accounting_receipt r
      WHERE r.id=NEW.receipt_id;
    IF snapshot IS NULL OR NOT snapshot ? 'split_cogs' OR snapshot ? 'fx_return_basis' THEN
      RAISE EXCEPTION 'Negative late COGS requires a BYN split-cost receipt';
    END IF;
  END IF;
  RETURN NEW;
END
$guard$;

CREATE FUNCTION accounting.require_split_return_entry_package() RETURNS trigger
LANGUAGE plpgsql AS $guard$
DECLARE receipt accounting.shipment_return_accounting_receipt%ROWTYPE;
BEGIN
  IF starts_with(NEW.rule_version,'shipment-return-split-v1:') THEN
    SELECT * INTO receipt FROM accounting.shipment_return_accounting_receipt r
      WHERE r.organization_id=NEW.organization_id AND r.source=split_part(NEW.source,':part:',1);
    IF NOT FOUND OR NOT receipt.snapshot::jsonb ? 'split_cogs'
       OR NEW.rule_version IS DISTINCT FROM 'shipment-return-split-v1:'||receipt.basis_digest
       OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(receipt.snapshot::jsonb->'pages') p(value)
                      WHERE (p.value->>'entry_id')::integer=NEW.id AND p.value->>'digest'=NEW.digest) THEN
      RAISE EXCEPTION 'Split-return entry has no matching immutable package page';
    END IF;
  ELSIF NEW.operation='customer_return' AND starts_with(NEW.source,'accounting:shipment-return:') THEN
    SELECT * INTO receipt FROM accounting.shipment_return_accounting_receipt r
      WHERE r.organization_id=NEW.organization_id AND r.source=split_part(NEW.source,':part:',1);
    IF NOT FOUND THEN RAISE EXCEPTION 'Customer return page has no immutable receipt'; END IF;
    IF receipt.snapshot::jsonb ? 'split_cogs' THEN
      IF NEW.rule_version IS DISTINCT FROM 'shipment-return-split-v1:'||receipt.basis_digest
         OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(receipt.snapshot::jsonb->'pages') p(value)
                        WHERE (p.value->>'entry_id')::integer=NEW.id AND p.value->>'digest'=NEW.digest) THEN
        RAISE EXCEPTION 'Split-return package page has a mismatched rule or immutable receipt locator';
      END IF;
    END IF;
  END IF;
  RETURN NEW;
END
$guard$;

CREATE FUNCTION accounting.require_split_return_receipt_package() RETURNS trigger
LANGUAGE plpgsql AS $guard$
BEGIN
  PERFORM accounting.verify_split_return_journal(NEW.id);
  RETURN NEW;
END
$guard$;

CREATE FUNCTION accounting.guard_final_split_return_line() RETURNS trigger
LANGUAGE plpgsql AS $guard$
BEGIN
  IF EXISTS (
    SELECT 1 FROM accounting.entry e
    JOIN accounting.shipment_return_accounting_receipt r
      ON r.organization_id=e.organization_id AND r.source=split_part(e.source,':part:',1)
    WHERE e.id=NEW.entry_id AND r.snapshot::jsonb ? 'split_cogs'
  ) THEN
    RAISE EXCEPTION 'Split-return journal pages are finalized by their immutable receipt';
  END IF;
  RETURN NEW;
END
$guard$;

ALTER TABLE accounting.shipment_return_accounting_line
  DROP CONSTRAINT ck_shipment_return_accounting_line_return_accounting_li_090f;
ALTER TABLE accounting.shipment_return_accounting_line
  ADD CONSTRAINT ck_return_line_cost_signed_0306 CHECK (
    quantity>0 AND quantity<1000000000000 AND restored_cost_byn>0
    AND original_cogs_byn>=0 AND late_cogs_byn>'-Infinity'::numeric AND late_cogs_byn<'Infinity'::numeric
    AND restored_cost_byn=original_cogs_byn+late_cogs_byn
  );

CREATE TRIGGER guard_split_return_line_negative
BEFORE INSERT ON accounting.shipment_return_accounting_line
FOR EACH ROW EXECUTE FUNCTION accounting.guard_split_return_line_negative();
CREATE CONSTRAINT TRIGGER require_split_return_entry_package
AFTER INSERT ON accounting.entry DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NEW.operation='customer_return' OR starts_with(NEW.rule_version,'shipment-return-split-v1:'))
EXECUTE FUNCTION accounting.require_split_return_entry_package();
CREATE CONSTRAINT TRIGGER require_split_return_receipt_package
AFTER INSERT ON accounting.shipment_return_accounting_receipt DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION accounting.require_split_return_receipt_package();
CREATE TRIGGER guard_final_split_return_line
BEFORE INSERT ON accounting.line FOR EACH ROW EXECUTE FUNCTION accounting.guard_final_split_return_line();

