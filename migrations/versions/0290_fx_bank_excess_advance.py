"""Bind the debt and advance legs of one foreign statement receipt."""

from importlib import import_module

from alembic import op

revision = "0290"
down_revision = "0289"
branch_labels = None
depends_on = None

_base = import_module("migrations.versions.0241_foreign_customer_advance")
_replace = import_module("migrations.versions.0262_byn_cash_supplier_fx_payment")._replace
_receipt = _base.RECEIPT_SIG
_advance = _base.ADVANCE_SIG
_line_trigger = "accounting.require_foreign_customer_advance_receipt()"
_count = "cardinality(booked)"
_mapping_anchor = "      SELECT * INTO mapping FROM accounting.bank_account_mapping"
_prior_advance_analytics = """(cmd->'settlement_dimensions' IS DISTINCT FROM '{}'::jsonb
             AND cmd->'settlement_dimensions' IS DISTINCT FROM dimensions)
         OR EXISTS (SELECT 1 FROM wms.physical_shipment_act WHERE organization_id=r.organization_id
                    AND document_id=invoice.id)
         OR EXISTS (SELECT 1 FROM accounting.line l JOIN accounting.entry h ON h.id=l.entry_id
                    WHERE h.organization_id=r.organization_id
                      AND l.dimensions->>'settlement_document'='sales:document:'||invoice.id)"""

