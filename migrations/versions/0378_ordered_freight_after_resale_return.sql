CREATE FUNCTION accounting.ordered_freight_resale_return_line(
    org integer, through_date date, before_entry integer, sale_key integer, sale_credit integer,
    source_entry integer, source_line integer, delta numeric
) RETURNS jsonb LANGUAGE plpgsql AS $basis$
DECLARE source accounting.line; child record; adjustment record; origin jsonb; terminal integer;
        proof jsonb; book numeric; matches integer := 0; result jsonb;
BEGIN
  SELECT l.* INTO STRICT source FROM accounting.line l
  JOIN accounting.entry e ON e.id=l.entry_id AND e.organization_id=org AND e.operation='customer_return'
  WHERE l.id=source_line AND l.entry_id=source_entry AND l.side='debit' AND l.quantity>0;
  FOR child IN
    SELECT h.posting_date,h.shipment_receipt_id,l.*
    FROM accounting.shipment_accounting_receipt s
    JOIN accounting.entry sale ON sale.id=sale_key AND sale.organization_id=org
      AND s.source=split_part(sale.source,':part:',1)
    JOIN accounting.shipment_return_accounting_receipt h ON h.organization_id=org AND h.shipment_receipt_id=s.id
    JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=h.id
    WHERE s.organization_id=org AND h.anchor_entry_id<before_entry
      AND (l.warehouse,l.sku_code,l.original_lot)=(source.dimensions->>'warehouse',
           source.dimensions->>'sku',source.dimensions->>'lot')
  LOOP
    matches := matches+1;
    IF matches<>1 OR child.posting_date>through_date OR child.accounting_line_id IS NULL THEN
      RAISE EXCEPTION 'Ordered freight requires a dated and complete resale return';
    END IF;
    PERFORM accounting.verify_monetary_resale_customer_return(child.receipt_id);
    proof := accounting.monetary_resale_return_basis(org,child.shipment_receipt_id,
                  child.line_source,child.receipt_line_id,child.source_movement_id);
    IF (proof->'sale_entry_id'=to_jsonb(sale_key) AND proof->'sale_credit_line_id'=to_jsonb(sale_credit)
        AND proof#>'{origin,entry_id}'=to_jsonb(source_entry) AND proof#>'{origin,line_id}'=to_jsonb(source_line)
        AND child.quantity=(proof->>'full_quantity')::numeric) IS NOT TRUE THEN
      RAISE EXCEPTION 'Ordered freight requires a complete return of the exact later issue';
    END IF;
    SELECT evidence.admission_line_id INTO terminal FROM accounting.monetary_return_admission_evidence evidence
    WHERE evidence.organization_id=org AND evidence.accounting_receipt_id=child.receipt_id
      AND evidence.return_line_id=child.id AND evidence.entry_id=child.accounting_entry_id
      AND evidence.line_id=child.accounting_line_id;
    IF terminal IS NULL THEN RAISE EXCEPTION 'Ordered freight requires admission of the later return'; END IF;
    origin := accounting.unconsumed_monetary_freight_stock(org,terminal,through_date,before_entry);
    IF origin IS NULL OR origin->>'account_code' IS DISTINCT FROM source.account_code THEN
      RAISE EXCEPTION 'Ordered freight requires the exact unconsumed later return';
    END IF;
    book := (origin->>'amount_byn')::numeric;
    FOR adjustment IN
      SELECT e.id AS entry_id,e.posting_date,l.amount,l.side,rev.basis
      FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
      LEFT JOIN accounting.pool_expense_reversal rev ON rev.entry_id=e.id AND rev.organization_id=org
      WHERE e.organization_id=org AND e.id<before_entry AND l.account_code=origin->>'account_code'
        AND l.dimensions::jsonb=origin->'inventory_dimensions' AND l.quantity IS NULL
      ORDER BY e.posting_date,e.id,l.id
    LOOP
      IF adjustment.posting_date>through_date OR NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements(adjustment.basis->'lines') item
        WHERE item->>'kind'='inventory' AND item->'source_entry_id'=origin->'entry_id'
          AND item->'source_line_id'=origin->'line_id'
      ) THEN RAISE EXCEPTION 'Later return has another valuation requiring reconciliation'; END IF;
      PERFORM accounting.verify_pool_expense_reversal(adjustment.entry_id);
      book := book+CASE WHEN adjustment.side='debit' THEN adjustment.amount ELSE -adjustment.amount END;
    END LOOP;
    IF book-delta<0 THEN RAISE EXCEPTION 'Ordered freight exceeds the value of the later return'; END IF;
    result := jsonb_build_object('kind','inventory','source_entry_id',origin->'entry_id',
      'source_line_id',origin->'line_id','account',origin->'account_code','dimensions',origin->'inventory_dimensions',
      'side',CASE WHEN delta>0 THEN 'credit' ELSE 'debit' END,'amount_byn',abs(delta)::numeric(20,2)::text,
      'resale_return',jsonb_build_object('admission_line_id',terminal,'receipt_id',child.receipt_id,
        'quality_line_id',child.quality_line_id,'shipment_credit_line_id',sale_credit));
  END LOOP;
  RETURN result;
END $basis$;

CREATE FUNCTION accounting.verify_current_ordered_resale_return()
RETURNS trigger LANGUAGE plpgsql AS $guard$
DECLARE target jsonb;
BEGIN
  FOR target IN SELECT value FROM jsonb_array_elements(NEW.basis->'lines') WHERE value ? 'resale_return'
  LOOP
    IF accounting.unconsumed_monetary_freight_stock(NEW.organization_id,
         (target#>>'{resale_return,admission_line_id}')::integer,'infinity'::date,NULL) IS NULL THEN
      RAISE EXCEPTION 'Ordered freight reversal requires the later return to remain in stock';
    END IF;
  END LOOP;
  RETURN NULL;
END $guard$;

CREATE CONSTRAINT TRIGGER verify_current_ordered_resale_return
AFTER INSERT ON accounting.pool_expense_reversal DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NEW.basis @? '$.lines[*].resale_return')
EXECUTE FUNCTION accounting.verify_current_ordered_resale_return();
