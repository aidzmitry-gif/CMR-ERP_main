"""Post approved foreign advance repayments and retain their exact source balances."""

from importlib import import_module

from alembic import op

revision = "0292"
down_revision = "0291"
branch_labels = None
depends_on = None

_replace = import_module("migrations.versions.0262_byn_cash_supplier_fx_payment")._replace
_receipt = "accounting.verify_foreign_bank_receipt(accounting.bank_import_receipt,accounting.entry,finance.bank_transaction)"
_line = "accounting.require_foreign_customer_advance_receipt()"
_request = "accounting.protect_return_payout_request()"
_request_source = "accounting.verify_advance_payout_request(accounting.return_payout_request)"
_commit = "accounting.verify_return_payout_commit()"
_ordinary = "snapshot->'return_payout'->'approval'->>'request_id'"
_advance = "snapshot #>> '{foreign_settlement,advance_payout,approval,request_id}'"
_extra_line = "OR r.snapshot::jsonb #> '{foreign_settlement,excess_advance,advance_dimensions}'=NEW.dimensions::jsonb"
_signature = (
    "accounting.verify_fx_advance_payment(accounting.bank_import_receipt,accounting.entry,"
    "finance.bank_transaction,accounting.line,jsonb,jsonb)"
)

_patches = (
    (_receipt, "DECLARE excess jsonb := proof->'excess_advance';",
     "DECLARE excess jsonb := proof->'excess_advance';\n    DECLARE advance_payout jsonb := proof->'advance_payout';"),
    (_receipt, "IF (excess IS NOT NULL) IS DISTINCT FROM", """IF (advance_payout IS NOT NULL) IS DISTINCT FROM (cmd ? 'advance_payout_request_id')
         OR (advance_payout IS NOT NULL AND (s.direction<>'payment' OR s.currency NOT IN ('USD','EUR')
             OR cmd->>'cash_activity' IS DISTINCT FROM 'operating' OR advance IS NOT NULL OR excess IS NOT NULL
             OR jsonb_typeof(advance_payout) IS DISTINCT FROM 'object' OR cmd ? 'advance_invoice_id'
             OR cmd ? 'supplier_payment_plan' OR cmd ? 'supplier_payment_return' OR r.snapshot::jsonb ? 'return_payout'))
         OR (s.direction='payment' AND starts_with(cmd #>> '{settlement_dimensions,settlement_document}','customer-advance:fx:')
             AND advance_payout IS NULL) THEN
        RAISE EXCEPTION 'Advance payment requires an approved advance payout';
      END IF;
      IF (excess IS NOT NULL) IS DISTINCT FROM"""),
    (_receipt, "OR (advance IS NULL AND (fx_policy->>'settlement_allocation'",
     "OR (advance IS NULL AND advance_payout IS NULL AND (fx_policy->>'settlement_allocation'"),
    (_receipt, "OR abs(settlement_before.original)<settlement_nominal OR settlement_before.original*settlement_before.book<0",
     "OR abs(settlement_before.original)<settlement_nominal "
     "OR (advance_payout IS NULL AND settlement_before.original*settlement_before.book<0)"),
    (_receipt, "      IF NOT byn_payment THEN\n        cash_original_after :=", """      IF advance_payout IS NOT NULL THEN
        carrying := accounting.verify_fx_advance_payment(r,e,s,settlement_line,fx_policy,advance_payout);
      END IF;
      IF NOT byn_payment THEN
        cash_original_after :="""),
    (_line, _extra_line, _extra_line + """
               OR (r.snapshot #> '{foreign_settlement,advance_payout}' IS NOT NULL
                   AND r.command::jsonb->'settlement_dimensions'=NEW.dimensions::jsonb)"""),
    (_request, f"AND {_ordinary} = NEW.id::text;",
     f"AND (CASE WHEN NEW.advance_entry_id IS NULL THEN {_ordinary} ELSE {_advance} END) = NEW.id::text;"),
    (_commit, f"(NEW.{_ordinary})::integer", f"coalesce(NEW.{_ordinary},NEW.{_advance})::integer"),
    (_commit, f"AND {_ordinary} = request_id::text;",
     f"AND (CASE WHEN approval.advance_entry_id IS NULL THEN {_ordinary} ELSE {_advance} END) = request_id::text;"),
    (_request_source, "request.amount>least(nominal,balance-reserved)", """request.amount>least(nominal-(
                SELECT coalesce(sum(b.amount),0) FROM accounting.bank_import_receipt b
                WHERE b.organization_id=request.organization_id AND
                    b.snapshot #>> '{foreign_settlement,advance_payout,advance_entry_id}'=request.advance_entry_id::text
            ),balance-reserved)"""),
    (_request_source, "SELECT coalesce(sum(q.amount),0) INTO reserved", f"""SELECT coalesce(sum(q.amount-(
                SELECT coalesce(sum(p.amount),0) FROM accounting.bank_import_receipt p
                WHERE p.organization_id=request.organization_id AND p.{_advance}=q.id::text
            )),0) INTO reserved"""),
)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      CREATE FUNCTION accounting.verify_fx_advance_payment(
        r accounting.bank_import_receipt, e accounting.entry, s finance.bank_transaction,
        settled accounting.line, fx_policy jsonb, payout jsonb
      ) RETURNS numeric LANGUAGE plpgsql AS $payment$
      DECLARE q accounting.return_payout_request;
      DECLARE anchor accounting.bank_import_receipt;
      DECLARE split jsonb;
      DECLARE paid numeric;
      DECLARE used_book numeric;
      DECLARE request_paid numeric;
      DECLARE prior jsonb;
      DECLARE original_left numeric;
      DECLARE book_left numeric;
      BEGIN
        PERFORM 1 FROM accounting.organization WHERE id=r.organization_id FOR UPDATE;
        SELECT * INTO q FROM accounting.return_payout_request
          WHERE id=(r.command->>'advance_payout_request_id')::int AND organization_id=r.organization_id FOR UPDATE;
        SELECT * INTO anchor FROM accounting.bank_import_receipt
          WHERE entry_id=q.advance_entry_id AND organization_id=r.organization_id AND digest=q.receipt_digest;
        split := anchor.snapshot #> '{foreign_settlement,excess_advance}';
        IF q.id IS NULL OR q.state<>'approved' OR q.advance_entry_id IS NULL OR anchor.entry_id IS NULL
          OR split IS NULL OR anchor.entry_id>=e.id OR anchor.posting_date>e.posting_date
          OR (q.decided_at AT TIME ZONE 'Europe/Minsk')::date>e.posting_date
          OR fx_policy->>'customer_advance_account' IS DISTINCT FROM settled.account_code
          OR fx_policy->>'settlement_allocation' IS DISTINCT FROM 'proportional_carrying'
          OR fx_policy->'monetary_accounts' ? settled.account_code
          OR e.policy_id IS DISTINCT FROM (SELECT p.id FROM accounting.policy p
               WHERE p.organization_id=e.organization_id AND p.effective_from<=e.posting_date
               ORDER BY p.effective_from DESC,p.id DESC LIMIT 1)
          OR settled.account_id IS DISTINCT FROM (SELECT a.id FROM accounting.account a
               WHERE a.organization_id=e.organization_id AND a.code=settled.account_code AND a.valid_from<=e.posting_date
               ORDER BY a.valid_from DESC,a.id DESC LIMIT 1)
          OR NOT EXISTS (SELECT 1 FROM accounting.account a WHERE a.id=settled.account_id
               AND a.category='liability' AND a.currency_tracking AND NOT a.cash AND NOT a.quantity_tracking)
          OR settled.account_code IS DISTINCT FROM split->>'advance_account'
          OR settled.dimensions::jsonb IS DISTINCT FROM split->'advance_dimensions'
          OR nullif(btrim(s.payer_unp),'') IS NULL OR s.payer_unp IS DISTINCT FROM settled.dimensions->>'counterparty_unp'
          OR s.currency IS DISTINCT FROM split->>'currency' OR s.currency IS DISTINCT FROM payout->>'currency'
          OR r.amount IS DISTINCT FROM s.amount OR r.amount IS DISTINCT FROM (payout->>'amount_original')::numeric
          OR anchor.entry_id::text IS DISTINCT FROM payout->>'advance_entry_id'
          OR anchor.digest IS DISTINCT FROM payout->>'advance_digest'
          OR q.id::text IS DISTINCT FROM payout #>> '{approval,request_id}'
          OR accounting.financial_sha(jsonb_build_object('request_id',q.id,'request_digest',q.request_digest,
             'director',q.director,'reason',q.decision_reason,'decision','approved'))
             IS DISTINCT FROM payout #>> '{approval,digest}' THEN
            RAISE EXCEPTION 'Advance payout does not match the approved source and bank recipient';
        END IF;
        SELECT coalesce(sum(b.amount),0), coalesce(sum((b.snapshot #>> '{foreign_settlement,allocated_book_amount}')::numeric),0),
            coalesce(sum(b.amount) FILTER (WHERE b.snapshot #>> '{foreign_settlement,advance_payout,approval,request_id}'=q.id::text),0),
            coalesce(jsonb_agg(jsonb_build_object('entry_id',b.entry_id,'digest',b.digest) ORDER BY b.entry_id),'[]'::jsonb)
          INTO paid,used_book,request_paid,prior FROM accounting.bank_import_receipt b
          WHERE b.organization_id=r.organization_id
            AND b.snapshot #>> '{foreign_settlement,advance_payout,advance_entry_id}'=anchor.entry_id::text;
        original_left := (split->>'advance_original')::numeric-paid;
        book_left := (split->>'advance_byn')::numeric-used_book;
        IF prior IS DISTINCT FROM payout->'prior_payments'
          OR original_left IS DISTINCT FROM (payout->>'before_original')::numeric
          OR book_left IS DISTINCT FROM (payout->>'before_byn')::numeric
          OR original_left<s.amount OR book_left<0 OR request_paid+s.amount>q.amount
          OR q.amount-request_paid-s.amount IS DISTINCT FROM (payout #>> '{approval,remaining_original}')::numeric
          OR EXISTS (
              SELECT 1 FROM accounting.entry h JOIN accounting.line l ON l.entry_id=h.id
              WHERE h.organization_id=e.organization_id AND h.posting_date>e.posting_date
                AND l.currency IN (s.currency,'BYN') AND (l.account_code,l.dimensions::jsonb) IN (
                    (settled.account_code,settled.dimensions::jsonb),
                    (r.bank_account,r.command::jsonb->'bank_dimensions'))
          ) THEN RAISE EXCEPTION 'Advance payout exceeds the verified source balance, approval or chronology'; END IF;
        RETURN div(2*book_left*100*s.amount+original_left,2*original_left)/100;
      END $payment$;
    """)
    for signature, old, new in _patches:
        _replace(signature, old, new)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
       LOCK TABLE accounting.return_payout_request, accounting.bank_import_receipt IN ACCESS EXCLUSIVE MODE;
       DO $history$ BEGIN
         IF EXISTS (SELECT 1 FROM accounting.bank_import_receipt WHERE command::jsonb ? 'advance_payout_request_id')
           THEN RAISE EXCEPTION 'Advance payout history requires its verified settlement'; END IF;
       END $history$;
    """)
    for signature, old, new in reversed(_patches):
        _replace(signature, new, old)
    op.execute(f"DROP FUNCTION {_signature}")
