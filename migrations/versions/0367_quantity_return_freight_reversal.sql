-- The value-only reversal has an immutable line at the same ordinal in the
-- signed basis and in the journal. It is not an acquisition with quantity.
CREATE VIEW accounting.quantity_return_freight_reversal_evidence AS
SELECT p.organization_id, v.admission_line_id, v.value_line_id, p.late_entry_id AS value_entry_id,
       e.id AS reversal_entry_id, e.posting_date AS reversal_date, credit.id AS reversal_line_id
FROM accounting.return_freight_value_link v
JOIN accounting.late_pool_package p ON p.id=v.package_id
JOIN accounting.line debit ON debit.id=v.value_line_id AND debit.entry_id=p.late_entry_id
  AND debit.side='debit' AND debit.quantity IS NULL AND debit.category='asset' AND debit.currency='BYN'
JOIN accounting.pool_expense_reversal r ON r.original_entry_id=p.late_entry_id AND r.organization_id=p.organization_id
JOIN accounting.entry e ON e.id=r.entry_id AND e.organization_id=r.organization_id
  AND e.operation='pool_expense_reversal' AND e.correction_of=p.late_entry_id
CROSS JOIN LATERAL jsonb_array_elements(r.basis->'lines') WITH ORDINALITY j(item,n)
JOIN LATERAL (
    SELECT l.* FROM accounting.line l WHERE l.entry_id=e.id ORDER BY l.id OFFSET j.n-1 LIMIT 1
) credit ON credit.side='credit' AND credit.quantity IS NULL AND credit.category='asset' AND NOT credit.cash
  AND credit.currency='BYN' AND credit.account_code=debit.account_code AND credit.amount=debit.amount
  AND credit.dimensions::jsonb=debit.dimensions::jsonb
WHERE r.basis->>'method'='signed_fifo' AND j.item->>'kind'='return_inventory'
  AND j.item->>'side'='credit' AND (j.item->>'amount_byn')::numeric=credit.amount
  AND j.item->'admission_line_id'=to_jsonb(v.admission_line_id)
  AND j.item->'source_entry_id'=to_jsonb(p.late_entry_id) AND j.item->'source_line_id'=to_jsonb(v.value_line_id)
  AND j.item->>'account'=credit.account_code AND j.item->'dimensions'=credit.dimensions::jsonb;

CREATE FUNCTION accounting.active_quantity_return_freight(
    org integer, admission integer, cutoff date, before_token integer
) RETURNS TABLE(value_entry_id integer,value_line_id integer) LANGUAGE sql STABLE AS $active$
    SELECT e.id,v.value_line_id
    FROM accounting.return_freight_value_link v
    JOIN accounting.late_pool_package p ON p.id=v.package_id AND p.organization_id=org
    JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=org
    WHERE v.admission_line_id=admission AND e.posting_date<=cutoff
      AND (before_token IS NULL OR e.id<before_token)
      AND NOT EXISTS (
        SELECT 1 FROM accounting.quantity_return_freight_reversal_evidence undo
        WHERE undo.organization_id=org AND undo.value_line_id=v.value_line_id AND undo.admission_line_id=admission
          AND undo.reversal_date<=cutoff AND (before_token IS NULL OR undo.reversal_entry_id<before_token)
      );
$active$;

CREATE FUNCTION accounting.assert_quantity_return_freight_stock(
    org integer, package_key integer, expense_id integer, d jsonb, cutoff date, before_token integer
) RETURNS void LANGUAGE plpgsql STABLE AS $stock$
DECLARE admission integer := (d->>'admission_line_id')::integer; origin jsonb;
BEGIN
  origin := accounting.read_quantity_return_reporting_source(org,admission,cutoff,before_token);
  IF (origin->'account'=d->'account' AND origin->'inventory_dimensions'=d->'dimensions'
      AND (origin->>'registration_token')::integer<expense_id
      AND EXISTS (
        SELECT 1 FROM accounting.return_freight_value_link link
        JOIN accounting.line value_line ON value_line.id=link.value_line_id AND value_line.entry_id=expense_id
        WHERE link.package_id=package_key AND link.admission_line_id=admission
          AND value_line.amount=(d->>'delta_byn')::numeric AND value_line.side='debit' AND value_line.quantity IS NULL
          AND value_line.account_code=d->>'account' AND value_line.dimensions::jsonb=d->'dimensions'
      )
  ) IS NOT TRUE THEN RAISE EXCEPTION 'Quantity return freight reversal requires its verified receipt and value line'; END IF;
  IF EXISTS (
      SELECT 1 FROM accounting.quantity_return_shipment_credit_history(org,admission,before_token) h
      WHERE h.entry_id>expense_id
  ) OR EXISTS (
      SELECT 1 FROM wms.physical_shipment_act act
      CROSS JOIN LATERAL jsonb_array_elements(act.snapshot::jsonb->'lines') physical
      CROSS JOIN LATERAL jsonb_array_elements(physical->'origin_slices') slice
      LEFT JOIN accounting.shipment_accounting_receipt s ON s.organization_id=act.organization_id
        AND s.source='wms:physical-shipment:'||act.organization_id||':'||act.source_key
      WHERE act.organization_id=org
        AND (s.anchor_entry_id IS NULL AND before_token IS NULL
             OR s.anchor_entry_id>expense_id AND (before_token IS NULL OR s.anchor_entry_id<before_token))
        AND slice->'receipt_line_id'=origin->'receipt_line_id'
        AND slice->'source_movement_id'=origin->'source_movement_id'
  ) OR coalesce((
      SELECT sum(h.quantity) FROM accounting.quantity_return_shipment_credit_history(org,admission,expense_id) h
  ),0)>=(origin->>'quantity')::numeric THEN
    RAISE EXCEPTION 'The quantity return moved after valuation or is no longer in stock';
  END IF;
END $stock$;
