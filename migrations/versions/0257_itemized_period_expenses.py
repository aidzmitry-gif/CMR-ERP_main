"""Reconcile each primary expense line and guard its customer-document attribution."""

from alembic import op

revision = "0257"
down_revision = "0256"
branch_labels = None
depends_on = None

DDL = """
CREATE FUNCTION procurement.period_expense_primary_rows_valid(doc jsonb)
RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $source$
BEGIN
    IF NOT (doc ? 'expense_lines') THEN RETURN true; END IF;
    IF doc->>'expense_scope' IS DISTINCT FROM 'period' OR doc->>'currency' IS DISTINCT FROM 'BYN'
       OR jsonb_typeof(doc->'expense_lines') IS DISTINCT FROM 'array' THEN
        RETURN false;
    END IF;
    IF jsonb_array_length(doc->'expense_lines') NOT BETWEEN 1 AND 100 THEN RETURN false; END IF;
    RETURN NOT EXISTS (
        SELECT 1 FROM jsonb_array_elements(doc->'expense_lines') WITH ORDINALITY AS r(line,n)
        WHERE jsonb_typeof(r.line) IS DISTINCT FROM 'object'
          OR r.line-ARRAY['line_number','description','evidence','net_amount','input_vat'] <> '{}'::jsonb
          OR jsonb_typeof(r.line->'line_number') IS DISTINCT FROM 'number'
          OR r.line->>'line_number' IS DISTINCT FROM r.n::text
          OR jsonb_typeof(r.line->'description') IS DISTINCT FROM 'string'
          OR length(btrim(r.line->>'description')) NOT BETWEEN 1 AND 300
          OR jsonb_typeof(r.line->'evidence') IS DISTINCT FROM 'string'
          OR length(btrim(r.line->>'evidence')) NOT BETWEEN 1 AND 500
          OR jsonb_typeof(r.line->'net_amount') IS DISTINCT FROM 'string'
          OR jsonb_typeof(r.line->'input_vat') IS DISTINCT FROM 'string'
          OR NOT ((r.line->>'net_amount')::numeric >= 0 AND (r.line->>'net_amount')::numeric < 1e18)
          OR NOT ((r.line->>'input_vat')::numeric >= 0 AND (r.line->>'input_vat')::numeric < 1e18)
          OR scale(trim_scale((r.line->>'net_amount')::numeric))>2
          OR scale(trim_scale((r.line->>'input_vat')::numeric))>2
          OR (r.line->>'net_amount')::numeric+(r.line->>'input_vat')::numeric=0
    ) AND (SELECT sum(x.net_amount+x.input_vat)
           FROM jsonb_to_recordset(doc->'expense_lines') AS x(net_amount numeric,input_vat numeric))
          IS NOT DISTINCT FROM (doc->>'amount')::numeric;
END $source$;

CREATE FUNCTION procurement.guard_period_expense_rows() RETURNS trigger LANGUAGE plpgsql AS $guard$
BEGIN
    IF NOT procurement.period_expense_primary_rows_valid(NEW.document::jsonb) THEN
        RAISE EXCEPTION 'Source expense lines and their VAT must match the primary document';
    END IF;
    RETURN NEW;
END $guard$;

CREATE TRIGGER checked_period_expense_rows BEFORE INSERT ON procurement.additional_expense_revision
    FOR EACH ROW WHEN (NEW.document::jsonb ? 'expense_lines')
    EXECUTE FUNCTION procurement.guard_period_expense_rows();

CREATE FUNCTION accounting.period_expense_rows_issue(org integer, doc jsonb, costs jsonb, posting_on date)
RETURNS text LANGUAGE plpgsql STABLE AS $rows$
BEGIN
    IF NOT (doc ? 'expense_lines') THEN RETURN NULL; END IF;
    IF NOT procurement.period_expense_primary_rows_valid(doc) OR jsonb_typeof(costs) IS DISTINCT FROM 'array' THEN
        RETURN 'Expense line allocation has an invalid primary document';
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_to_recordset(costs) AS c(account text,amount_byn numeric,dimensions jsonb)
        WHERE c.amount_byn IS NULL OR c.amount_byn<=0 OR c.amount_byn>=1e18
          OR scale(trim_scale(c.amount_byn))>2
          OR jsonb_typeof(c.dimensions) IS DISTINCT FROM 'object'
          OR EXISTS (
              SELECT 1 FROM jsonb_each(CASE WHEN jsonb_typeof(c.dimensions)='object' THEN c.dimensions ELSE '{}'::jsonb END) AS a
              WHERE a.key='' OR jsonb_typeof(a.value) IS DISTINCT FROM 'string'
                OR length(btrim(a.value #>> '{}')) NOT BETWEEN 1 AND 200
          ) OR NOT EXISTS (
            SELECT 1 FROM jsonb_array_elements(doc->'expense_lines') AS r(line)
            WHERE r.line->>'line_number'=c.dimensions->>'expense_source_line'
          )
          OR (c.account ~ '^18([.]|$)' AND c.dimensions ?| array['sales_document_id','deal_id','expense_article_id'])
          OR (c.account !~ '^18([.]|$)' AND NOT EXISTS (
              SELECT 1 FROM accounting.expense_article a JOIN accounting.expense_group g
                ON g.id=a.group_id AND g.organization_id=a.organization_id
              WHERE a.organization_id=org AND a.active AND g.active
                AND a.id::text=c.dimensions->>'expense_article_id'
          ))
    ) THEN
        RETURN 'Each expense allocation requires a matching source line and an active expense article';
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_to_recordset(costs) AS c(account text,amount_byn numeric,dimensions jsonb)
        WHERE c.dimensions ?| array['sales_document_id','deal_id']
          AND NOT EXISTS (
            SELECT 1 FROM sales.deal_document d JOIN sales.deal_ownership o
              ON o.deal_id=d.deal_id AND o.organization_id=org
            WHERE d.id::text=c.dimensions->>'sales_document_id'
              AND d.deal_id::text=c.dimensions->>'deal_id'
              AND ((d.kind='invoice' AND d.status IN ('issued','posted','paid','cancelled')
                    AND (d.issued_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Minsk')::date<=posting_on
                    AND d.snapshot_json IS NOT NULL AND EXISTS (
                        SELECT 1 FROM sales.invoice_issuance_receipt i
                        WHERE i.document_id=d.id AND i.deal_id=d.deal_id AND i.organization_id=org
                          AND i.document_version=d.version AND i.content_sha256=d.content_sha256
                    ))
                   OR (d.kind='order' AND d.status IN ('posted','paid','cancelled')
                       AND (d.issued_at AT TIME ZONE 'UTC' AT TIME ZONE 'Europe/Minsk')::date<=posting_on
                       AND nullif(btrim(d.issued_by),'') IS NOT NULL AND nullif(d.original_html,'') IS NOT NULL
                       AND encode(sha256(convert_to(d.original_html,'UTF8')),'hex')=d.content_sha256
                       AND d.snapshot_json->>'document_id'=d.id::text
                       AND d.snapshot_json->>'version'=d.version::text
                       AND d.snapshot_json->>'number'=d.number
                       AND d.snapshot_json->>'kind'=d.kind
                       AND d.snapshot_json->>'deal_id'=d.deal_id::text
                       AND (d.snapshot_json->>'amount')::numeric=d.amount))
        )
    ) THEN
        RETURN 'Select an issued customer invoice or order of this organization';
    END IF;
    IF EXISTS (
        WITH booked AS (
            SELECT c.dimensions->>'expense_source_line' AS line,
                coalesce(sum(c.amount_byn) FILTER (WHERE c.account !~ '^18([.]|$)'),0) AS net,
                coalesce(sum(c.amount_byn) FILTER (WHERE c.account ~ '^18([.]|$)'),0) AS vat
            FROM jsonb_to_recordset(costs) AS c(account text,amount_byn numeric,dimensions jsonb)
            GROUP BY 1
        )
        SELECT 1
        FROM jsonb_to_recordset(doc->'expense_lines') AS r(line_number integer,net_amount numeric,input_vat numeric)
        LEFT JOIN booked b ON b.line=r.line_number::text
        WHERE b.net IS DISTINCT FROM r.net_amount OR b.vat IS DISTINCT FROM r.input_vat
    ) THEN
        RETURN 'Each expense line must balance independently, including input VAT';
    END IF;
    RETURN NULL;
END $rows$;

CREATE FUNCTION accounting.guard_period_expense_row_allocations() RETURNS trigger LANGUAGE plpgsql AS $guard$
DECLARE primary_doc jsonb; issue text; booking_date date;
BEGIN
    SELECT document::jsonb INTO primary_doc FROM procurement.additional_expense_revision
    WHERE expense_id=NEW.expense_id AND version=NEW.source_version;
    IF NOT (primary_doc ? 'expense_lines') THEN RETURN NULL; END IF;
    SELECT posting_date INTO STRICT booking_date FROM accounting.entry WHERE id=NEW.entry_id;
    issue := accounting.period_expense_rows_issue(NEW.organization_id,primary_doc,
        NEW.command::jsonb #> '{accounts,excluded_costs}',booking_date);
    IF issue IS NOT NULL THEN RAISE EXCEPTION '%', issue; END IF;
    RETURN NULL;
END $guard$;

CREATE CONSTRAINT TRIGGER verified_period_expense_row_allocations AFTER INSERT ON accounting.late_cost_receipt
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION accounting.guard_period_expense_row_allocations();

CREATE FUNCTION accounting.require_itemized_expense_source() RETURNS trigger LANGUAGE plpgsql AS $guard$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM accounting.entry e JOIN accounting.late_cost_receipt r
          ON r.entry_id=CASE WHEN e.operation='period_expense_reversal' THEN e.correction_of ELSE e.id END
         AND r.organization_id=e.organization_id
        JOIN procurement.additional_expense_revision d ON d.expense_id=r.expense_id AND d.version=r.source_version
        WHERE e.id=NEW.entry_id AND e.operation IN ('inventory_late_cost','period_expense_reversal')
          AND d.document::jsonb ? 'expense_lines'
    ) AND NOT EXISTS (
        SELECT 1 FROM accounting.entry e JOIN accounting.financial_close_receipt r
          ON r.organization_id=e.organization_id AND e.id IN (r.monthly_entry_id,r.annual_entry_id)
        WHERE e.id=NEW.entry_id AND e.operation='period_close'
    ) AND NOT EXISTS (
        SELECT 1 FROM accounting.entry e JOIN accounting.financial_reopen_item i
          ON e.id IN (i.monthly_entry_id,i.annual_entry_id)
        JOIN accounting.financial_reopen_receipt r
          ON r.id=i.reopen_receipt_id AND r.organization_id=e.organization_id
        WHERE e.id=NEW.entry_id AND e.operation='period_reopen'
    ) THEN
        RAISE EXCEPTION 'Expense source lines require their confirmed supplier primary document';
    END IF;
    RETURN NULL;
END $guard$;

CREATE CONSTRAINT TRIGGER verified_itemized_expense_source AFTER INSERT ON accounting.line
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN (NEW.dimensions::jsonb ? 'expense_source_line')
    EXECUTE FUNCTION accounting.require_itemized_expense_source();
"""


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(DDL)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE procurement.additional_expense_revision IN ACCESS EXCLUSIVE MODE;
      DO $history$ BEGIN
        IF EXISTS (SELECT 1 FROM procurement.additional_expense_revision WHERE document::jsonb ? 'expense_lines') THEN
          RAISE EXCEPTION 'Cannot downgrade with itemized expense history';
        END IF;
      END $history$;
      DROP TRIGGER verified_itemized_expense_source ON accounting.line;
      DROP TRIGGER verified_period_expense_row_allocations ON accounting.late_cost_receipt;
      DROP TRIGGER checked_period_expense_rows ON procurement.additional_expense_revision;
      DROP FUNCTION accounting.require_itemized_expense_source();
      DROP FUNCTION accounting.guard_period_expense_row_allocations();
      DROP FUNCTION accounting.period_expense_rows_issue(integer,jsonb,jsonb,date);
      DROP FUNCTION procurement.guard_period_expense_rows();
      DROP FUNCTION procurement.period_expense_primary_rows_valid(jsonb);
    """)
