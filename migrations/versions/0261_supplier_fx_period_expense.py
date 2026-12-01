"""Keep the exact foreign supplier payable on newly recognized period expenses."""

from alembic import op

revision = "0261"
down_revision = "0260"
branch_labels = None
depends_on = None

PLAIN_FX = "OR NEW.document->>'currency' IS DISTINCT FROM 'BYN'"
PERIOD_FX = """OR (CASE WHEN NEW.document->>'expense_scope'='period' THEN
          coalesce(NEW.document->>'currency','') NOT IN ('BYN','USD','EUR') OR (
            NEW.document->>'currency'<>'BYN' AND NOT (NEW.document::jsonb ? 'expense_lines'))
        ELSE NEW.document->>'currency' IS DISTINCT FROM 'BYN' END)"""
BYN_RULES = "e.rule_version NOT IN ('late-cost-byn-v1', 'late-cost-fx-v1')"
FX_RULES = "e.rule_version NOT IN ('late-cost-byn-v1', 'late-cost-fx-v1', 'period-expense-fx-v1')"
BYN_CURRENCY = "expected->>'currency' IS DISTINCT FROM 'BYN' OR l.currency<>'BYN'"
FX_CURRENCY = """expected->>'currency' IS DISTINCT FROM l.currency
      OR (l.currency<>'BYN' AND (e.rule_version<>'period-expense-fx-v1' OR l.side<>'credit'))"""
BYN_LINE = """OR expected->>'original_amount' IS NOT NULL OR l.original_amount IS NOT NULL
      OR expected->>'rate' IS NOT NULL OR l.rate IS NOT NULL
      OR expected->>'rate_scale' IS NOT NULL OR l.rate_scale IS NOT NULL
      OR expected->>'rate_date' IS NOT NULL OR l.rate_date IS NOT NULL
      OR expected->>'rate_source' IS NOT NULL OR l.rate_source IS NOT NULL"""
FX_LINE = """OR (l.currency='BYN' AND (
        """ + BYN_LINE.removeprefix("OR ") + """))
      OR (l.currency<>'BYN' AND (
         (expected->>'original_amount')::numeric IS DISTINCT FROM l.original_amount
      OR (expected->>'rate')::numeric IS DISTINCT FROM l.rate
      OR (expected->>'rate_scale')::integer IS DISTINCT FROM l.rate_scale
      OR (expected->>'rate_date')::date IS DISTINCT FROM l.rate_date
      OR expected->>'rate_source' IS DISTINCT FROM l.rate_source))"""
PLAIN_TOTAL = """  total := (source_doc->>'amount')::numeric;
  IF source_doc->>'currency' IS DISTINCT FROM 'BYN' OR total IS NULL OR total <= 0
     OR NEW.command::jsonb ? 'command_version'
     OR allocation->'conversion' IS DISTINCT FROM 'null'::jsonb"""
FX_TOTAL = """  source_currency := source_doc->>'currency';
  total := (source_doc->>'amount')::numeric;
  IF source_currency IN ('USD','EUR') THEN
    projection := accounting.period_expense_fx_projection(source_doc,allocation->'conversion');
    total := (projection->>'total_byn')::numeric;
    rule := 'period-expense-fx-v1';
    IF NEW.calculation::jsonb->'expense_lines_byn' IS DISTINCT FROM projection->'rows'
       OR NEW.calculation::jsonb->'conversion' IS DISTINCT FROM allocation->'conversion'
       OR NOT EXISTS (SELECT 1 FROM accounting.entry e JOIN accounting.policy p ON p.id=e.policy_id
          JOIN accounting.line l ON l.entry_id=e.id AND l.side='credit'
          JOIN accounting.account a ON a.id=l.account_id
          WHERE e.id=NEW.entry_id AND p.organization_id=e.organization_id AND p.normative_verified
            AND p.currency_revaluation::jsonb->'monetary_accounts' ? settlement_account
            AND p.effective_from<=e.posting_date AND a.currency_tracking AND NOT a.quantity_tracking
            AND l.original_amount=(source_doc->>'amount')::numeric
            AND l.rate=(allocation #>> '{conversion,rate}')::numeric
            AND l.rate_scale=(allocation #>> '{conversion,rate_scale}')::integer
            AND l.rate_date=(allocation #>> '{conversion,rate_date}')::date
            AND l.rate_source=(allocation #>> '{conversion,rate_source}'))
    THEN RAISE EXCEPTION 'Foreign period expense requires its exact nominal supplier balance and valuation'; END IF;
  ELSIF source_currency IS DISTINCT FROM 'BYN' OR allocation->'conversion' IS DISTINCT FROM 'null'::jsonb THEN
    RAISE EXCEPTION 'Period expense requires its documented currency valuation';
  END IF;
  IF total IS NULL OR total <= 0 OR NEW.command::jsonb ? 'command_version'"""
