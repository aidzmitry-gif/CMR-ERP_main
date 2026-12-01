CREATE FUNCTION accounting.foreign_service_shipment_history(
    org integer, inv sales.deal_document, agreement sales.deal_document, performed date,
    sources jsonb, current_entry integer
) RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
    step wms.physical_shipment_act;
    saved accounting.shipment_accounting_receipt;
    posted accounting.entry;
    basis jsonb;
    value jsonb;
    page jsonb;
    rule text;
    page_index integer;
    source_ref text;
    first_day date;
    anchor integer := 0;
    page_ids integer[] := '{}';
    expected_sources jsonb;
    acts jsonb := '[]';
    advance_used numeric := 0;
    advance_book_used numeric := 0;
    goods_gross numeric := 0;
    goods_complete boolean;
BEGIN
    FOR step IN SELECT * FROM wms.physical_shipment_act
        WHERE organization_id=org AND document_id=inv.id ORDER BY id
    LOOP
        first_day := coalesce(first_day,step.operation_date);
        source_ref := 'wms:physical-shipment:'||org||':'||step.source_key;
        SELECT * INTO saved FROM accounting.shipment_accounting_receipt
            WHERE organization_id=org AND source=source_ref;
        basis := saved.snapshot::jsonb->'fx_basis';
        value := basis->'valuation';
        SELECT coalesce(jsonb_agg(row ORDER BY n),'[]') INTO expected_sources
            FROM jsonb_array_elements(sources) WITH ORDINALITY rows(row,n)
            WHERE (row->>'entry_id')::integer<saved.anchor_entry_id AND (row->>'date')::date<=first_day;
        IF saved.id IS NULL OR saved.anchor_entry_id<=anchor
           OR (current_entry IS NOT NULL AND saved.anchor_entry_id>=current_entry)
           OR step.operation_date>performed OR step.document_version<>inv.version
           OR step.content_sha256 IS DISTINCT FROM inv.content_sha256
           OR saved.command->>'format' IS DISTINCT FROM 'fx-shipment-v1'
           OR saved.act_digest IS DISTINCT FROM step.digest
           OR saved.command->>'expected_act_digest' IS DISTINCT FROM step.digest
           OR saved.snapshot::jsonb->'act' IS DISTINCT FROM jsonb_build_object(
                'act_id',step.id,'source_key',step.source_key,'request_hash',step.request_hash,
                'digest',step.digest,'snapshot',step.snapshot)
           OR saved.basis_digest IS DISTINCT FROM accounting.financial_sha(basis)
           OR value->>'invoice_id' IS DISTINCT FROM inv.id::text
           OR value->>'invoice_version' IS DISTINCT FROM inv.version::text
           OR value->>'invoice_sha256' IS DISTINCT FROM inv.content_sha256
           OR value->'advance_sources' IS DISTINCT FROM expected_sources
           OR value->'transaction_basis'->>'contract_id' IS DISTINCT FROM agreement.id::text
           OR value->'transaction_basis'->>'contract_version' IS DISTINCT FROM agreement.version::text
           OR value->'transaction_basis'->>'contract_sha256' IS DISTINCT FROM agreement.content_sha256
           OR jsonb_typeof(saved.snapshot::jsonb->'pages') IS DISTINCT FROM 'array'
           OR jsonb_typeof(basis->'journal_pages') IS DISTINCT FROM 'array'
           OR jsonb_array_length(saved.snapshot::jsonb->'pages')=0
           OR jsonb_array_length(saved.snapshot::jsonb->'pages')<>jsonb_array_length(basis->'journal_pages')
           OR NOT EXISTS (SELECT 1 FROM accounting.source_control c WHERE c.organization_id=org
                AND c.source=source_ref AND c.version=1 AND c.entry_id=saved.anchor_entry_id)
           OR EXISTS (SELECT 1 FROM wms.shipment_return_intake r WHERE r.organization_id=org AND r.act_id=step.id)
        THEN
            RAISE check_violation USING MESSAGE = 'Mixed invoice requires earlier verified shipment and advance receipts';
        END IF;
        anchor := saved.anchor_entry_id;
        rule := 'fx-shipment-v1:'||accounting.financial_sha(
            (basis-'journal_pages')||jsonb_build_object('totals',(basis->'totals')-ARRAY['debit_byn','credit_byn']));
        page_index := 0;
        FOR page IN SELECT row FROM jsonb_array_elements(saved.snapshot::jsonb->'pages') row LOOP
            SELECT * INTO posted FROM accounting.entry WHERE id=(page->>'entry_id')::integer;
            IF NOT FOUND OR posted.organization_id<>org OR posted.source_version<>1
               OR posted.source<>(source_ref||CASE WHEN page_index=0 THEN '' ELSE ':part:'||(page_index+1) END)
               OR posted.operation<>'inventory_sale' OR posted.operation_date<>step.operation_date
               OR posted.rule_version IS DISTINCT FROM rule OR posted.digest IS DISTINCT FROM page->>'digest'
               OR (page_index=0 AND posted.id<>anchor)
               OR (current_entry IS NOT NULL AND posted.id>=current_entry)
               OR page-'entry_id' IS DISTINCT FROM basis->'journal_pages'->page_index
               OR posted.digest IS DISTINCT FROM accounting.financial_sha(page->'posting')
               OR accounting.posting_body_projection(accounting.financial_posting_body(posted.id),false)
                  IS DISTINCT FROM accounting.posting_body_projection(page->'posting',false)
            THEN
                RAISE check_violation USING MESSAGE = 'Mixed invoice shipment journal pages differ from their receipt';
            END IF;
            page_ids := array_append(page_ids,posted.id);
            page_index := page_index+1;
        END LOOP;
        IF (SELECT count(*) FROM accounting.entry e WHERE e.organization_id=org
            AND (e.source=source_ref OR starts_with(e.source,source_ref||':part:')))<>page_index THEN
            RAISE check_violation USING MESSAGE = 'Mixed invoice shipment journal has extra entries';
        END IF;
        acts := acts || jsonb_build_array(jsonb_build_object('kind','shipment','act_id',step.id,
            'entry_id',anchor,'digest',step.digest,'date',step.operation_date,
            'advance_applied',value->'totals'->'advance_applied',
            'advance_applied_byn',value->'totals'->'advance_applied_byn'));
        advance_used := advance_used+(value->'totals'->>'advance_applied')::numeric*100;
        advance_book_used := advance_book_used+(value->'totals'->>'advance_applied_byn')::numeric*100;
        goods_gross := goods_gross+(value->'totals'->>'gross')::numeric;
    END LOOP;
    IF EXISTS (SELECT 1 FROM accounting.entry e WHERE e.organization_id=org AND e.correction_of=ANY(page_ids)) THEN
        RAISE check_violation USING MESSAGE = 'Mixed invoice shipment has a later correcting entry';
    END IF;
    goods_complete := NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements(inv.snapshot_json::jsonb->'lines') frozen
        WHERE nullif(frozen->>'sku_code','') IS NOT NULL
          AND (frozen->>'qty')::numeric IS DISTINCT FROM (
              SELECT sum(l.qty) FROM wms.physical_shipment_line l JOIN wms.physical_shipment_act a ON a.id=l.act_id
              WHERE a.organization_id=org AND a.document_id=inv.id AND l.line_no=(frozen->>'line_no')::integer
                AND l.sku_code=frozen->>'sku_code')
    );
    RETURN jsonb_build_object('acts',acts,'entry_ids',page_ids,'last_anchor',anchor,
        'advance_used',advance_used,'advance_book_used',advance_book_used,'goods_gross',goods_gross,
        'goods_complete',goods_complete);
END $$;
