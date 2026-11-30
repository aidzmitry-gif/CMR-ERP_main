CREATE FUNCTION accounting.foreign_service_return_history(
    ship wms.physical_shipment_act, shipment accounting.shipment_accounting_receipt,
    currency_code text, performed date, current_entry integer, last_shipment_page integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $history$
DECLARE
    intake wms.shipment_return_intake;
    receipt accounting.shipment_return_accounting_receipt;
    entry accounting.entry;
    basis jsonb;
    pages jsonb;
    page jsonb;
    page_number integer;
    receipt_pages integer[];
    facts jsonb := '[]';
    entry_ids integer[] := '{}';
BEGIN
    FOR intake IN SELECT * FROM wms.shipment_return_intake w
        WHERE w.organization_id=ship.organization_id AND w.act_id=ship.id ORDER BY w.id
    LOOP
        SELECT * INTO receipt FROM accounting.shipment_return_accounting_receipt r
        WHERE r.intake_id=intake.id;
        basis := receipt.snapshot::jsonb->'fx_return_basis';
        pages := receipt.snapshot::jsonb->'pages';
        IF NOT FOUND OR receipt.organization_id IS DISTINCT FROM ship.organization_id
           OR receipt.shipment_receipt_id IS DISTINCT FROM shipment.id
           OR receipt.act_digest IS DISTINCT FROM ship.digest
           OR receipt.source_key IS DISTINCT FROM ship.source_key
           OR receipt.intake_request_key IS DISTINCT FROM intake.request_key
           OR receipt.intake_digest IS DISTINCT FROM intake.record_digest
           OR receipt.posting_date<intake.accepted_on OR receipt.posting_date>performed
           OR receipt.anchor_entry_id<=last_shipment_page
           OR (current_entry IS NOT NULL AND receipt.anchor_entry_id>=current_entry)
           OR basis->>'shipment_receipt_basis_digest' IS DISTINCT FROM shipment.basis_digest
           OR basis->'settlement'->>'invoice_ref' IS DISTINCT FROM 'sales:document:'||ship.document_id
           OR basis->'settlement'->>'currency' IS DISTINCT FROM currency_code
           OR accounting.financial_sha(basis) IS DISTINCT FROM receipt.basis_digest
           OR accounting.financial_sha(jsonb_build_object(
               'snapshot',receipt.snapshot::jsonb,'request_digest',receipt.request_digest)) IS DISTINCT FROM receipt.digest
           OR jsonb_typeof(pages) IS DISTINCT FROM 'array' OR jsonb_array_length(pages)=0
           OR (SELECT count(*) FROM accounting.shipment_return_accounting_receipt r WHERE r.intake_id=intake.id)<>1
           OR NOT EXISTS (SELECT 1 FROM accounting.source_control c
               WHERE (c.organization_id,c.source,c.version,c.entry_id)=
                     (receipt.organization_id,receipt.source,1,receipt.anchor_entry_id)) THEN
            RAISE check_violation USING MESSAGE = 'Foreign service requires a posted return for the same shipment';
        END IF;
        page_number := 0;
        receipt_pages := '{}';
        FOR page IN SELECT row FROM jsonb_array_elements(pages) row LOOP
            page_number := page_number+1;
            SELECT * INTO entry FROM accounting.entry e WHERE e.id=(page->>'entry_id')::integer;
            IF NOT FOUND OR entry.organization_id IS DISTINCT FROM receipt.organization_id
               OR entry.operation IS DISTINCT FROM 'customer_return'
               OR entry.source_version<>1 OR entry.correction_of IS NOT NULL OR entry.opening
               OR entry.source IS DISTINCT FROM (receipt.source ||
                   CASE WHEN page_number=1 THEN '' ELSE ':part:'||page_number END)
               OR (page_number=1 AND entry.id<>receipt.anchor_entry_id)
               OR entry.id<=last_shipment_page OR (current_entry IS NOT NULL AND entry.id>=current_entry)
               OR entry.posting_date IS DISTINCT FROM receipt.posting_date
               OR entry.rule_version IS DISTINCT FROM 'fx-return-v1:'||receipt.basis_digest
               OR entry.digest IS DISTINCT FROM page->>'digest'
               OR entry.digest IS DISTINCT FROM accounting.financial_sha(page->'posting')
               OR accounting.posting_body_projection(accounting.financial_posting_body(entry.id),false)
                  IS DISTINCT FROM accounting.posting_body_projection(page->'posting',false) THEN
                RAISE check_violation USING MESSAGE = 'Foreign service requires the sealed return journal';
            END IF;
            receipt_pages := array_append(receipt_pages,entry.id);
        END LOOP;
        IF (SELECT count(*) FROM accounting.entry e WHERE e.organization_id=receipt.organization_id
            AND (e.source=receipt.source OR starts_with(e.source,receipt.source||':part:')))<>page_number THEN
            RAISE check_violation USING MESSAGE = 'Foreign service return journal has extra entries';
        END IF;
        entry_ids := entry_ids || receipt_pages;
        facts := facts || jsonb_build_array(jsonb_build_object('receipt_id',receipt.id,'intake_id',intake.id,
            'entry_id',receipt.anchor_entry_id,'entry_ids',receipt_pages,'digest',receipt.digest,
            'date',receipt.posting_date));
    END LOOP;
    RETURN jsonb_build_object('facts',facts,'entry_ids',entry_ids);
END;
$history$;
