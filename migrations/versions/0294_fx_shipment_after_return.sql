DO $install$
DECLARE
  original text := pg_get_functiondef('accounting.verify_fx_shipment_history(integer,integer,jsonb,text)'::regprocedure);
  guard constant text := E'  IF EXISTS (\n    SELECT 1 FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id';
  return_validator text := pg_get_functiondef('accounting.validate_fx_return_package(integer)'::regprocedure);
  old_signature constant text := 'accounting.validate_fx_return_package(receipt_key integer)';
  new_signature constant text := 'accounting.validate_fx_return_package(receipt_key integer, lock_organization boolean)';
  lock_row constant text := '  PERFORM 1 FROM accounting.organization WHERE id=r.organization_id FOR UPDATE;';
BEGIN
  IF cardinality(string_to_array(original,guard))<>2
     OR strpos(original,'-- Begin verified foreign shipment return history')<>0
     OR cardinality(string_to_array(return_validator,old_signature))<>2
     OR cardinality(string_to_array(return_validator,lock_row))<>2 THEN
    RAISE EXCEPTION 'Unexpected foreign shipment history baseline';
  END IF;
  -- The existing insert trigger keeps its organization lock. Shipment review
  -- independently checks the finalized history in a read-only transaction.
  EXECUTE replace(replace(return_validator,old_signature,new_signature),lock_row,
      E'  IF lock_organization THEN\n'||lock_row||E'\n  END IF;');
  EXECUTE $wrapper$CREATE OR REPLACE FUNCTION accounting.validate_fx_return_package(receipt_key integer)
    RETURNS void LANGUAGE sql AS $$ SELECT accounting.validate_fx_return_package(receipt_key, true) $$;$wrapper$;
  EXECUTE replace(original,guard,$returns$  -- Begin verified foreign shipment return history
  DECLARE
    settled_return record;
  BEGIN
    FOR settled_return IN
      SELECT r.id, ARRAY(
        SELECT (page.value->>'entry_id')::integer
        FROM jsonb_array_elements(r.snapshot::jsonb->'pages') page(value)
      ) AS page_ids
      FROM accounting.shipment_return_accounting_receipt r
      JOIN accounting.shipment_accounting_receipt s
        ON (s.id,s.organization_id)=(r.shipment_receipt_id,r.organization_id)
      JOIN accounting.source_control c
        ON (c.organization_id,c.source,c.version,c.entry_id)=(r.organization_id,r.source,1,r.anchor_entry_id)
        AND c.month=to_char(r.posting_date,'YYYY-MM')
      WHERE r.organization_id=org AND s.anchor_entry_id=ANY(allowed_entries)
        AND s.source IS DISTINCT FROM current_source
        AND s.command->>'format'='fx-shipment-v1'
        AND s.snapshot->'fx_basis'->'valuation'->>'invoice_id'=act.document_id::text
        AND s.snapshot->'fx_basis'->'valuation'->>'invoice_version'=act.document_version::text
        AND s.snapshot->'fx_basis'->'valuation'->>'invoice_sha256'=act.content_sha256
        AND r.posting_date<=act.operation_date AND r.anchor_entry_id>s.anchor_entry_id
        AND r.snapshot->'fx_return_basis'->'settlement'->>'invoice_ref'='sales:document:'||act.document_id
        AND r.snapshot->'fx_return_basis'->'settlement'->>'currency'=review->>'currency'
        AND (r.snapshot->'fx_return_basis'->'settlement'->>'debt_reduction_original')::numeric>0
      ORDER BY r.anchor_entry_id
    LOOP
      PERFORM accounting.validate_fx_return_package(settled_return.id, false);
      IF EXISTS (SELECT 1 FROM accounting.entry WHERE correction_of=ANY(settled_return.page_ids)) THEN
        RAISE EXCEPTION 'Foreign shipment requires reconciliation of a corrected return';
      END IF;
      allowed_entries := allowed_entries||settled_return.page_ids;
    END LOOP;
  END;
  -- End verified foreign shipment return history
$returns$||guard);
END
$install$;
