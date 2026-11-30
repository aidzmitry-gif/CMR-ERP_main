"""Allow output VAT review of credits from authenticated customer returns."""

from alembic import op

revision = "0251"
down_revision = "0250"
branch_labels = None
depends_on = None

ORIGIN = """
CREATE FUNCTION accounting.output_vat_return_origin(organization integer, ledger_entry integer, ledger_line integer)
RETURNS jsonb LANGUAGE sql STABLE AS $origin$
    WITH context AS (
        SELECT reversal.id AS return_receipt_id, reversal.digest AS return_receipt_digest,
               reversal.snapshot::jsonb AS returned, shipment.id AS shipment_receipt_id,
               shipment.snapshot::jsonb AS sold, shipment.command::jsonb AS sale_command,
               act.id AS shipment_act_id, act.document_id AS invoice_id,
               act.document_version AS invoice_version, act.content_sha256 AS invoice_content_sha256
          FROM accounting.entry AS posted
          JOIN accounting.shipment_return_accounting_receipt AS reversal
            ON reversal.organization_id = posted.organization_id
           AND reversal.source = regexp_replace(posted.source, ':part:[1-9][0-9]*$', '')
          JOIN accounting.shipment_accounting_receipt AS shipment
            ON shipment.id = reversal.shipment_receipt_id
           AND shipment.organization_id = reversal.organization_id AND shipment.act_digest = reversal.act_digest
          JOIN wms.physical_shipment_act AS act
            ON act.organization_id = reversal.organization_id
           AND act.source_key = reversal.source_key AND act.digest = reversal.act_digest
           AND shipment.source = 'wms:physical-shipment:' || act.organization_id::text || ':' || act.source_key
         WHERE posted.organization_id = organization AND posted.id = ledger_entry
           AND posted.operation = 'customer_return' AND NOT posted.opening
           AND posted.posting_date = reversal.posting_date
           AND (reversal.snapshot::jsonb->'pages') @> jsonb_build_array(
               jsonb_build_object('entry_id', posted.id, 'digest', posted.digest)
           )
    ), sale_terms AS (
        SELECT f.line_no, f.account, f.amount_byn AS amount, f.dimensions
          FROM context c, jsonb_to_recordset(c.sold->'fx_basis'->'draft_lines')
               AS f(line_no int, role text, account text, amount_byn numeric, dimensions jsonb)
         WHERE f.role = 'vat_on_revenue' AND f.amount_byn > 0
        UNION ALL
        SELECT line.line_no, terms.vat_revenue_account, line.vat_byn,
               coalesce(terms.vat_dimensions, '{}'::jsonb)
                 || jsonb_build_object('vat_rate', terms.vat_rate, 'vat_basis', terms.vat_basis)
          FROM context c
         CROSS JOIN LATERAL jsonb_to_recordset(c.sold->'commercial') AS line(line_no int, vat_byn numeric)
          JOIN LATERAL jsonb_to_recordset(c.sale_command->'commercial_lines') AS terms(
               line_no int, vat_revenue_account text, vat_rate text, vat_basis text, vat_dimensions jsonb
          ) USING (line_no)
         WHERE NOT (c.sold ? 'fx_basis') AND line.vat_byn > 0
    ), expected_sale AS (
        SELECT *, row_number() OVER (ORDER BY line_no) AS position FROM sale_terms
    ), posted_sale AS (
        SELECT e.id AS entry_id, l.id AS line_id, l.account_code AS account, l.amount,
               l.dimensions::jsonb AS dimensions, row_number() OVER (ORDER BY page.position, l.id) AS position
          FROM context c
         CROSS JOIN LATERAL jsonb_array_elements(c.sold->'pages') WITH ORDINALITY AS page(value,position)
          JOIN accounting.entry AS e
            ON e.id = (page.value->>'entry_id')::integer AND e.digest = page.value->>'digest'
           AND e.organization_id = organization AND e.operation = 'inventory_sale'
          JOIN accounting.line AS l ON l.entry_id = e.id
         WHERE l.side = 'debit' AND l.currency = 'BYN' AND l.account_code ~ '^90[.]2([.]|$)' AND l.amount > 0
    ), expected_return AS (
        SELECT sale.line_no, sale.position AS sale_position, sale.account, returned.vat_byn AS amount,
               sale.amount AS original_amount,
               sale.dimensions, row_number() OVER (ORDER BY sale.line_no) AS position
          FROM context c
         CROSS JOIN LATERAL jsonb_to_recordset(c.returned->'commercial_lines') AS returned(line_no int, vat_byn numeric)
          JOIN expected_sale AS sale USING (line_no)
         WHERE returned.vat_byn > 0
    ), posted_return AS (
        SELECT e.id AS entry_id, l.id AS line_id, l.account_code AS account, l.amount,
               l.dimensions::jsonb AS dimensions, row_number() OVER (ORDER BY page.position, l.id) AS position
          FROM context c
         CROSS JOIN LATERAL jsonb_array_elements(c.returned->'pages') WITH ORDINALITY AS page(value,position)
          JOIN accounting.entry AS e
            ON e.id = (page.value->>'entry_id')::integer AND e.digest = page.value->>'digest'
           AND e.organization_id = organization AND e.operation = 'customer_return'
          JOIN accounting.line AS l ON l.entry_id = e.id
         WHERE l.side = 'credit' AND l.currency = 'BYN' AND l.quantity IS NULL
           AND EXISTS (
               SELECT 1 FROM expected_return AS expected
                WHERE (expected.account, expected.amount, expected.dimensions) =
                      (l.account_code, l.amount, l.dimensions::jsonb)
           )
    )
    SELECT jsonb_build_object(
        'return_receipt_id', c.return_receipt_id, 'return_receipt_digest', c.return_receipt_digest,
        'shipment_receipt_id', c.shipment_receipt_id, 'shipment_act_id', c.shipment_act_id,
        'invoice_id', c.invoice_id, 'invoice_version', c.invoice_version,
        'invoice_content_sha256', c.invoice_content_sha256, 'invoice_line_no', expected.line_no,
        'sale_vat_sources', jsonb_build_array(jsonb_build_object('entry_id', sale.entry_id, 'line_id', sale.line_id))
    )
      FROM context c
      JOIN posted_return AS actual ON actual.entry_id = ledger_entry AND actual.line_id = ledger_line
      JOIN expected_return AS expected USING (position)
      JOIN posted_sale AS sale ON sale.position = expected.sale_position
     WHERE expected.amount <= expected.original_amount
       AND NOT EXISTS (
           SELECT 1 FROM expected_return er FULL JOIN posted_return pr USING (position)
            WHERE (er.account, er.amount, er.dimensions) IS DISTINCT FROM (pr.account, pr.amount, pr.dimensions)
       )
       AND NOT EXISTS (
           SELECT 1 FROM expected_sale es FULL JOIN posted_sale ps USING (position)
            WHERE (es.account, es.amount, es.dimensions) IS DISTINCT FROM (ps.account, ps.amount, ps.dimensions)
       )
$origin$;
"""

