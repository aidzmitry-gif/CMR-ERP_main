-- Extend only the permitted VAT calculation; retain all whole-act protections.
DO $migration$
DECLARE definition text; prior text; next_value text; patch record;
BEGIN
  IF EXISTS (SELECT FROM accounting.shipment_accounting_receipt
       WHERE command->>'vat_rounding'='frozen_invoice_cumulative_gross_v1') THEN
    RAISE EXCEPTION 'Cannot downgrade posted frozen shipment history; restore a verified backup instead';
  END IF;
  FOR patch IN SELECT * FROM (VALUES
    ('accounting.validate_shipment_costs(integer)', $old$r.command->>'vat_rounding' IS DISTINCT FROM 'commercial_line_half_up'$old$, $new$(r.command->>'vat_rounding' IN ('commercial_line_half_up','frozen_invoice_cumulative_gross_v1')) IS NOT TRUE$new$),
    ('accounting.validate_shipment_receipt(integer)', $old$OR ((c->>'net_amount')::numeric>0 AND (c->>'net_amount')::numeric<1000000000000000000) IS NOT TRUE$old$, $new$OR (CASE WHEN (r.command->>'vat_rounding') IS NOT DISTINCT FROM 'frozen_invoice_cumulative_gross_v1' THEN
        (c->>'net_amount' ~ '^[0-9]{1,18}([.][0-9]{1,2})?$') AND jsonb_typeof(c->'vat_amount')='string'
        AND (c->>'vat_amount' ~ '^[0-9]{1,18}([.][0-9]{1,2})?$')
      ELSE ((c->>'net_amount')::numeric>0 AND (c->>'net_amount')::numeric<1000000000000000000) END) IS NOT TRUE$new$),
    ('accounting.validate_shipment_receipt(integer)', $old$  IF EXISTS (
    WITH commercial AS (
      SELECT c, round((c->>'net_amount')::numeric*(c->>'vat_rate')::numeric/100,2) AS vat,$old$, $new$  IF (r.command->>'vat_rounding') IS NOT DISTINCT FROM 'frozen_invoice_cumulative_gross_v1' AND EXISTS (
    WITH command_lines AS (
      SELECT (c->>'line_no')::integer AS line_no,(c->>'net_amount')::numeric AS net_byn,
             (c->>'vat_amount')::numeric AS vat_byn,(c->>'vat_rate')::numeric AS vat_rate
      FROM jsonb_array_elements(r.command::jsonb->'commercial_lines') c
    )
    SELECT 1 FROM command_lines i
    FULL JOIN accounting.frozen_shipment_commercial(r.organization_id,a.id) f USING (line_no)
    WHERE (i.net_byn,i.vat_byn,i.vat_rate) IS DISTINCT FROM (f.net_byn,f.vat_byn,f.vat_rate)
  ) THEN RAISE EXCEPTION 'Shipment commercial amounts differ from the exact issued invoice'; END IF;
  IF EXISTS (
    WITH commercial AS (
      SELECT c, CASE WHEN (r.command->>'vat_rounding') IS NOT DISTINCT FROM 'frozen_invoice_cumulative_gross_v1' THEN (c->>'vat_amount')::numeric
        ELSE round((c->>'net_amount')::numeric*(c->>'vat_rate')::numeric/100,2) END AS vat,$new$)
  ) AS changes(signature, after_value, before_value) LOOP
    definition:=pg_get_functiondef(patch.signature::regprocedure);
    prior:=patch.before_value;
    next_value:=patch.after_value;
    IF cardinality(string_to_array(definition,prior))<>2 THEN
      RAISE EXCEPTION 'Unexpected shipment guard definition for %',patch.signature;
    END IF;
    EXECUTE replace(definition,prior,next_value);
  END LOOP;
END $migration$;
