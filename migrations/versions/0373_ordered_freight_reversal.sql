CREATE FUNCTION accounting.has_ordered_freight_returns(
    org integer, expense integer, cutoff date, before_entry integer, after_date date DEFAULT NULL
) RETURNS boolean LANGUAGE sql STABLE AS $has$
  SELECT EXISTS (
    SELECT 1 FROM accounting.shipment_return_accounting_receipt h
    CROSS JOIN LATERAL jsonb_array_elements(h.snapshot::jsonb->'late_cost_attribution') trace
    CROSS JOIN LATERAL jsonb_array_elements(trace->'sources') expense_fact(item)
    WHERE h.organization_id=org AND h.posting_date<=cutoff AND h.anchor_entry_id<before_entry
      AND (after_date IS NULL OR h.posting_date>after_date)
      AND trace->>'physical_freight_basis'='ordered_receipt_cost_v1'
      AND expense_fact.item->'expense_entry_id'=to_jsonb(expense)
  )
$has$;

CREATE FUNCTION accounting.ordered_freight_reversal_facts(
    org integer, expense integer, cutoff date, before_entry integer
) RETURNS jsonb LANGUAGE plpgsql AS $facts$
DECLARE package accounting.late_pool_package; original accounting.entry; returned record;
        verified_source jsonb; acquisition jsonb; credit record; checked jsonb; result jsonb := '[]';
        start_quantity numeric; end_quantity numeric; full_quantity numeric;
        earlier_cost numeric; later_cost numeric; adjustment numeric;
BEGIN
  IF accounting.has_ordered_freight_returns(org,expense,'infinity'::date,before_entry,cutoff) THEN
    RAISE EXCEPTION 'Ordered freight reversal date precedes a registered return';
  END IF;
  IF NOT accounting.has_ordered_freight_returns(org,expense,cutoff,before_entry) THEN RETURN result; END IF;
  SELECT * INTO STRICT original FROM accounting.entry WHERE organization_id=org AND id=expense;
  SELECT * INTO STRICT package FROM accounting.late_pool_package WHERE organization_id=org AND late_entry_id=expense;
  IF EXISTS (
    SELECT 1 FROM accounting.late_pool_package other
    JOIN accounting.entry e ON e.id=other.late_entry_id AND e.organization_id=org
    CROSS JOIN LATERAL jsonb_array_elements(package.calculation->'source_apportionment') origin
    JOIN LATERAL jsonb_array_elements(other.calculation->'source_apportionment') later
      ON (origin->'source_entry_id',origin->'source_line_id')=(later->'source_entry_id',later->'source_line_id')
    WHERE other.organization_id=org AND (e.posting_date,e.id)>(original.posting_date,original.id)
      AND e.id<before_entry AND (later->>'amount_byn')::numeric<>0
      AND NOT EXISTS (
        SELECT 1 FROM accounting.pool_expense_reversal r
        JOIN accounting.entry rev ON rev.id=r.entry_id AND rev.organization_id=org
        WHERE r.organization_id=org AND r.original_entry_id=e.id
          AND rev.id<before_entry AND rev.posting_date<=cutoff
      )
  ) THEN
    RAISE EXCEPTION 'Reverse the latest active ordered freight first';
  END IF;
  FOR returned IN
    SELECT h.id AS return_id,l.quality_line_id,l.accounting_entry_id,l.accounting_line_id,l.quantity,
           stock.account_code AS account,l.warehouse,l.sku_code,trace,expense_fact.item AS expense_source
    FROM accounting.shipment_return_accounting_receipt h
    CROSS JOIN LATERAL jsonb_array_elements(h.snapshot::jsonb->'late_cost_attribution') trace
    CROSS JOIN LATERAL jsonb_array_elements(trace->'sources') expense_fact(item)
    JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
      AND l.quality_line_id=(trace->>'quality_line_id')::integer
    JOIN accounting.line stock ON stock.id=l.accounting_line_id AND stock.entry_id=l.accounting_entry_id
      AND stock.side='debit' AND stock.category='asset' AND stock.quantity=l.quantity
    WHERE h.organization_id=org AND h.posting_date<=cutoff AND h.anchor_entry_id<before_entry
      AND trace->>'physical_freight_basis'='ordered_receipt_cost_v1'
      AND expense_fact.item->'expense_entry_id'=to_jsonb(expense)
    ORDER BY h.posting_date,h.anchor_entry_id,l.id
  LOOP
    PERFORM accounting.verify_split_return_journal(returned.return_id);
    checked := accounting.verify_direct_freight_return(returned.return_id,returned.quality_line_id);
    IF checked IS NULL THEN RAISE EXCEPTION 'Ordered freight requires independently verified return shares'; END IF;
    SELECT value INTO STRICT verified_source FROM jsonb_array_elements(checked->'sources') value
      WHERE value->'expense_entry_id'=to_jsonb(expense);
    IF returned.expense_source IS DISTINCT FROM verified_source THEN
      RAISE EXCEPTION 'Ordered freight source has changed';
    END IF;
    SELECT value INTO STRICT acquisition FROM jsonb_array_elements(package.calculation->'source_apportionment') value
      WHERE (value->'receipt_id',value->'version',value->'line_number')=
            (verified_source->'receipt_id',verified_source->'receipt_version',verified_source->'receipt_line_number');
    SELECT id,entry_id INTO STRICT credit FROM (
      SELECT c.*,row_number() OVER (ORDER BY c.id) AS position FROM accounting.line c
      JOIN accounting.entry e ON e.id=c.entry_id AND e.organization_id=org AND e.operation='inventory_sale'
      WHERE c.entry_id=(verified_source->>'shipment_entry_id')::integer
    ) candidate
    WHERE position=(verified_source->>'shipment_inventory_line')::integer AND side='credit' AND category='asset'
      AND account_code=returned.account AND quantity>0;
    start_quantity := (returned.trace->>'previous_return_quantity')::numeric;
    end_quantity := start_quantity+returned.quantity;
    full_quantity := (checked->>'full_quantity')::numeric;
    earlier_cost := (verified_source->>'before_cogs_byn')::numeric*100;
    later_cost := (verified_source->>'after_cogs_byn')::numeric*100;
    adjustment := (accounting.round_itemized_cost(later_cost,end_quantity,full_quantity)
                  -accounting.round_itemized_cost(later_cost,start_quantity,full_quantity)
                  -accounting.round_itemized_cost(earlier_cost,end_quantity,full_quantity)
                  +accounting.round_itemized_cost(earlier_cost,start_quantity,full_quantity))/100;
    result := result||jsonb_build_object(
      'source_entry_id',returned.accounting_entry_id,'source_line_id',returned.accounting_line_id,
      'amount_byn',-adjustment,'account',returned.account,'warehouse',returned.warehouse,'sku',returned.sku_code,
      'acquisition_entry_id',acquisition->'source_entry_id','acquisition_line_id',acquisition->'source_line_id',
      'shipment_entry_id',credit.entry_id,'shipment_credit_line_id',credit.id);
  END LOOP;
  IF jsonb_array_length(result)=0 OR EXISTS (
      SELECT 1 FROM jsonb_array_elements(result) item GROUP BY item->'source_line_id' HAVING count(*)<>1
  ) THEN RAISE EXCEPTION 'Ordered freight reversal must cover exact return debits once'; END IF;
  RETURN result;
END $facts$;
