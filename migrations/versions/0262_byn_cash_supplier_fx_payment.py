"""Verify an explicit foreign supplier settlement paid from a BYN statement."""

from alembic import op

revision = "0262"
down_revision = "0261"
branch_labels = None
depends_on = None

RECEIPT = "accounting.verify_foreign_bank_receipt(accounting.bank_import_receipt,accounting.entry,finance.bank_transaction)"

LEGACY_CASH_LINES = """         OR cash_line.currency <> s.currency OR settlement_line.currency <> s.currency
         OR cash_line.original_amount IS DISTINCT FROM s.amount
         OR settlement_line.original_amount IS DISTINCT FROM s.amount
         OR cash_line.rate IS DISTINCT FROM (quote->>'rate')::numeric
         OR cash_line.rate_scale IS DISTINCT FROM (quote->>'rate_scale')::int
         OR cash_line.rate_date IS DISTINCT FROM s.occurred_on
         OR cash_line.rate_source IS DISTINCT FROM quote->>'rate_source'
         OR ROW(settlement_line.rate,settlement_line.rate_scale,settlement_line.rate_date,settlement_line.rate_source)
            IS DISTINCT FROM ROW(cash_line.rate,cash_line.rate_scale,cash_line.rate_date,cash_line.rate_source)
         OR cash_line.amount <> round(s.amount * cash_line.rate / cash_line.rate_scale, 2)"""

VERIFIED_CASH_LINES = """         OR cash_line.currency <> s.currency OR settlement_line.currency <> settlement_currency
         OR settlement_line.original_amount IS DISTINCT FROM settlement_nominal
         OR settlement_line.rate IS DISTINCT FROM (quote->>'rate')::numeric
         OR settlement_line.rate_scale IS DISTINCT FROM (quote->>'rate_scale')::int
         OR settlement_line.rate_date IS DISTINCT FROM s.occurred_on
         OR settlement_line.rate_source IS DISTINCT FROM quote->>'rate_source'
         OR (CASE WHEN byn_payment THEN
                  cash_line.original_amount IS NOT NULL OR cash_line.rate IS NOT NULL
                  OR cash_line.rate_scale IS NOT NULL OR cash_line.rate_date IS NOT NULL OR cash_line.rate_source IS NOT NULL
                  OR cash_line.amount IS DISTINCT FROM s.amount
                  OR cash_line.amount IS DISTINCT FROM div(
                      2 * settlement_nominal * settlement_line.rate * 100 + settlement_line.rate_scale,
                      2::numeric * settlement_line.rate_scale) / 100
            ELSE cash_line.original_amount IS DISTINCT FROM s.amount
                  OR ROW(settlement_line.rate,settlement_line.rate_scale,settlement_line.rate_date,settlement_line.rate_source)
                     IS DISTINCT FROM ROW(cash_line.rate,cash_line.rate_scale,cash_line.rate_date,cash_line.rate_source)
                  OR cash_line.amount <> round(s.amount * cash_line.rate / cash_line.rate_scale, 2) END)"""

LEGACY_BALANCES = """      SELECT * INTO settlement_before FROM accounting.foreign_bank_position_at_entry(e, settlement_line, s.currency);
      SELECT * INTO cash_before FROM accounting.foreign_bank_position_at_entry(e, cash_line, s.currency);
      IF (s.direction='receipt' AND settlement_before.original <= 0)
         OR (s.direction='payment' AND settlement_before.original >= 0)
         OR abs(settlement_before.original)<s.amount OR settlement_before.original*settlement_before.book<0
         OR cash_before.original<0 OR cash_before.book<0 THEN"""

VERIFIED_BALANCES = """      SELECT * INTO settlement_before
        FROM accounting.foreign_bank_position_at_entry(e, settlement_line, settlement_currency);
      IF NOT byn_payment THEN
        SELECT * INTO cash_before FROM accounting.foreign_bank_position_at_entry(e, cash_line, s.currency);
      ELSE
        SELECT 0 AS original,0 AS book INTO cash_before;
      END IF;
      IF (s.direction='receipt' AND settlement_before.original <= 0)
         OR (s.direction='payment' AND settlement_before.original >= 0)
         OR abs(settlement_before.original)<settlement_nominal OR settlement_before.original*settlement_before.book<0
         OR (NOT byn_payment AND (cash_before.original<0 OR cash_before.book<0)) THEN"""

LEGACY_CARRYING = """      cash_original_after := cash_before.original + CASE WHEN s.direction='receipt' THEN s.amount ELSE -s.amount END;
      cash_book_after := cash_before.book +
          CASE WHEN s.direction='receipt' THEN cash_line.amount ELSE -cash_line.amount END;
      IF carrying IS DISTINCT FROM (proof->>'allocated_book_amount')::numeric
         OR cash_original_after<0 OR cash_book_after<0 OR (cash_original_after=0 AND cash_book_after<>0)
         OR cash_book_after IS DISTINCT FROM (proof->>'cash_book_after')::numeric THEN"""