PLAIN_RETURN = "IF source_doc->>'expense_scope' IS DISTINCT FROM 'period' THEN RETURN NULL; END IF;"
FX_RETURN = """IF source_doc->>'expense_scope' IS DISTINCT FROM 'period' THEN
    IF EXISTS (SELECT 1 FROM accounting.entry WHERE id=NEW.entry_id AND rule_version='period-expense-fx-v1') THEN
      RAISE EXCEPTION 'Foreign period expense rule requires its period source';
    END IF;
    RETURN NULL;
  END IF;"""
PLAIN_DIMS = """l.dimensions::jsonb=jsonb_build_object('counterparty',source_doc->'supplier',
                 'contract',source_doc->'contract','settlement_document',source_doc->'invoice_reference')"""
FX_DIMS = """l.currency=source_currency AND NOT l.cash AND l.quantity IS NULL
           AND l.dimensions::jsonb=(jsonb_build_object('counterparty',source_doc->'supplier','contract',source_doc->'contract',
                 'settlement_document',CASE WHEN source_currency='BYN' THEN source_doc->>'invoice_reference'
                   ELSE 'supplier-expense-fx:'||NEW.expense_id||':'||NEW.source_version END)
                ||CASE WHEN source_currency='BYN' THEN '{}'::jsonb
                   ELSE jsonb_build_object('settlement_document_number',source_doc->'invoice_reference',
                                           'supplier_fx_expense_origin_id',NEW.expense_id::text) END)"""
PLAIN_ROWS = "    issue := accounting.period_expense_rows_issue(NEW.organization_id,primary_doc,"
FX_ROWS = """    IF primary_doc->>'currency' IN ('USD','EUR') THEN
        primary_doc := jsonb_set(primary_doc,'{fx_valued_rows}',
            accounting.period_expense_fx_projection(primary_doc,NEW.command::jsonb #> '{allocation,conversion}')->'rows');
    END IF;
""" + PLAIN_ROWS


def _patches():
    check = "accounting.require_period_expense_allocation()"
    ledger = "accounting.verify_late_cost_lines(integer)"
    rows = "accounting.period_expense_rows_issue(integer,jsonb,jsonb,date)"
    return (
        ("procurement.guard_additional_expense_revision()", PLAIN_FX, PERIOD_FX),
        ("procurement.period_expense_primary_rows_valid(jsonb)", "doc->>'currency' IS DISTINCT FROM 'BYN'",
         """(CASE WHEN doc->>'expense_scope'='period' THEN coalesce(doc->>'currency','') NOT IN ('BYN','USD','EUR')
            ELSE doc->>'currency' IS DISTINCT FROM 'BYN' END)"""),
        ("accounting.guard_late_cost_receipt_insert()", BYN_RULES, FX_RULES),
        (ledger, BYN_CURRENCY, FX_CURRENCY),
        (ledger, BYN_LINE, FX_LINE),
        (check, "settlement_account text; total numeric;", "settlement_account text; total numeric;\n"
         "    source_currency text; projection jsonb; rule text:='late-cost-byn-v1';"),
        (check, PLAIN_RETURN, FX_RETURN),
        (check, PLAIN_TOTAL, FX_TOTAL),
        (check, "WHERE e.id=NEW.entry_id AND e.rule_version='late-cost-byn-v1'", "WHERE e.id=NEW.entry_id AND e.rule_version=rule"),
        (check, PLAIN_DIMS, FX_DIMS),
        (rows, """    IF EXISTS (
        SELECT 1 FROM jsonb_to_recordset(costs) AS c(account text,amount_byn numeric,dimensions jsonb)
        WHERE c.amount_byn IS NULL""", """    IF doc->>'currency' IN ('USD','EUR') THEN
        IF jsonb_typeof(doc->'fx_valued_rows') IS DISTINCT FROM 'array' THEN
            RETURN 'Foreign expense classification requires the documented BYN valuation';
        END IF;
        doc := jsonb_set(doc,'{expense_lines}',doc->'fx_valued_rows');
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_to_recordset(costs) AS c(account text,amount_byn numeric,dimensions jsonb)
        WHERE c.amount_byn IS NULL"""),
        ("accounting.guard_period_expense_row_allocations()", PLAIN_ROWS, FX_ROWS),
    )