OLD_SOURCE_CHECK = "OR l.side <> 'debit' OR l.amount <> NEW.amount"
NEW_SOURCE_CHECK = """OR l.side NOT IN ('debit', 'credit') OR NEW.side IS DISTINCT FROM l.side
     OR l.amount <= 0 OR l.amount <> NEW.amount OR e.operation IN ('period_close', 'period_reopen')"""
OLD_PERIOD_CHECK = "  IF NEW.tax_period !~"
NEW_PERIOD_CHECK = """  IF l.side = 'credit' THEN
    PERFORM 1 FROM accounting.organization WHERE id = NEW.organization_id FOR NO KEY UPDATE;
    IF NOT coalesce((NEW.command::jsonb->'return_origin') =
           accounting.output_vat_return_origin(NEW.organization_id, e.id, l.id), false)
       OR NEW.tax_period <> to_char(e.posting_date, 'YYYY-MM')
       OR EXISTS (
           SELECT 1 FROM accounting.period
            WHERE organization_id = NEW.organization_id AND month = NEW.tax_period AND closed
       ) THEN
      RAISE EXCEPTION 'Output VAT credit requires a verified customer return in its open posting month';
    END IF;
    IF NEW.command::jsonb IS DISTINCT FROM jsonb_build_object(
        'request_key', NEW.request_key, 'entry_id', NEW.entry_id, 'line_id', NEW.line_id,
        'expected_entry_digest', NEW.entry_digest, 'tax_period', NEW.tax_period,
        'invoice_reference', NEW.invoice_reference, 'tax_treatment', NEW.tax_treatment,
        'eschf_identifier', NEW.eschf_identifier, 'eschf_status', NEW.eschf_status,
        'treatment_basis', NEW.treatment_basis, 'export_evidence', NEW.export_evidence,
        'evidence', NEW.evidence, 'digest', NEW.digest, 'return_origin', NEW.command::jsonb->'return_origin'
    ) OR NEW.digest IS DISTINCT FROM accounting.financial_sha(jsonb_build_object(
        'command', (NEW.command::jsonb - 'digest') - 'return_origin',
        'source', jsonb_build_object(
            'entry_id', e.id, 'line_id', l.id, 'source', e.source, 'source_version', e.source_version,
            'entry_digest', e.digest, 'posting_date', to_char(e.posting_date, 'YYYY-MM-DD'),
            'document_date', to_char(e.document_date, 'YYYY-MM-DD'),
            'operation_date', to_char(e.operation_date, 'YYYY-MM-DD'), 'side', l.side,
            'amount', l.amount::text, 'currency', l.currency, 'account_code', l.account_code,
            'return_origin', NEW.command::jsonb->'return_origin'
        )
    )) THEN
      RAISE EXCEPTION 'Output VAT return evidence differs from the reviewed package';
    END IF;
    IF NEW.amount + coalesce((
        SELECT sum(r.amount) FROM accounting.output_vat_register_entry AS r
         WHERE r.organization_id = NEW.organization_id AND r.id <> NEW.id AND r.side = 'credit'
           AND (r.command::jsonb #>> '{return_origin,sale_vat_sources,0,line_id}') =
               (NEW.command::jsonb #>> '{return_origin,sale_vat_sources,0,line_id}')
    ), 0) > (
        SELECT original.amount FROM accounting.line AS original
         WHERE original.id = (NEW.command::jsonb #>> '{return_origin,sale_vat_sources,0,line_id}')::integer
    ) THEN
      RAISE EXCEPTION 'Output VAT returns exceed the VAT of their original invoice line';
    END IF;
  ELSIF NEW.command::jsonb ? 'return_origin' THEN
    RAISE EXCEPTION 'Output VAT debit cannot contain return provenance';
  END IF;
""" + OLD_PERIOD_CHECK