VERIFIED_CARRYING = """      IF NOT byn_payment THEN
        cash_original_after := cash_before.original + CASE WHEN s.direction='receipt' THEN s.amount ELSE -s.amount END;
        cash_book_after := cash_before.book +
            CASE WHEN s.direction='receipt' THEN cash_line.amount ELSE -cash_line.amount END;
      END IF;
      IF carrying IS DISTINCT FROM (proof->>'allocated_book_amount')::numeric
         OR cash_original_after<0 OR cash_book_after<0 OR (cash_original_after=0 AND cash_book_after<>0)
         OR cash_book_after IS DISTINCT FROM (proof->>'cash_book_after')::numeric THEN"""

GUARD_SETTLEMENT = """      IF byn_payment AND (
         s.direction IS DISTINCT FROM 'payment' OR coalesce(settlement_currency,'') NOT IN ('USD','EUR')
         OR jsonb_typeof(cmd->'settlement_amount') IS DISTINCT FROM 'string'
         OR settlement_nominal IS NULL OR settlement_nominal<=0 OR settlement_nominal>=1e18
         OR scale(trim_scale(settlement_nominal))>2
         OR r.settlement_account !~ '^60([.]|$)'
         OR coalesce(cmd->'settlement_dimensions'->>'settlement_document','')
             !~ '^supplier-expense-fx:[1-9][0-9]*:[1-9][0-9]*$'
         OR (cmd->'settlement_dimensions'->>'supplier_fx_expense_origin_id') IS DISTINCT FROM
              split_part(cmd->'settlement_dimensions'->>'settlement_document',':',2)
         OR cmd ? 'advance_invoice_id'
         OR lower(btrim(s.payer_name)) IS DISTINCT FROM lower(btrim(cmd #>> '{settlement_dimensions,counterparty}'))
      ) THEN RAISE EXCEPTION 'BYN payment requires its exact foreign supplier and rate'; END IF;
      SELECT * INTO mapping FROM accounting.bank_account_mapping"""

VERIFIED_SOURCE_EVIDENCE = """      IF byn_payment AND (
         (proof->'settlement_basis')-ARRAY['organization_id','policy_id','input','source_lines','prior_valuations']
              IS DISTINCT FROM '{}'::jsonb
         OR proof->>'settlement_basis_digest' IS DISTINCT FROM accounting.financial_sha(proof->'settlement_basis')
         OR proof #> '{settlement_basis,input}' IS DISTINCT FROM jsonb_build_object(
              'policy_id',e.policy_id,'posting_date',e.posting_date,'account',settlement_line.account_code,
              'dimensions',settlement_line.dimensions::jsonb,'amount',cmd->'settlement_amount','rate',quote)
         OR proof #>> '{settlement_basis,organization_id}' IS DISTINCT FROM e.organization_id::text
         OR proof #>> '{settlement_basis,policy_id}' IS DISTINCT FROM e.policy_id::text
         OR proof #> '{settlement_basis,source_lines}' IS DISTINCT FROM (
              SELECT coalesce(jsonb_agg(jsonb_build_object(
                'entry_id',prior.id,'entry_digest',prior.digest,'line_id',ledger_line.id,'side',ledger_line.side,
                'original_amount',ledger_line.original_amount::text,'amount',ledger_line.amount::text)
                ORDER BY prior.id,ledger_line.id),'[]'::jsonb)
              FROM accounting.entry prior JOIN accounting.line ledger_line ON ledger_line.entry_id=prior.id
              WHERE prior.organization_id=e.organization_id AND prior.id<e.id AND prior.posting_date<=e.posting_date
                AND ledger_line.account_code=settlement_line.account_code
                AND ledger_line.dimensions::jsonb=settlement_line.dimensions::jsonb
                AND ledger_line.currency=settlement_currency)
         OR proof #> '{settlement_basis,prior_valuations}' IS DISTINCT FROM (
              SELECT coalesce(jsonb_agg(jsonb_build_object(
                'receipt_id',fx.id,'receipt_digest',fx.digest,'entry_id',prior.id,'entry_digest',prior.digest)
                ORDER BY prior.id),'[]'::jsonb)
              FROM accounting.entry prior JOIN accounting.fx_revaluation_receipt fx ON fx.entry_id=prior.id
              WHERE prior.organization_id=e.organization_id AND prior.id<e.id AND prior.posting_date<=e.posting_date
                AND prior.operation='fx_revaluation')
      ) THEN RAISE EXCEPTION 'BYN supplier payment receipt requires exact settlement evidence'; END IF;
      difference := cash_line.amount"""


