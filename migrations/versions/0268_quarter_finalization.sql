-- Both forms of quarter close keep a database-verified receipt.
ALTER FUNCTION accounting.validate_quarter_close_packet(integer) RENAME TO validate_quarter_posting_packet;

CREATE OR REPLACE FUNCTION accounting.validate_quarter_finalization(org_key integer) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE q accounting.financial_quarter_close_receipt;
    basis accounting.period_root_basis;
    first_day date;
    months text[];
    receipt_ids integer[];
BEGIN
    SELECT * INTO STRICT q FROM accounting.financial_quarter_close_receipt
      WHERE organization_id=org_key AND root_transaction=txid_current();
    SELECT * INTO STRICT basis FROM accounting.period_root_basis
      WHERE organization_id=org_key AND root_transaction=txid_current();
    first_day := make_date(left(q.quarter,4)::integer, 1+3*(right(q.quarter,1)::integer-1), 1);
    months := ARRAY(SELECT to_char(first_day+n*interval '1 month', 'YYYY-MM')
                    FROM generate_series(0,2) AS n ORDER BY n);

    IF q.command::jsonb->'month_evidence' IS DISTINCT FROM '{}'::jsonb
       OR jsonb_array_length(q.snapshot::jsonb->'months')<>3
       OR jsonb_array_length(q.snapshot::jsonb->'review'->'months')<>3
       OR q.snapshot::jsonb->'report'->>'from' IS DISTINCT FROM first_day::text
       OR q.snapshot::jsonb->'report'->>'to' IS DISTINCT FROM (first_day+interval '3 months - 1 day')::date::text
       OR q.snapshot::jsonb->'report'->'pending_documents' IS DISTINCT FROM '0'::jsonb
       OR EXISTS(SELECT 1 FROM accounting.inbox WHERE organization_id=org_key
                 AND month<=months[3] AND entry_id IS NULL)
       OR EXISTS(SELECT 1 FROM accounting.source_control WHERE organization_id=org_key
                 AND month<=months[3] AND entry_id IS NULL)
       OR EXISTS(SELECT 1 FROM accounting.manual_document d WHERE d.organization_id=org_key
                 AND d.posting_date<first_day+interval '3 months' AND d.entry_id IS NULL
                 AND NOT EXISTS(SELECT 1 FROM accounting.manual_document_void v WHERE v.document_id=d.id))
       OR EXISTS(SELECT 1 FROM accounting.source_binding s JOIN finance.bank_transaction t ON t.id=s.source_id
                 WHERE s.organization_id=org_key AND s.source_type='finance_bank_transaction' AND s.ownership='own'
                   AND (t.occurred_on IS NULL OR t.occurred_on<first_day+interval '3 months')
                   AND NOT EXISTS(SELECT 1 FROM accounting.bank_import_receipt b
                                  WHERE b.organization_id=org_key AND b.source_transaction_id=t.id
                                    AND b.entry_id IS NOT NULL))
       OR EXISTS(SELECT 1 FROM jsonb_array_elements(basis.periods_before) b(value)
                 WHERE b.value->>'month'<months[1] AND b.value->'closed'='false'::jsonb)
       OR EXISTS(SELECT 1 FROM accounting.financial_receipt_transaction
                 WHERE organization_id=org_key AND root_transaction=txid_current())
       OR EXISTS(SELECT 1 FROM accounting.entry_transaction t JOIN accounting.entry e ON e.id=t.entry_id
                 WHERE e.organization_id=org_key AND t.root_transaction=txid_current())
       OR EXISTS(SELECT 1 FROM accounting.period_change
                 WHERE organization_id=org_key AND root_transaction=txid_current())
       OR (SELECT generation FROM accounting.organization WHERE id=org_key)<>basis.organization_generation THEN
        RAISE EXCEPTION 'Quarter finalization requires closed months without new postings or period changes';
    END IF;

    SELECT array_agg(member.id ORDER BY n) INTO receipt_ids
      FROM generate_series(1,3) AS n
      CROSS JOIN LATERAL (SELECT q.snapshot::jsonb->'months'->(n-1) AS part,
                                q.snapshot::jsonb->'review'->'months'->(n-1) AS reviewed) item
      JOIN accounting.period p ON p.organization_id=org_key AND p.month=months[n]
      JOIN accounting.financial_close_receipt member ON member.organization_id=org_key AND member.month=p.month
      WHERE p.closed AND p.closed_generation=p.generation
        AND item.part->>'month'=p.month AND item.part->'previously_closed'='true'::jsonb
        AND item.part->'receipt_id'=to_jsonb(member.id) AND item.part->>'receipt_digest'=member.digest
        AND item.reviewed->>'month'=p.month AND item.reviewed->>'status'='closed'
        AND item.reviewed->'receipt_id'=to_jsonb(member.id) AND item.reviewed->>'receipt_digest'=member.digest
        AND member.snapshot::jsonb->'closed_generation'=to_jsonb(p.generation)
        AND NOT EXISTS(SELECT 1 FROM accounting.financial_reopen_item WHERE close_receipt_id=member.id)
        AND EXISTS(SELECT 1 FROM jsonb_array_elements(basis.periods_before) b(value) WHERE b.value=to_jsonb(p))
        AND EXISTS(SELECT 1 FROM jsonb_array_elements(basis.active_closes_before) b(value)
                   WHERE b.value->'id'=to_jsonb(member.id) AND b.value->>'month'=p.month
                     AND b.value->'closed_generation'=to_jsonb(p.generation));
    IF coalesce(cardinality(receipt_ids),0)<>3 THEN
        RAISE EXCEPTION 'Quarter finalization requires three exact active monthly receipts';
    END IF;
    IF EXISTS(SELECT 1 FROM accounting.financial_quarter_close_receipt prior
              WHERE prior.organization_id=org_key AND prior.quarter=q.quarter AND prior.id<>q.id
                AND ARRAY(SELECT (item->>'receipt_id')::integer
                          FROM jsonb_array_elements(prior.snapshot::jsonb->'months')
                          WITH ORDINALITY AS members(item, position) ORDER BY position) = receipt_ids) THEN
        RAISE EXCEPTION 'Quarter finalization already exists for these monthly receipts';
    END IF;
END $$;

CREATE OR REPLACE FUNCTION accounting.validate_quarter_close_packet(org_key integer) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS(SELECT 1 FROM accounting.financial_quarter_close_receipt
              WHERE organization_id=org_key AND root_transaction=txid_current()
                AND command::jsonb->'month_evidence'='{}'::jsonb) THEN
        PERFORM accounting.validate_quarter_finalization(org_key);
    ELSE
        PERFORM accounting.validate_quarter_posting_packet(org_key);
    END IF;
END $$;

CREATE TRIGGER a_capture_period_basis BEFORE INSERT ON accounting.financial_quarter_close_receipt
FOR EACH ROW EXECUTE FUNCTION accounting.capture_period_basis();