def _replace(old, new):
    op.execute(f"""
        DO $change$
        DECLARE body text := pg_get_functiondef('accounting.check_output_vat_register_source()'::regprocedure);
        BEGIN
            IF cardinality(string_to_array(body,$old${old}$old$)) <> 2 THEN
                RAISE EXCEPTION 'Unexpected existing output VAT source check';
            END IF;
            EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
        END
        $change$;
    """)


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute(ORIGIN)
        op.execute("""
            CREATE INDEX ix_output_vat_return_original_line
                ON accounting.output_vat_register_entry
                   (organization_id, (command::jsonb #>> '{return_origin,sale_vat_sources,0,line_id}'))
                WHERE side = 'credit'
        """)
        _replace(OLD_SOURCE_CHECK, NEW_SOURCE_CHECK)
        _replace(OLD_PERIOD_CHECK, NEW_PERIOD_CHECK)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.output_vat_register_entry IN ACCESS EXCLUSIVE MODE;
        DO $history$
        BEGIN
          IF EXISTS (SELECT 1 FROM accounting.output_vat_register_entry WHERE command::jsonb ? 'return_origin') THEN
            RAISE EXCEPTION 'Cannot downgrade with recorded output VAT return adjustments';
          END IF;
        END
        $history$;
    """)
    _replace(NEW_PERIOD_CHECK, OLD_PERIOD_CHECK)
    _replace(NEW_SOURCE_CHECK, OLD_SOURCE_CHECK)
    op.execute("DROP INDEX accounting.ix_output_vat_return_original_line")
    op.execute("DROP FUNCTION accounting.output_vat_return_origin(integer, integer, integer)")
