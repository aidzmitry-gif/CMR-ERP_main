CREATE FUNCTION accounting.fifo_reversal_return_shares(
    org integer, expense integer, sale_credit integer, cutoff date, before_entry integer, share jsonb
) RETURNS jsonb LANGUAGE plpgsql AS $returns$
DECLARE credit accounting.line; sale accounting.entry; shipment accounting.shipment_accounting_receipt; returned record;
    previous numeric := 0; full_qty numeric; charge numeric; book numeric; removed numeric;
    returned_cost numeric; value numeric; trace jsonb; trace_total numeric; trace_target numeric;
    acquisition_source jsonb;
    details jsonb := '[]';
BEGIN
    IF sale_credit IS NULL THEN RETURN details; END IF;
    SELECT * INTO STRICT credit FROM accounting.line WHERE id=sale_credit;
    SELECT * INTO STRICT sale FROM accounting.entry WHERE id=credit.entry_id AND organization_id=org;
    SELECT s.* INTO STRICT shipment FROM accounting.shipment_accounting_receipt s
      WHERE s.organization_id=org AND s.source=split_part(sale.source,':part:',1);
    full_qty := credit.quantity;
    charge := (share->>'delta_byn')::numeric*100;
    IF full_qty IS NULL OR full_qty<=0 OR charge<=0 THEN
      RAISE EXCEPTION 'Invalid quantity or amount for FIFO reversal return';
    END IF;

    FOR returned IN
      SELECT l.*,h.posting_date,h.anchor_entry_id,h.snapshot::jsonb
      FROM accounting.shipment_return_accounting_line l
      JOIN accounting.shipment_return_accounting_receipt h ON h.id=l.receipt_id
      WHERE h.organization_id=org AND h.shipment_receipt_id=shipment.id
        AND h.anchor_entry_id<before_entry AND h.posting_date<=cutoff
        AND l.original_lot=credit.dimensions->>'lot' AND l.sku_code=credit.dimensions->>'sku'
        AND l.warehouse=credit.dimensions->>'warehouse'
      ORDER BY h.posting_date,h.anchor_entry_id,l.id
    LOOP
      IF (SELECT count(*) FROM accounting.line line JOIN accounting.entry e ON e.id=line.entry_id
          JOIN accounting.shipment_accounting_receipt s ON s.organization_id=org
            AND s.source=split_part(e.source,':part:',1) AND s.id=shipment.id
          WHERE e.organization_id=org AND line.account_code=credit.account_code
            AND line.side='credit' AND line.quantity>0 AND line.dimensions::jsonb=credit.dimensions::jsonb)<>1
      THEN RAISE EXCEPTION 'FIFO return reversal requires one exact cost line for its sale lot'; END IF;
      IF (SELECT count(*) FROM jsonb_array_elements(shipment.snapshot::jsonb->'mapping') m(item)
          WHERE m.item->>'lot'=returned.original_lot AND m.item->>'account'=credit.account_code)<>1
        OR NOT EXISTS (
          SELECT 1 FROM jsonb_array_elements(shipment.snapshot::jsonb->'mapping') m(item)
          JOIN LATERAL jsonb_array_elements(shipment.snapshot::jsonb #> '{act,snapshot,lines}') a(item)
            ON a.item->>'source'=m.item->>'line_source'
          CROSS JOIN LATERAL jsonb_array_elements(a.item->'origin_slices') b(item)
          WHERE m.item->>'lot'=returned.original_lot AND m.item->>'account'=credit.account_code
            AND m.item->>'line_source'=returned.line_source AND (m.item->>'quantity')::numeric=full_qty
            AND (a.item->>'warehouse',a.item->>'sku_code')=(returned.warehouse,returned.sku_code)
            AND ((b.item->>'receipt_line_id')::integer,(b.item->>'source_movement_id')::integer)=
                (returned.receipt_line_id,returned.source_movement_id)
            AND (b.item->>'qty')::numeric=full_qty
        ) THEN RAISE EXCEPTION 'FIFO reversal return requires the sealed physical lot and shipment allocation'; END IF;
      IF previous+returned.quantity>full_qty THEN
        RAISE EXCEPTION 'FIFO reversal returns exceed their original sale quantity';
      END IF;

      IF (sale.posting_date,sale.id) > (SELECT e.posting_date,e.id FROM accounting.entry e WHERE e.id=expense) THEN
        SELECT coalesce(sum((j.item->>'credit_byn')::numeric*100),0) INTO removed
        FROM accounting.pool_expense_reversal r
        JOIN accounting.entry e ON e.id=r.entry_id AND e.organization_id=org
        JOIN accounting.entry original ON original.id=r.original_entry_id AND original.organization_id=org
        CROSS JOIN LATERAL jsonb_array_elements(r.basis->'lines') j(item)
        WHERE r.organization_id=org AND e.id<returned.anchor_entry_id AND e.posting_date<=returned.posting_date
          AND (original.posting_date,original.id)<(sale.posting_date,sale.id)
          AND (j.item->>'kind'='sold' AND (j.item->>'shipment_credit_line_id')::integer=sale_credit
            OR j.item->>'kind'='inventory' AND j.item->>'account'=credit.account_code AND EXISTS (
              SELECT 1 FROM accounting.shipment_return_accounting_line earlier
              JOIN accounting.shipment_return_accounting_receipt h ON h.id=earlier.receipt_id
              WHERE h.organization_id=org AND h.shipment_receipt_id=shipment.id
                AND (earlier.accounting_entry_id,earlier.accounting_line_id)=
                    ((j.item->>'source_entry_id')::integer,(j.item->>'source_line_id')::integer)
                AND (earlier.line_source,earlier.receipt_line_id,earlier.source_movement_id)=
                    (returned.line_source,returned.receipt_line_id,returned.source_movement_id)
                AND (earlier.original_lot,earlier.sku_code,earlier.warehouse)=
                    (returned.original_lot,returned.sku_code,returned.warehouse)));
        IF (mod(charge*previous,full_qty)<>0 OR mod(charge*(previous+returned.quantity),full_qty)<>0)
          AND EXISTS (
            SELECT 1 FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
            JOIN accounting.entry acquired ON acquired.id=(share->>'source_entry_id')::integer
            WHERE e.organization_id=org AND e.id<>expense
              AND (e.posting_date,e.id)>(acquired.posting_date,acquired.id)
              AND (e.posting_date,e.id)<(sale.posting_date,sale.id)
              AND l.account_code=credit.account_code AND l.quantity IS NULL
              AND l.dimensions::jsonb=credit.dimensions::jsonb
        ) THEN RAISE EXCEPTION 'FIFO reversal return has ambiguous embedded rounding'; END IF;
        book := credit.amount*100-removed;
        IF book<charge THEN RAISE EXCEPTION 'FIFO reversal exceeds the contemporaneous sale cost'; END IF;
        returned_cost := accounting.round_itemized_cost(book,previous+returned.quantity,full_qty)
                         - accounting.round_itemized_cost(book,previous,full_qty);
        IF returned_cost<>returned.original_cogs_byn*100 THEN
          RAISE EXCEPTION 'FIFO reversal return cost differs from the contemporaneous sale cost';
        END IF;
        value := returned_cost - accounting.round_itemized_cost(book-charge,previous+returned.quantity,full_qty)
                               + accounting.round_itemized_cost(book-charge,previous,full_qty);
      ELSE
        SELECT j.item INTO STRICT acquisition_source
          FROM accounting.late_pool_package p
          CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'source_apportionment') j(item)
          WHERE p.organization_id=org AND p.late_entry_id=expense
            AND j.item->'source_entry_id'=share->'source_entry_id' AND j.item->'source_line_id'=share->'source_line_id';
        SELECT item INTO trace FROM jsonb_array_elements(returned.snapshot->'late_cost_attribution') t(item)
          WHERE (item->>'quality_line_id')::integer=returned.quality_line_id;
        SELECT sum((item->>'amount_byn')::numeric*100),
               sum((item->>'amount_byn')::numeric*100) FILTER (WHERE (item->>'expense_entry_id')::integer=expense)
          INTO trace_total,trace_target FROM jsonb_array_elements(trace->'sources') t(item);
        IF trace_target IS DISTINCT FROM charge
          OR EXISTS (
            SELECT 1 FROM jsonb_array_elements(trace->'sources') t(item)
            WHERE (item->>'expense_entry_id')::integer=expense
              AND (item->'shipment_entry_id',item->'receipt_id',item->'receipt_version',item->'receipt_line_number')
                  IS DISTINCT FROM (share->'identity',acquisition_source->'receipt_id',
                                    acquisition_source->'version',acquisition_source->'line_number')
          )
          OR (trace->>'shipped_quantity')::numeric IS DISTINCT FROM full_qty
          OR (trace->>'previous_return_quantity')::numeric IS DISTINCT FROM previous
          OR (trace->>'whole_lot_late_cogs_byn')::numeric*100 IS DISTINCT FROM trace_total
          OR (trace->>'returned_late_cogs_byn')::numeric IS DISTINCT FROM returned.late_cogs_byn
          OR accounting.round_itemized_cost(trace_total,previous+returned.quantity,full_qty)
             - accounting.round_itemized_cost(trace_total,previous,full_qty)<>returned.late_cogs_byn*100
        THEN RAISE EXCEPTION 'FIFO reversal return is missing its matching late cost allocation'; END IF;
        IF (SELECT count(DISTINCT (item->>'expense_entry_id'))
            FROM jsonb_array_elements(trace->'sources') t(item))=1 THEN
          value := returned.late_cogs_byn*100;
        ELSE
          IF EXISTS (
            SELECT 1 FROM jsonb_array_elements(trace->'sources') t(item) GROUP BY item->>'expense_entry_id'
            HAVING mod(sum((item->>'amount_byn')::numeric*100)*previous,full_qty)<>0
                OR mod(sum((item->>'amount_byn')::numeric*100)*(previous+returned.quantity),full_qty)<>0
          ) THEN RAISE EXCEPTION 'FIFO reversal return has ambiguous late cost rounding'; END IF;
          value := div(charge*returned.quantity,full_qty);
        END IF;
      END IF;
      previous := previous+returned.quantity;
      IF value<0 THEN RAISE EXCEPTION 'FIFO reversal return share cannot be negative'; END IF;
      IF value=0 THEN CONTINUE; END IF;
      IF EXISTS (
        SELECT 1 FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
        WHERE e.organization_id=org AND e.id<before_entry AND e.posting_date<=cutoff
          AND l.account_code=credit.account_code AND l.id<>returned.accounting_line_id
          AND (l.dimensions->>'warehouse',l.dimensions->>'sku',l.dimensions->>'lot')=
              (returned.warehouse,returned.sku_code,returned.internal_lot_id)
          AND NOT (e.operation='pool_expense_reversal' AND l.quantity IS NULL AND l.side='credit' AND EXISTS (
            SELECT 1 FROM accounting.pool_expense_reversal r
            CROSS JOIN LATERAL jsonb_array_elements(r.basis->'lines') WITH ORDINALITY j(item,ordinal)
            WHERE r.organization_id=org AND r.entry_id=e.id AND j.item->>'kind'='inventory'
              AND (j.item->>'source_entry_id')::integer=returned.accounting_entry_id
              AND (j.item->>'source_line_id')::integer=returned.accounting_line_id
              AND j.ordinal=(SELECT count(*) FROM accounting.line c WHERE c.entry_id=e.id AND c.id<=l.id)
          ))
      ) THEN RAISE EXCEPTION 'FIFO reversal requires an unmoved returned lot'; END IF;
      details := details||jsonb_build_object('kind','inventory','source_entry_id',returned.accounting_entry_id,
        'source_line_id',returned.accounting_line_id,'acquisition_entry_id',share->'source_entry_id',
        'acquisition_line_id',share->'source_line_id','credit_byn',value*0.01);
    END LOOP;
    RETURN details;