_patches = (
    (_advance, "DECLARE advance jsonb := proof->'customer_advance';", """DECLARE excess jsonb := proof->'excess_advance';
    DECLARE advance jsonb := CASE WHEN excess IS NULL THEN proof->'customer_advance'
                                  ELSE (excess->'contract') || excess END;"""),
    (_advance, "IF line_count<>2 OR s.direction<>'receipt' OR cash_line.cash_activity<>'operating'\n"
     "         OR cash_line.amount IS DISTINCT FROM (proof->>'allocated_book_amount')::numeric",
     "IF (excess IS NULL AND (line_count<>2 OR cash_line.amount IS DISTINCT FROM "
     "(proof->>'allocated_book_amount')::numeric)) OR s.direction<>'receipt' OR cash_line.cash_activity<>'operating'"),
    (_advance, "(cmd->>'advance_invoice_id')::int FOR NO KEY UPDATE OF d;",
     "coalesce(cmd->>'advance_invoice_id',cmd->>'excess_advance_invoice_id')::int FOR NO KEY UPDATE OF d;"),
    (_advance, "invoice.status NOT IN ('issued','posted')",
     "(invoice.status NOT IN ('issued','posted') AND (excess IS NULL OR invoice.status<>'paid'))"),
    (_advance, f"         OR {_prior_advance_analytics} THEN",
     f"""         OR (excess IS NULL AND ({_prior_advance_analytics}))
         OR (excess IS NOT NULL AND cmd->'settlement_dimensions' IS DISTINCT FROM
             jsonb_set(dimensions,'{{settlement_document}}',to_jsonb('sales:document:'||invoice.id))) THEN"""),
    (_advance, "      SELECT coalesce(sum(amount),0) INTO prior",
     "      IF excess IS NOT NULL THEN RETURN; END IF;\n      SELECT coalesce(sum(amount),0) INTO prior"),
    (_receipt, "DECLARE settlement_nominal numeric := CASE WHEN byn_payment THEN (cmd->>'settlement_amount')::numeric "
     "ELSE s.amount END;",
     """DECLARE excess jsonb := proof->'excess_advance';
    DECLARE ordinary_count integer;
    DECLARE settlement_nominal numeric := CASE WHEN byn_payment THEN (cmd->>'settlement_amount')::numeric
        ELSE coalesce((excess->>'debt_original')::numeric,s.amount) END;"""),
    (_receipt, _mapping_anchor, """      IF (excess IS NOT NULL) IS DISTINCT FROM (cmd ? 'excess_advance_invoice_id') OR
         (excess IS NOT NULL AND (jsonb_typeof(excess) IS DISTINCT FROM 'object' OR s.direction<>'receipt'
             OR s.currency NOT IN ('USD','EUR') OR advance IS NOT NULL OR cmd ? 'advance_invoice_id'
             OR cmd ? 'supplier_payment_plan' OR cmd ? 'supplier_payment_return'
             OR r.snapshot::jsonb ? 'return_payout' OR cmd->>'cash_activity' IS DISTINCT FROM 'operating'
             OR coalesce(r.settlement_account,'') !~ '^62([.]|$)'
             OR (excess->>'debt_original')::numeric IS NULL OR NOT (0<settlement_nominal AND settlement_nominal<s.amount)
         )) THEN RAISE EXCEPTION 'Foreign overpayment requires one incoming statement and explicit advance'; END IF;
""" + _mapping_anchor),
    (_receipt, f"      IF {_count} NOT IN (2,4) OR {_count} IS NULL", f"""      ordinary_count := {_count} - CASE WHEN excess IS NULL THEN 0
          WHEN (excess->>'advance_rounding_adjustment_byn')::numeric=0 THEN 1 ELSE 2 END;
      IF ordinary_count NOT IN (2,4) OR {_count} IS NULL"""),
    (_receipt, "OR settlement_line.amount <> cash_line.amount", """OR settlement_line.amount IS DISTINCT FROM (CASE WHEN excess IS NULL THEN cash_line.amount
              ELSE div(2*settlement_nominal*cash_line.rate*100+cash_line.rate_scale,2::numeric*cash_line.rate_scale)/100 END)"""),
    (_receipt, "difference := cash_line.amount - (proof->>'allocated_book_amount')::numeric;",
     "difference := settlement_line.amount - (proof->>'allocated_book_amount')::numeric;"),
    (_receipt, f"      IF (difference=0 AND {_count}<>2) OR (difference<>0 AND (\n          {_count}<>4",
     """      IF excess IS NOT NULL THEN
        IF settlement_before.original IS DISTINCT FROM settlement_nominal THEN
          RAISE EXCEPTION 'Foreign overpayment must settle the full exact receivable';
        END IF;
        PERFORM accounting.verify_fx_bank_excess(r,e,s,booked,ordinary_count,fx_policy,proof);
      END IF;
      IF (difference=0 AND ordinary_count<>2) OR (difference<>0 AND (
          ordinary_count<>4"""),
    (_line_trigger, "AND r.snapshot::jsonb->'foreign_settlement'->'customer_advance'->'dimensions'=NEW.dimensions::jsonb",
     """AND (r.snapshot::jsonb #> '{foreign_settlement,customer_advance,dimensions}'=NEW.dimensions::jsonb
               OR r.snapshot::jsonb #> '{foreign_settlement,excess_advance,advance_dimensions}'=NEW.dimensions::jsonb)"""),
    ("accounting.verify_foreign_return_payout(accounting.bank_import_receipt)", "IF used+share>incoming.amount THEN",
     """IF used+share>coalesce((incoming.snapshot #>> '{foreign_settlement,excess_advance,debt_original}')::numeric,
                                incoming.amount) THEN"""),
)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      CREATE FUNCTION accounting.verify_fx_bank_excess(
        r accounting.bank_import_receipt, e accounting.entry, s finance.bank_transaction,
        booked accounting.line[], ordinary_count integer, fx_policy jsonb, proof jsonb
      ) RETURNS void LANGUAGE plpgsql AS $excess$
      DECLARE split jsonb := proof->'excess_advance';
      DECLARE cash_line accounting.line := booked[1];
      DECLARE debt_line accounting.line := booked[2];
      DECLARE advance_line accounting.line := booked[ordinary_count+1];
      DECLARE rounding_line accounting.line := booked[ordinary_count+2];
      DECLARE nominal numeric := s.amount-debt_line.original_amount;
      DECLARE advance_value numeric := cash_line.amount-debt_line.amount;
      DECLARE carry numeric := advance_value-advance_line.amount;
      BEGIN
        IF r.amount IS DISTINCT FROM s.amount OR (split->>'currency') IS DISTINCT FROM s.currency
           OR (split->>'source_original')::numeric IS DISTINCT FROM s.amount
           OR (split->>'source_byn')::numeric IS DISTINCT FROM cash_line.amount
           OR (split->>'debt_byn')::numeric IS DISTINCT FROM debt_line.amount OR debt_line.amount<=0
           OR (split->>'advance_original')::numeric IS DISTINCT FROM nominal
           OR (split->>'advance_byn')::numeric IS DISTINCT FROM advance_value OR advance_value<=0
           OR (split->>'advance_rounding_adjustment_byn')::numeric IS DISTINCT FROM carry
           OR advance_line.id IS NULL OR advance_line.cash OR advance_line.category<>'liability'
           OR advance_line.side<>'credit' OR advance_line.currency<>s.currency
           OR advance_line.account_code IS DISTINCT FROM split->>'advance_account'
           OR advance_line.account_id IS DISTINCT FROM (split->>'advance_account_version_id')::int
           OR advance_line.dimensions::jsonb IS DISTINCT FROM split->'advance_dimensions'
           OR advance_line.cash_activity IS NOT NULL OR advance_line.original_amount IS DISTINCT FROM nominal
           OR ROW(advance_line.rate,advance_line.rate_scale,advance_line.rate_date,advance_line.rate_source)
             IS DISTINCT FROM ROW(cash_line.rate,cash_line.rate_scale,cash_line.rate_date,cash_line.rate_source)
           OR advance_line.amount IS DISTINCT FROM
                div(2*nominal*cash_line.rate*100+cash_line.rate_scale,2::numeric*cash_line.rate_scale)/100
           OR (carry=0 AND rounding_line.id IS NOT NULL)
           OR (carry<>0 AND (rounding_line.id IS NULL OR rounding_line.cash OR rounding_line.currency<>'BYN'
                OR rounding_line.account_id<>advance_line.account_id OR rounding_line.category<>'liability'
                OR rounding_line.dimensions::jsonb IS DISTINCT FROM advance_line.dimensions::jsonb
                OR rounding_line.side<>(CASE WHEN carry>0 THEN 'credit' ELSE 'debit' END)
                OR rounding_line.amount<>abs(carry) OR rounding_line.original_amount IS NOT NULL
                OR rounding_line.cash_activity IS NOT NULL OR rounding_line.rate IS NOT NULL
                OR rounding_line.rate_date IS NOT NULL OR rounding_line.rate_scale IS NOT NULL
                OR rounding_line.rate_source IS NOT NULL)) THEN
          RAISE EXCEPTION 'Foreign overpayment advance differs from its verified statement split';
        END IF;
        PERFORM accounting.verify_foreign_customer_advance(
            r,e,s,cash_line,advance_line,cardinality(booked),fx_policy,proof);
        IF EXISTS (
            SELECT 1 FROM accounting.entry h JOIN accounting.line l ON l.entry_id=h.id
            WHERE h.organization_id=e.organization_id AND h.posting_date>e.posting_date
              AND l.currency IN (s.currency,'BYN') AND (l.account_code,l.dimensions::jsonb) IN (
                (cash_line.account_code,cash_line.dimensions::jsonb),
                (debt_line.account_code,debt_line.dimensions::jsonb),
                (advance_line.account_code,advance_line.dimensions::jsonb)
              )
        ) THEN RAISE EXCEPTION 'Foreign overpayment has later position history'; END IF;
      END $excess$;
    """)
    for signature, old, new in _patches:
        _replace(signature, old, new)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.bank_import_receipt IN ACCESS EXCLUSIVE MODE;
      DO $history$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.bank_import_receipt WHERE command::jsonb ? 'excess_advance_invoice_id')
          THEN RAISE EXCEPTION 'Foreign overpayment history requires its receipt guard'; END IF;
      END $history$;
    """)
    for signature, old, new in reversed(_patches):
        _replace(signature, new, old)
    op.execute("""
      DROP FUNCTION accounting.verify_fx_bank_excess(accounting.bank_import_receipt,accounting.entry,
          finance.bank_transaction,accounting.line[],integer,jsonb,jsonb);
    """)