def _patches():
    bank_guard = "accounting.guard_bank_import_receipt()"
    return (
        (bank_guard, "IF source_row.currency <> 'BYN' THEN",
         """IF source_row.currency='BYN' AND e.rule_version='bank-fx-v1' THEN
    PERFORM accounting.require_new_byn_supplier_payment(e,NEW,source_row);
  END IF;
  IF source_row.currency <> 'BYN' OR e.rule_version='bank-fx-v1' THEN"""),
        ("accounting.foreign_bank_position_at_entry(accounting.entry,accounting.line,text)",
         "bank.snapshot->'source_snapshot'->>'currency'=currency_code", "bank.command->'rate'->>'currency'=currency_code"),
        (RECEIPT, """    BEGIN
      IF e.id IS NULL""", """    DECLARE byn_payment boolean := s.currency='BYN';
    DECLARE settlement_currency text := CASE WHEN byn_payment THEN quote->>'currency' ELSE s.currency END;
    DECLARE settlement_nominal numeric := CASE WHEN byn_payment THEN (cmd->>'settlement_amount')::numeric ELSE s.amount END;
    BEGIN
      IF e.id IS NULL"""),
        (RECEIPT, "OR s.currency NOT IN ('USD','EUR') OR s.source_provider IS NULL",
         "OR s.currency NOT IN ('BYN','USD','EUR') OR s.source_provider IS NULL OR (NOT byn_payment AND cmd ? 'settlement_amount')"),
        (RECEIPT, "OR quote->>'currency' IS DISTINCT FROM s.currency", "OR quote->>'currency' IS DISTINCT FROM settlement_currency"),
        (RECEIPT, "      SELECT * INTO mapping FROM accounting.bank_account_mapping", GUARD_SETTLEMENT),
        (RECEIPT, LEGACY_CASH_LINES, VERIFIED_CASH_LINES),
        (RECEIPT, "      difference := cash_line.amount", VERIFIED_SOURCE_EVIDENCE),
        (RECEIPT, LEGACY_BALANCES, VERIFIED_BALANCES),
        (RECEIPT, "numerator := abs(settlement_before.book)*100*s.amount;",
         "numerator := abs(settlement_before.book)*100*settlement_nominal;"),
        (RECEIPT, LEGACY_CARRYING, VERIFIED_CARRYING),
    )


def _replace(function, old, new):
    op.execute(f"""
      DO $change$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected BYN supplier payment SQL definition for %', '{function}';
        END IF;
        EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
      END $change$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      CREATE FUNCTION accounting.require_new_byn_supplier_payment(
          e accounting.entry, r accounting.bank_import_receipt, s finance.bank_transaction
      ) RETURNS void LANGUAGE plpgsql AS $new$
      DECLARE currency_code text := r.command #>> '{rate,currency}';
      DECLARE analytics jsonb := r.command::jsonb->'settlement_dimensions';
      BEGIN
        PERFORM 1 FROM accounting.organization WHERE id=e.organization_id FOR UPDATE;
        IF NOT EXISTS (SELECT 1 FROM public.ref_currency c WHERE c.code=currency_code AND c.is_active)
           OR NOT accounting.foreign_period_expense_payee_matches(
                r.organization_id,r.settlement_account,analytics,s.payer_name,s.payer_unp)
           OR e.policy_id IS DISTINCT FROM (
                SELECT p.id FROM accounting.policy p WHERE p.organization_id=e.organization_id
                    AND p.effective_from<=e.posting_date ORDER BY p.effective_from DESC,p.id DESC LIMIT 1)
           OR EXISTS (
                SELECT 1 FROM accounting.entry later JOIN accounting.line l ON l.entry_id=later.id
                WHERE later.organization_id=e.organization_id AND (later.posting_date>e.posting_date
                      OR (later.posting_date=e.posting_date AND later.id>e.id))
                  AND l.account_code=r.settlement_account AND l.dimensions::jsonb=analytics
                  AND l.currency IN ('BYN',currency_code)
           )
           OR EXISTS (
                SELECT 1 FROM accounting.fx_revaluation_receipt fx
                CROSS JOIN LATERAL jsonb_array_elements(fx.snapshot::jsonb #> '{basis,source_lines}') AS source(position)
                WHERE fx.organization_id=e.organization_id AND (fx.command->>'posting_date')::date>e.posting_date
                  AND source.position->>'account'=r.settlement_account AND source.position->>'currency'=currency_code
                  AND source.position->'dimensions'=analytics
           )
        THEN RAISE EXCEPTION 'BYN payment requires an active currency, verified payee and current settlement basis'; END IF;
      END $new$;
    """)
    for function, old, new in _patches():
        _replace(function, old, new)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.bank_import_receipt IN ACCESS EXCLUSIVE MODE;
      DO $history$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.bank_import_receipt WHERE command::jsonb ? 'settlement_amount') THEN
          RAISE EXCEPTION 'Cannot downgrade with BYN payments of foreign supplier expenses';
        END IF;
      END $history$;
    """)
    for function, old, new in reversed(_patches()):
        _replace(function, new, old)
    op.execute("""DROP FUNCTION accounting.require_new_byn_supplier_payment(
        accounting.entry,accounting.bank_import_receipt,finance.bank_transaction)""")