END $returns$;

CREATE FUNCTION accounting.compare_fifo_reversal_amounts(
    org integer, package_id integer, cutoff date, before_entry integer, provided jsonb
) RETURNS void LANGUAGE plpgsql AS $verify$
DECLARE p accounting.late_pool_package; orig accounting.entry; pool record; event jsonb; returned jsonb;
    earlier jsonb := '[]'; later jsonb := '[]'; expected jsonb := '[]';
    source_line integer; delta numeric; returned_amount numeric;
BEGIN
    SELECT * INTO STRICT p FROM accounting.late_pool_package WHERE id=package_id AND organization_id=org;
    SELECT * INTO STRICT orig FROM accounting.entry WHERE id=p.late_entry_id AND organization_id=org;
    FOR pool IN
      SELECT DISTINCT l.account_code,l.dimensions->>'warehouse' AS warehouse,l.dimensions->>'sku' AS sku
      FROM jsonb_array_elements(p.calculation->'source_apportionment') j(item)
      JOIN accounting.line l ON l.id=(j.item->>'source_line_id')::integer
      WHERE (j.item->>'amount_byn')::numeric>0
    LOOP
      earlier := earlier||accounting.fifo_reversal_destinations(org,orig.posting_date,orig.id,
          pool.account_code,pool.warehouse,pool.sku,'fifo',p.calculation->'source_apportionment',NULL);
      later := later||accounting.fifo_reversal_destinations(org,cutoff,before_entry,
          pool.account_code,pool.warehouse,pool.sku,'fifo','[]'::jsonb,orig.id);
    END LOOP;

    expected := expected||coalesce((
      SELECT jsonb_agg(jsonb_build_object(
        'kind',CASE WHEN l.account_code ~ '^18([.]|$)' THEN 'vat' ELSE 'period' END,
        'source_entry_id',l.entry_id,'source_line_id',l.id,'credit_byn',l.amount))
      FROM (SELECT * FROM accounting.line WHERE entry_id=orig.id ORDER BY id DESC
              OFFSET 1 LIMIT jsonb_array_length(p.command #> '{accounts,excluded_costs}')) l
    ),'[]'::jsonb);

    FOR event IN
      SELECT item FROM jsonb_array_elements(earlier) j(item)
        WHERE item->>'kind'<>'inventory' AND (item->>'delta_byn')::numeric<>0
      UNION ALL
      SELECT item||jsonb_build_object('delta_byn',-(item->>'delta_byn')::numeric)
        FROM jsonb_array_elements(later) j(item) WHERE (item->>'delta_byn')::numeric<>0
    LOOP
      delta := (event->>'delta_byn')::numeric;
      IF delta<=0 OR event->>'kind' NOT IN ('entry','inventory') THEN
        RAISE EXCEPTION 'FIFO reversal requires exact positive acquisition or sale destinations';
      END IF;
      IF event->>'kind'='inventory' THEN
        expected := expected||jsonb_build_object('kind','inventory','source_entry_id',event->'source_entry_id',
          'source_line_id',event->'source_line_id','acquisition_entry_id',event->'source_entry_id',
          'acquisition_line_id',event->'source_line_id','credit_byn',delta);
        CONTINUE;
      END IF;

      returned := accounting.fifo_reversal_return_shares(org,orig.id,(event->>'shipment_credit_line_id')::integer,
                                                            cutoff,before_entry,event);
      SELECT coalesce(sum((item->>'credit_byn')::numeric),0) INTO returned_amount
        FROM jsonb_array_elements(returned) j(item);
      IF returned_amount>delta THEN RAISE EXCEPTION 'FIFO reversal returns exceed their sale share'; END IF;
      expected := expected||returned;
      IF returned_amount=delta THEN CONTINUE; END IF;
      SELECT l.id INTO STRICT source_line FROM accounting.line l WHERE l.entry_id=(event->>'identity')::integer
        AND l.side='debit' AND l.account_code=event->>'account' AND l.dimensions::jsonb=event->'dimensions'
        AND (event->>'shipment_credit_line_id' IS NULL OR l.id=(SELECT max(previous.id) FROM accounting.line previous
           WHERE previous.entry_id=l.entry_id AND previous.id<(event->>'shipment_credit_line_id')::integer));
      expected := expected||jsonb_build_object('kind','sold','source_entry_id',event->'identity',
        'source_line_id',source_line,'acquisition_entry_id',event->'source_entry_id',
        'acquisition_line_id',event->'source_line_id','shipment_credit_line_id',event->'shipment_credit_line_id',
        'credit_byn',delta-returned_amount);
    END LOOP;

    IF EXISTS (
      WITH key_fields AS (
        SELECT * FROM jsonb_to_recordset(expected) d(kind text,source_entry_id integer,source_line_id integer,
          acquisition_entry_id integer,acquisition_line_id integer,shipment_credit_line_id integer,credit_byn numeric)
      ), submitted AS (
        SELECT * FROM jsonb_to_recordset(provided) d(kind text,source_entry_id integer,source_line_id integer,
          acquisition_entry_id integer,acquisition_line_id integer,shipment_credit_line_id integer,credit_byn numeric)
      )
      (SELECT * FROM key_fields EXCEPT ALL SELECT * FROM submitted)
      UNION ALL
      (SELECT * FROM submitted EXCEPT ALL SELECT * FROM key_fields)
    ) THEN RAISE EXCEPTION 'FIFO reversal amounts differ from independent ledger replay'; END IF;
END $verify$;

CREATE FUNCTION accounting.verify_fifo_reversal_amounts(
    org integer, package_id integer, cutoff date, before_entry integer, provided jsonb
) RETURNS void LANGUAGE plpgsql AS $history$
DECLARE prior record;
BEGIN
    FOR prior IN
      WITH RECURSIVE family(package, booked_on, anchor) AS (
        SELECT package_id,cutoff,before_entry
        UNION
        SELECT previous.id,e.posting_date,r.entry_id
        FROM family f JOIN accounting.late_pool_package p ON p.id=f.package AND p.organization_id=org
        JOIN accounting.pool_expense_reversal r ON r.organization_id=org AND r.entry_id<f.anchor
        JOIN accounting.entry e ON e.id=r.entry_id AND e.posting_date<=f.booked_on
        JOIN accounting.late_pool_package previous ON previous.organization_id=org
          AND previous.late_entry_id=r.original_entry_id
        WHERE EXISTS (
          SELECT 1 FROM jsonb_array_elements(p.calculation->'source_apportionment') input(item)
          JOIN accounting.line current_source ON current_source.id=(input.item->>'source_line_id')::integer
          CROSS JOIN LATERAL jsonb_array_elements(previous.calculation->'source_apportionment') older(item)
          JOIN accounting.line previous_source ON previous_source.id=(older.item->>'source_line_id')::integer
          WHERE (current_source.account_code,current_source.dimensions->>'warehouse',current_source.dimensions->>'sku')=
                (previous_source.account_code,previous_source.dimensions->>'warehouse',previous_source.dimensions->>'sku')
        )
      )
      SELECT f.*,r.basis->'lines' AS lines FROM family f
      JOIN accounting.pool_expense_reversal r ON r.entry_id=f.anchor AND r.organization_id=org
      WHERE f.anchor<before_entry ORDER BY f.anchor
    LOOP
      -- The graph contains each predecessor once. Checks run oldest first.
      PERFORM accounting.verify_pool_expense_reversal_structure(prior.anchor);
      PERFORM accounting.compare_fifo_reversal_amounts(org,prior.package,prior.booked_on,prior.anchor,prior.lines);
    END LOOP;
    PERFORM accounting.compare_fifo_reversal_amounts(org,package_id,cutoff,before_entry,provided);
END $history$;
