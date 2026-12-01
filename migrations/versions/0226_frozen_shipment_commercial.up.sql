-- Independent book-side calculation for the exact immutable invoice and act.
-- Amounts are in BYN. This function does not create or authorize ledger entries.
CREATE FUNCTION accounting.frozen_shipment_commercial(org integer, act_key integer)
RETURNS TABLE(line_no integer, net_byn numeric, vat_byn numeric, gross_byn numeric, vat_rate numeric)
LANGUAGE plpgsql STABLE AS $$
DECLARE
  act wms.physical_shipment_act;
  invoice sales.deal_document;
  issue sales.invoice_issuance_receipt;
  frozen jsonb;
  physical record;
  line_snapshot jsonb;
  qty numeric; line_net numeric; line_vat numeric; line_gross numeric;
  prior_gross numeric; now_gross numeric; prior_net numeric; now_net numeric;
  current_count integer:=0;
BEGIN
  SELECT * INTO act FROM wms.physical_shipment_act a WHERE a.id=act_key AND a.organization_id=org;
  SELECT * INTO invoice FROM sales.deal_document d WHERE d.id=act.document_id AND d.kind='invoice';
  SELECT * INTO issue FROM sales.invoice_issuance_receipt i
   WHERE i.document_id=invoice.id AND i.organization_id=org AND i.deal_id=invoice.deal_id;
  IF issue.document_id IS NULL OR issue.content_sha256 IS DISTINCT FROM act.content_sha256
     OR issue.document_version IS DISTINCT FROM act.document_version
     OR invoice.content_sha256 IS DISTINCT FROM issue.content_sha256
     OR invoice.version IS DISTINCT FROM issue.document_version OR invoice.issued_at IS NULL
     OR (invoice.snapshot_json->>'organization_id')::integer IS DISTINCT FROM org
     OR invoice.snapshot_json->>'currency' IS DISTINCT FROM 'BYN'
     OR jsonb_typeof(invoice.snapshot_json::jsonb->'lines') IS DISTINCT FROM 'array' THEN
    RAISE EXCEPTION 'Frozen shipment requires its exact issued BYN invoice';
  END IF;
  frozen:=invoice.snapshot_json::jsonb->'lines';
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(frozen) l
      WHERE (l->>'line_no' ~ '^[1-9][0-9]*$') IS NOT TRUE
         OR l->>'currency' IS DISTINCT FROM 'BYN'
         OR (l->>'qty' ~ '^[0-9]+([.][0-9]{1,2})?$') IS NOT TRUE
         OR (l->>'net' ~ '^[0-9]+([.][0-9]{1,2})?$') IS NOT TRUE
         OR (l->>'tax' ~ '^[0-9]+([.][0-9]{1,2})?$') IS NOT TRUE
         OR (l->>'total' ~ '^[0-9]+([.][0-9]{1,2})?$') IS NOT TRUE
         OR (l->>'vat_rate' ~ '^[0-9]+([.][0-9]{1,4})?$') IS NOT TRUE) THEN
    RAISE EXCEPTION 'Frozen invoice lines have invalid values';
  END IF;
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(frozen) l GROUP BY (l->>'line_no')::integer HAVING count(*)>1)
     OR EXISTS (SELECT 1 FROM jsonb_array_elements(frozen) l
       WHERE (l->>'qty')::numeric<=0 OR (l->>'net')::numeric+(l->>'tax')::numeric<>(l->>'total')::numeric
          OR (l->>'vat_rate')::numeric>100)
     OR (SELECT sum((l->>'total')::numeric) FROM jsonb_array_elements(frozen) l) IS DISTINCT FROM invoice.amount THEN
    RAISE EXCEPTION 'Frozen invoice quantities or amounts are inconsistent';
  END IF;
  IF EXISTS (SELECT 1 FROM wms.physical_shipment_act a
              WHERE a.organization_id=org AND a.document_id=invoice.id AND a.id<=act_key
              AND (a.document_version IS DISTINCT FROM issue.document_version
                   OR a.content_sha256 IS DISTINCT FROM issue.content_sha256)) THEN
    RAISE EXCEPTION 'Shipment history refers to another invoice version';
  END IF;
  FOR physical IN
    SELECT p.line_no AS invoice_line, min(p.sku_code) AS sku, count(DISTINCT p.sku_code) AS sku_count,
           sum(p.qty) FILTER (WHERE a.id=act_key) AS current_qty,
           coalesce(sum(p.qty) FILTER (WHERE a.id<act_key),0) AS previous_qty
      FROM wms.physical_shipment_act a JOIN wms.physical_shipment_line p ON p.act_id=a.id
     WHERE a.organization_id=org AND a.document_id=invoice.id AND a.id<=act_key
     GROUP BY p.line_no ORDER BY p.line_no
  LOOP
    SELECT l INTO line_snapshot FROM jsonb_array_elements(frozen) l
       WHERE (l->>'line_no')::integer=physical.invoice_line;
    qty:=(line_snapshot->>'qty')::numeric;
    IF physical.sku_count<>1 OR physical.sku IS DISTINCT FROM line_snapshot->>'sku_code'
       OR physical.previous_qty+coalesce(physical.current_qty,0)>qty THEN
      RAISE EXCEPTION 'Frozen invoice does not cover its physical shipment history';
    END IF;
    IF physical.current_qty IS NULL THEN CONTINUE; END IF;
    line_net:=(line_snapshot->>'net')::numeric*100;
    line_vat:=(line_snapshot->>'tax')::numeric*100;
    line_gross:=line_net+line_vat;
    -- Use integer quotient for exact ties, independently of the Python calculator.
    prior_gross:=div(2*line_gross*physical.previous_qty+qty,2*qty);
    now_gross:=div(2*line_gross*(physical.previous_qty+physical.current_qty)+qty,2*qty);
    prior_net:=CASE WHEN line_gross=0 THEN 0 ELSE div(2*line_net*prior_gross+line_gross,2*line_gross) END;
    now_net:=CASE WHEN line_gross=0 THEN 0 ELSE div(2*line_net*now_gross+line_gross,2*line_gross) END;
    line_no:=physical.invoice_line;
    net_byn:=(now_net-prior_net)/100;
    gross_byn:=(now_gross-prior_gross)/100;
    vat_byn:=gross_byn-net_byn;
    vat_rate:=(line_snapshot->>'vat_rate')::numeric;
    current_count:=current_count+1;
    RETURN NEXT;
  END LOOP;
  IF current_count=0 THEN RAISE EXCEPTION 'Frozen shipment has no physical invoice lines'; END IF;
END $$;
