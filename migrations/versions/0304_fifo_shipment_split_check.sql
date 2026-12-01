CREATE FUNCTION accounting.fifo_shipment_split_delta(
    org integer, receipt_id integer, inventory_code text, inventory_dimensions jsonb,
    cutoff date, before_entry integer, saved_cents numeric, new_cents numeric
) RETURNS jsonb
LANGUAGE plpgsql STABLE AS $split$
DECLARE
    receipt accounting.shipment_accounting_receipt;
    basis jsonb;
    total_quantity numeric;
    result jsonb;
    valid boolean;
BEGIN
    SELECT * INTO STRICT receipt FROM accounting.shipment_accounting_receipt r
    WHERE r.organization_id=org AND r.id=receipt_id;

    SELECT cost INTO STRICT basis FROM jsonb_array_elements(receipt.snapshot::jsonb->'costs') cost
    WHERE cost->>'account'=inventory_code AND cost->'inventory_dimensions'=inventory_dimensions
      AND cost->>'method'='fifo';

    total_quantity := (basis->>'issue_quantity')::numeric;
    IF total_quantity IS NULL OR total_quantity<=0 OR saved_cents IS NULL OR saved_cents<=0
       OR saved_cents IS DISTINCT FROM (basis->>'issue_cost_byn')::numeric*100
       OR new_cents IS NULL OR new_cents<0 OR new_cents>=100000000000000000000
       OR trunc(new_cents)<>new_cents THEN
        RAISE EXCEPTION 'FIFO shipment split has invalid booked or prospective cost';
    END IF;

    WITH pages AS MATERIALIZED (
        SELECT e.id, e.posting_date, e.digest, page->>'digest' AS expected_digest,
               e.source, expected.source AS expected_source, ordinal
        FROM jsonb_array_elements(receipt.snapshot::jsonb->'pages') WITH ORDINALITY AS p(page, ordinal)
        CROSS JOIN LATERAL (SELECT (page->>'entry_id')::integer AS entry_id,
                receipt.source||CASE WHEN ordinal=1 THEN '' ELSE ':part:'||ordinal::text END AS source) expected
        LEFT JOIN accounting.entry e ON e.id=expected.entry_id AND e.organization_id=org
            AND e.operation='inventory_sale' AND e.source_version=1
    ), portions AS MATERIALIZED (
        SELECT m->>'expense_account' AS account,m->'expense_dimensions' AS dimensions,
               (m->>'quantity')::numeric AS quantity,(m->>'cost_byn')::numeric*100 AS booked, ordinal,
               sum((m->>'quantity')::numeric) OVER (ORDER BY ordinal) AS cumulative
        FROM jsonb_array_elements(receipt.snapshot::jsonb->'mapping') WITH ORDINALITY AS rows(m,ordinal)
        JOIN jsonb_array_elements(receipt.snapshot::jsonb#>'{act,snapshot,lines}') physical
          ON physical->>'source'=m->>'line_source'
        WHERE m->>'account'=inventory_code AND m->>'lot'=inventory_dimensions->>'lot'
          AND physical->>'warehouse'=inventory_dimensions->>'warehouse'
          AND physical->>'sku_code'=inventory_dimensions->>'sku'
    ), shares AS MATERIALIZED (
        SELECT *, div(saved_cents*cumulative,total_quantity)
                  -div(saved_cents*(cumulative-quantity),total_quantity) AS original,
                  div(new_cents*cumulative,total_quantity)
                  -div(new_cents*(cumulative-quantity),total_quantity) AS prospective
        FROM portions
    ), groups AS MATERIALIZED (
        SELECT account,dimensions,sum(original) AS original,sum(prospective-original) AS delta
        FROM shares GROUP BY account,dimensions
    ), actual AS MATERIALIZED (
        SELECT c.entry_id,d.id AS debit_id,c.id AS credit_id,d.account_code AS account,
               d.dimensions::jsonb AS dimensions,c.amount*100 AS cents,c.quantity,c.currency,c.category,c.cash,
               d.side AS debit_side,d.category AS debit_category,d.currency AS debit_currency,
               d.quantity AS debit_quantity,d.amount AS debit_amount
        FROM pages p JOIN accounting.line c ON c.entry_id=p.id
        LEFT JOIN LATERAL (
            SELECT l.* FROM accounting.line l WHERE l.entry_id=c.entry_id AND l.id<c.id
            ORDER BY l.id DESC LIMIT 1
        ) d ON true
        WHERE c.side='credit' AND c.account_code=inventory_code AND c.dimensions::jsonb=inventory_dimensions
    )
    SELECT
        (SELECT id FROM pages WHERE ordinal=1)=receipt.anchor_entry_id AND NOT EXISTS (
            SELECT 1 FROM pages p WHERE p.id IS NULL OR p.source IS DISTINCT FROM p.expected_source
                OR p.digest IS DISTINCT FROM p.expected_digest OR p.posting_date>cutoff
                OR (before_entry IS NOT NULL AND p.id>=before_entry)
        )
        AND (SELECT sum(quantity) FROM shares)=total_quantity
        AND (SELECT count(*) FROM groups)>1
        AND NOT EXISTS (
            SELECT 1 FROM shares WHERE quantity<=0 OR booked IS DISTINCT FROM original
              OR account IS NULL OR account !~ '^90[.]4([.]|$)' OR jsonb_typeof(dimensions) IS DISTINCT FROM 'object'
        )
        AND (SELECT sum(quantity) FROM actual)=total_quantity
        AND (SELECT count(*) FROM actual)=(SELECT count(*) FROM groups WHERE original<>0)
        AND NOT EXISTS (
            SELECT 1 FROM actual a WHERE a.quantity IS NULL OR a.quantity<=0 OR a.currency<>'BYN'
              OR a.category<>'asset' OR a.cash OR a.debit_side IS DISTINCT FROM 'debit'
              OR a.debit_category IS DISTINCT FROM 'expense' OR a.debit_currency IS DISTINCT FROM 'BYN'
              OR a.debit_quantity IS NOT NULL OR a.debit_amount*100 IS DISTINCT FROM a.cents
        )
        AND NOT EXISTS (
            (SELECT account,dimensions,original FROM groups WHERE original<>0
             EXCEPT ALL SELECT account,dimensions,cents FROM actual)
            UNION ALL
            (SELECT account,dimensions,cents FROM actual
             EXCEPT ALL SELECT account,dimensions,original FROM groups WHERE original<>0)
        ),
        (SELECT coalesce(jsonb_agg(jsonb_build_object(
            'account',g.account,'dimensions',g.dimensions,
            'booked',CASE WHEN a.entry_id IS NOT NULL THEN jsonb_build_array(a.entry_id,a.debit_id,a.credit_id) END,
            'delta_byn',(g.delta*0.01)::numeric(20,2)::text
        ) ORDER BY g.account,g.dimensions::text),'[]'::jsonb)
        FROM groups g LEFT JOIN actual a USING (account,dimensions) WHERE g.delta<>0)
        INTO valid,result;
    IF valid IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'FIFO shipment split differs from the complete docket and ledger pages';
    END IF;
    RETURN result;
END $split$;
