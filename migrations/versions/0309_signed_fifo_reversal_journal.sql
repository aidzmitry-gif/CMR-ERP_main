CREATE FUNCTION accounting.requires_signed_fifo_reversal(calculation jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $requires$
  SELECT EXISTS (
    SELECT 1 FROM jsonb_array_elements(calculation->'destinations') d(item)
    WHERE d.item->>'kind'='shipment_split'
  )
$requires$;

CREATE OR REPLACE FUNCTION accounting.verify_pool_expense_reversal(target integer)
RETURNS void LANGUAGE plpgsql AS $verify$
DECLARE r accounting.pool_expense_reversal; p accounting.late_pool_package; booked date;
BEGIN
  PERFORM accounting.verify_pool_expense_reversal_structure(target);
  SELECT * INTO STRICT r FROM accounting.pool_expense_reversal WHERE entry_id=target;
  SELECT * INTO STRICT p FROM accounting.late_pool_package
    WHERE organization_id=r.organization_id AND late_entry_id=r.original_entry_id;
  SELECT posting_date INTO STRICT booked FROM accounting.entry WHERE id=target;
  PERFORM accounting.verify_fifo_reversal_amounts(r.organization_id,p.id,booked,target,r.basis->'lines');
END
$verify$;
