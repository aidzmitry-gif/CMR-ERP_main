DO $isolation$
BEGIN
  IF current_setting('transaction_isolation')<>'read committed' THEN
    RAISE EXCEPTION 'FIFO split-return downgrade requires read committed isolation';
  END IF;
END
$isolation$;
LOCK TABLE accounting.shipment_return_accounting_receipt,accounting.shipment_return_accounting_line,
           accounting.entry,accounting.line IN ACCESS EXCLUSIVE MODE;
DO $preserve$
BEGIN
  IF EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_receipt WHERE snapshot::jsonb ? 'split_cogs')
     OR EXISTS (SELECT 1 FROM accounting.entry WHERE starts_with(rule_version,'shipment-return-split-v1:'))
     OR EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_line WHERE late_cogs_byn<0) THEN
    RAISE EXCEPTION 'Cannot downgrade with recorded FIFO split-return postings';
  END IF;
END
$preserve$;
DROP TRIGGER guard_final_split_return_line ON accounting.line;
DROP TRIGGER require_split_return_receipt_package ON accounting.shipment_return_accounting_receipt;
DROP TRIGGER require_split_return_entry_package ON accounting.entry;
DROP TRIGGER guard_split_return_line_negative ON accounting.shipment_return_accounting_line;
DROP FUNCTION accounting.guard_final_split_return_line();
DROP FUNCTION accounting.require_split_return_receipt_package();
DROP FUNCTION accounting.require_split_return_entry_package();
DROP FUNCTION accounting.guard_split_return_line_negative();
DROP FUNCTION accounting.verify_split_return_journal(integer);
DROP FUNCTION accounting.shipment_return_split_groups(integer,integer,text,text,jsonb,date,integer);
DROP FUNCTION accounting.split_return_group_boundary(jsonb,numeric,numeric,text);
ALTER TABLE accounting.shipment_return_accounting_line DROP CONSTRAINT ck_return_line_cost_signed_0306;
ALTER TABLE accounting.shipment_return_accounting_line
  ADD CONSTRAINT ck_shipment_return_accounting_line_return_accounting_li_090f CHECK (
    quantity>0 AND quantity<1000000000000 AND restored_cost_byn>0
    AND original_cogs_byn>=0 AND late_cogs_byn>=0
    AND restored_cost_byn=original_cogs_byn+late_cogs_byn
  );