def _replace(function, old, new):
    op.execute(f"""
      DO $change$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected supplier expense FX SQL definition';
        END IF;
        EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
      END $change$;
    """)


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        CREATE FUNCTION accounting.period_expense_fx_projection(doc jsonb, quote jsonb) RETURNS jsonb
        LANGUAGE plpgsql AS $fx$
        DECLARE rate numeric; denominator numeric; total_cents numeric; valued_rows jsonb;
        BEGIN
            IF coalesce(doc->>'currency','') NOT IN ('USD','EUR')
                OR jsonb_typeof(quote) IS DISTINCT FROM 'object'
                OR quote-ARRAY['currency','rate','rate_scale','rate_date','rate_source']<>'{}'::jsonb
                OR quote->>'currency' IS DISTINCT FROM doc->>'currency'
                OR jsonb_typeof(quote->'rate_date') IS DISTINCT FROM 'string'
                OR quote->>'rate_date' IS DISTINCT FROM doc->>'operation_date'
                OR jsonb_typeof(quote->'rate') IS DISTINCT FROM 'string'
                OR jsonb_typeof(quote->'rate_scale') IS DISTINCT FROM 'number'
                OR coalesce(quote->>'rate_scale','') !~ '^[1-9][0-9]{0,9}$'
                OR jsonb_typeof(quote->'rate_source') IS DISTINCT FROM 'string'
                OR length(trim(quote->>'rate_source')) NOT BETWEEN 10 AND 200
                OR jsonb_typeof(doc->'expense_lines') IS DISTINCT FROM 'array'
                OR NOT EXISTS (SELECT 1 FROM public.ref_currency c WHERE c.code=doc->>'currency' AND c.is_active)
            THEN RAISE EXCEPTION 'Foreign period expense requires primary rows and the documented operation-date rate'; END IF;
            rate := (quote->>'rate')::numeric;
            denominator := (quote->>'rate_scale')::numeric;
            IF rate IS NULL OR rate<=0 OR rate>=1e18 OR scale(trim_scale(rate))>6 OR denominator>2147483647 THEN
                RAISE EXCEPTION 'Foreign period expense exchange rate is invalid';
            END IF;
            total_cents := div(2*(doc->>'amount')::numeric*rate*100+denominator,2*denominator);
            WITH parts AS (
                SELECT n,k,component_order,div((item->>k)::numeric*rate*100,denominator) AS floor_cents,
                    mod((item->>k)::numeric*rate*100,denominator) AS remainder
                FROM jsonb_array_elements(doc->'expense_lines') WITH ORDINALITY AS x(item,n)
                CROSS JOIN unnest(ARRAY['net_amount','input_vat']) WITH ORDINALITY AS component(k,component_order)
            ), valued AS (
                SELECT n,k,(floor_cents+(row_number() OVER (ORDER BY remainder DESC,n,component_order)
                    <=total_cents-sum(floor_cents) OVER ())::integer)*0.01 AS byn FROM parts
            ), rows AS (
                SELECT n,jsonb_object_agg(k,byn::numeric(20,2)::text) AS amounts FROM valued GROUP BY n
            )
            SELECT jsonb_agg(x.item||r.amounts ORDER BY r.n) INTO valued_rows
            FROM jsonb_array_elements(doc->'expense_lines') WITH ORDINALITY AS x(item,n) JOIN rows r USING(n);
            RETURN jsonb_build_object('total_byn',(total_cents*0.01)::numeric(20,2)::text,'rows',valued_rows);
        END $fx$;

        CREATE FUNCTION accounting.foreign_period_expense_payee_matches(
            org integer, account text, dimensions jsonb, payee text, taxid text
        ) RETURNS boolean LANGUAGE sql STABLE AS $match$
            SELECT coalesce(lower(btrim(payee))=lower(btrim(dimensions->>'counterparty')),false)
                   AND NOT EXISTS (
                       SELECT 1 FROM accounting.bank_import_receipt bank
                       WHERE bank.organization_id=org AND bank.settlement_account=account
                         AND bank.command::jsonb->'settlement_dimensions'=dimensions
                         AND nullif(btrim(bank.snapshot #>> '{source_snapshot,payer_unp}'),'') IS NOT NULL
                         AND btrim(bank.snapshot #>> '{source_snapshot,payer_unp}') IS DISTINCT FROM nullif(btrim(taxid),'')
                   )
        $match$;

        CREATE FUNCTION accounting.guard_foreign_period_expense_position() RETURNS trigger
        LANGUAGE plpgsql AS $fx$
        DECLARE e accounting.entry%ROWTYPE; position text;
        BEGIN
            SELECT * INTO STRICT e FROM accounting.entry WHERE id=NEW.entry_id;
            position := NEW.dimensions->>'settlement_document';
            IF e.operation='inventory_late_cost' AND e.rule_version='period-expense-fx-v1'
                AND NEW.side='credit' AND NEW.currency IN ('USD','EUR') AND NEW.account_code ~ '^60([.]|$)'
            THEN RETURN NULL; END IF;
            IF ((e.operation='bank_settlement' AND e.rule_version='bank-fx-v1'
                    AND ((NEW.currency IN ('USD','EUR') AND NEW.side='debit')
                         OR (NEW.currency='BYN' AND NEW.original_amount IS NULL))
                    AND EXISTS (
                        SELECT 1 FROM accounting.bank_import_receipt bank
                        CROSS JOIN LATERAL jsonb_array_elements(bank.posting::jsonb->'lines') AS expected(line)
                        WHERE bank.entry_id=e.id AND bank.organization_id=e.organization_id
                          AND bank.snapshot #>> '{source_snapshot,direction}'='payment'
                          AND accounting.foreign_period_expense_payee_matches(e.organization_id,NEW.account_code,
                              NEW.dimensions::jsonb,bank.snapshot #>> '{source_snapshot,payer_name}',
                              bank.snapshot #>> '{source_snapshot,payer_unp}')
                          AND expected.line->>'account'=NEW.account_code AND expected.line->>'side'=NEW.side
                          AND expected.line->>'currency'=NEW.currency AND expected.line->'dimensions'=NEW.dimensions::jsonb
                          AND (expected.line->>'amount')::numeric=NEW.amount
                          AND (expected.line->>'original_amount')::numeric IS NOT DISTINCT FROM NEW.original_amount
                          AND jsonb_array_length(bank.posting::jsonb->'lines')=
                              (SELECT count(*) FROM accounting.line WHERE entry_id=e.id)
                    ))
                 OR (e.operation='fx_revaluation' AND e.rule_version='fx-revaluation-v4'
                    AND NEW.currency='BYN' AND NEW.original_amount IS NULL
                    AND EXISTS (
                        SELECT 1 FROM accounting.fx_revaluation_receipt fx
                        CROSS JOIN LATERAL jsonb_array_elements(
                            fx.snapshot::jsonb #> '{posting_document,lines}') AS expected(line)
                        WHERE fx.entry_id=e.id AND fx.organization_id=e.organization_id
                          AND expected.line->>'account'=NEW.account_code AND expected.line->>'side'=NEW.side
                          AND expected.line->'dimensions'=NEW.dimensions::jsonb
                          AND (expected.line->>'amount')::numeric=NEW.amount
                          AND jsonb_array_length(fx.snapshot::jsonb #> '{posting_document,lines}')=
                              (SELECT count(*) FROM accounting.line WHERE entry_id=e.id)
                    )))
                AND EXISTS (
                    SELECT 1 FROM accounting.late_cost_receipt r
                    JOIN accounting.entry original ON original.id=r.entry_id
                    JOIN accounting.line credit ON credit.entry_id=original.id AND credit.side='credit'
                    WHERE original.organization_id=e.organization_id AND original.rule_version='period-expense-fx-v1'
                    AND original.posting_date<=e.posting_date
                    AND position=('supplier-expense-fx:'||r.expense_id||':'||r.source_version)
                    AND credit.account_id=NEW.account_id AND credit.dimensions::jsonb=NEW.dimensions::jsonb
                    AND (NEW.currency='BYN' OR credit.currency=NEW.currency)
                )
            THEN RETURN NULL; END IF;
            RAISE EXCEPTION 'Foreign supplier expense positions require their dedicated reviewed confirmation';
        END $fx$;
        CREATE CONSTRAINT TRIGGER verified_foreign_period_expense_position AFTER INSERT ON accounting.line
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        WHEN ((NEW.dimensions->>'settlement_document') ~ '^supplier-expense-fx:[1-9][0-9]*:[1-9][0-9]*$'
              AND NEW.dimensions->>'supplier_fx_expense_origin_id'=
                    split_part(NEW.dimensions->>'settlement_document',':',2))
        EXECUTE FUNCTION accounting.guard_foreign_period_expense_position();
    """)
    for function, old, new in _patches():
        _replace(function, old, new)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
       LOCK TABLE procurement.additional_expense_revision IN ACCESS EXCLUSIVE MODE;
       DO $history$ BEGIN
          IF EXISTS (SELECT 1 FROM procurement.additional_expense_revision WHERE document->>'expense_scope'='period'
                     AND document->>'currency' IN ('USD','EUR')) THEN
             RAISE EXCEPTION 'Cannot downgrade with foreign period expense history';
          END IF;
       END $history$;
    """)
    for function, old, new in reversed(_patches()):
        _replace(function, new, old)
    op.execute("DROP TRIGGER verified_foreign_period_expense_position ON accounting.line")
    op.execute("DROP FUNCTION accounting.guard_foreign_period_expense_position()")
    op.execute("DROP FUNCTION accounting.foreign_period_expense_payee_matches(integer,text,jsonb,text,text)")
    op.execute("DROP FUNCTION accounting.period_expense_fx_projection(jsonb,jsonb)")
