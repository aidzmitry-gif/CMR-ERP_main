"""Seal reviewed USD/EUR statement settlements in the shared bank register."""
from alembic import op

revision = "0240"
down_revision = "0239"
branch_labels = None
depends_on = None

ANCHOR = "  IF e IS NULL OR e.operation <> 'bank_settlement'"
BYN_SOURCE = "AND currency = 'BYN'"
SUPPORTED_SOURCE = """AND (currency = 'BYN' OR (currency IN ('USD','EUR')
              AND NEW.command->'rate'->>'currency'=currency))"""
FOREIGN_BRANCH = """  IF source_row.currency <> 'BYN' THEN
    PERFORM accounting.verify_foreign_bank_receipt(NEW, e, source_row);
    RETURN NEW;
  END IF;
"""


def _replace_function(fragment, previous, next_body):
    delimiter = "$needle$"
    op.execute(f"""
      DO $install$
      DECLARE body text := pg_get_functiondef('accounting.{fragment}()'::regprocedure);
      BEGIN
        IF strpos(body, {delimiter}{previous}{delimiter})=0 THEN
          RAISE EXCEPTION 'Existing bank guard differs from the expected baseline';
        END IF;
        EXECUTE replace(body, {delimiter}{previous}{delimiter}, {delimiter}{next_body}{delimiter});
      END $install$;
    """)


def upgrade():
    op.execute("""
    CREATE FUNCTION accounting.foreign_bank_position_at_entry(
        target_entry accounting.entry, position_line accounting.line, currency_code text
    ) RETURNS TABLE(original numeric, book numeric)
    LANGUAGE sql STABLE AS $$
      SELECT coalesce(sum(CASE WHEN line.side='debit' THEN 1 ELSE -1 END * line.original_amount), 0),
             coalesce(sum(CASE WHEN line.side='debit' THEN 1 ELSE -1 END * line.amount), 0)
      FROM accounting.entry AS history JOIN accounting.line AS line ON line.entry_id=history.id
      LEFT JOIN accounting.fx_revaluation_receipt AS fx ON fx.entry_id=history.id
      LEFT JOIN accounting.bank_import_receipt AS bank
        ON bank.entry_id=history.id AND history.rule_version='bank-fx-v1'
      WHERE history.organization_id=target_entry.organization_id AND history.id < target_entry.id
        AND history.posting_date <= target_entry.posting_date
        AND line.account_code=position_line.account_code AND line.dimensions::jsonb=position_line.dimensions::jsonb
        AND (
          line.currency=currency_code
          OR (line.currency='BYN' AND EXISTS (
            SELECT 1 FROM jsonb_array_elements(fx.snapshot::jsonb->'adjustments')
              WITH ORDINALITY AS item(adjustment, ordinal)
            WHERE item.adjustment->>'currency'=currency_code
              AND 2*item.ordinal-1=(SELECT count(*) FROM accounting.line
                                    WHERE entry_id=history.id AND id<=line.id)
          ))
          OR (line.currency='BYN' AND bank.snapshot->'source_snapshot'->>'currency'=currency_code
            AND 3=(SELECT count(*) FROM accounting.line WHERE entry_id=history.id AND id<=line.id))
        );
    $$;

    CREATE FUNCTION accounting.verify_foreign_bank_receipt(
        r accounting.bank_import_receipt, e accounting.entry, s finance.bank_transaction
    ) RETURNS void LANGUAGE plpgsql AS $$
    DECLARE fact jsonb := r.snapshot->'source_snapshot';
    DECLARE proof jsonb := r.snapshot->'foreign_settlement';
    DECLARE posting jsonb := r.posting;
    DECLARE cmd jsonb := r.command;
    DECLARE quote jsonb := cmd->'rate';
    DECLARE mapping accounting.bank_account_mapping;
    DECLARE booked accounting.line[];
    DECLARE l accounting.line;
    DECLARE expected jsonb;
    DECLARE cash_line accounting.line;
    DECLARE settlement_line accounting.line;
    DECLARE difference numeric;
    DECLARE direction_side text := CASE WHEN s.direction='receipt' THEN 'debit' ELSE 'credit' END;
    DECLARE other_side text := CASE WHEN s.direction='receipt' THEN 'credit' ELSE 'debit' END;
    DECLARE adjustment_side text;
    DECLARE fx_policy jsonb;
    DECLARE settlement_before record;
    DECLARE cash_before record;
    DECLARE cash_original_after numeric;
    DECLARE cash_book_after numeric;
    DECLARE numerator numeric;
    DECLARE carrying numeric;
    BEGIN
      IF e.id IS NULL OR e.operation <> 'bank_settlement' OR e.rule_version <> 'bank-fx-v1'
         OR e.source IS DISTINCT FROM 'finance:bank-transaction:'||s.id OR r.source <> e.source
         OR e.opening OR e.correction_of IS NOT NULL OR e.source_version <> 1 OR e.actor <> r.actor
         OR s.currency NOT IN ('USD','EUR') OR s.source_provider IS NULL
         OR s.direction NOT IN ('receipt','payment') OR s.match_status <> 'unmatched'
         OR s.payment_id IS NOT NULL OR s.allocation_id IS NOT NULL
         OR r.posting_date IS DISTINCT FROM s.occurred_on OR r.operation_date IS DISTINCT FROM s.occurred_on
         OR r.document_date IS DISTINCT FROM s.occurred_on OR e.posting_date IS DISTINCT FROM s.occurred_on
         OR e.operation_date IS DISTINCT FROM s.occurred_on OR e.document_date IS DISTINCT FROM s.occurred_on
         OR e.policy_id IS DISTINCT FROM (cmd->>'policy_id')::int
         OR r.request_key IS DISTINCT FROM (r.request_key::uuid)::text
         OR cmd->>'request_key' IS DISTINCT FROM r.request_key
         OR (cmd->>'source_transaction_id')::int IS DISTINCT FROM s.id
         OR cmd->>'source_digest' IS DISTINCT FROM r.source_digest
         OR fact IS DISTINCT FROM jsonb_build_object(
            'transaction_id',s.id,'ext_id',s.ext_id,'occurred_on',s.occurred_on,'amount',s.amount::text,
            'currency',s.currency,'payer_unp',s.payer_unp,'payer_name',s.payer_name,
            'purpose',s.purpose,'account_code',s.account_code,'match_status',s.match_status,
            'direction',s.direction,'source_provider',s.source_provider,'source_external_id',s.source_external_id,
            'source_kind',s.source_kind,'source_reference',s.source_reference)
         OR r.source_digest IS DISTINCT FROM accounting.financial_sha(fact)
         OR r.command_digest IS DISTINCT FROM accounting.financial_sha(cmd)
         OR r.digest IS DISTINCT FROM e.digest OR r.digest IS DISTINCT FROM accounting.financial_sha(posting)
         OR r.snapshot::jsonb->'posting' IS DISTINCT FROM posting
         OR r.basis_digest IS DISTINCT FROM accounting.financial_sha(jsonb_build_object(
            'source',fact,'source_digest',r.source_digest,'mapping',r.snapshot::jsonb->'mapping',
            'command',cmd,'posting',posting,'foreign_settlement',proof))
         OR r.snapshot->>'basis_digest' IS DISTINCT FROM r.basis_digest
         OR proof->'source' IS DISTINCT FROM fact OR proof->>'source_digest' IS DISTINCT FROM r.source_digest
         OR proof->'bank_mapping' IS DISTINCT FROM r.snapshot::jsonb->'mapping'
         OR proof->>'quote_digest' IS DISTINCT FROM accounting.financial_sha(
               proof-'quote_digest'-'allocated_book_amount'-'cash_book_after')
         OR quote->>'currency' IS DISTINCT FROM s.currency
         OR quote->>'rate_date' IS DISTINCT FROM s.occurred_on::text
         OR quote->>'rate_source' IS NULL OR length(btrim(quote->>'rate_source'))<10
         OR (quote->>'rate')::numeric IS NULL OR (quote->>'rate')::numeric <= 0
         OR (quote->>'rate_scale')::int IS NULL OR (quote->>'rate_scale')::int <= 0 THEN
        RAISE EXCEPTION 'Foreign bank receipt does not match its owned reviewed statement';
      END IF;
      SELECT * INTO mapping FROM accounting.bank_account_mapping
        WHERE id=(proof->'bank_mapping'->>'mapping_id')::int AND organization_id=r.organization_id
          AND provider=s.source_provider AND external_account=s.account_code AND currency=s.currency
          AND valid_from <= s.occurred_on AND (valid_to IS NULL OR s.occurred_on < valid_to);
      SELECT currency_revaluation::jsonb INTO fx_policy FROM accounting.policy
        WHERE id=e.policy_id AND organization_id=r.organization_id AND normative_verified
          AND effective_from <= e.posting_date;
      IF mapping.id IS NULL OR fx_policy IS NULL
         OR proof->'bank_mapping'->>'version' IS DISTINCT FROM mapping.version::text
         OR r.bank_account IS DISTINCT FROM cmd->>'bank_account'
         OR r.settlement_account IS DISTINCT FROM cmd->>'settlement_account'
         OR r.bank_account=r.settlement_account
         OR fx_policy->>'settlement_allocation' IS DISTINCT FROM 'proportional_carrying'
         OR NOT (fx_policy->'monetary_accounts' ? r.settlement_account) THEN
        RAISE EXCEPTION 'Foreign bank receipt requires an effective mapping and approved settlement policy';
      END IF;
      SELECT array_agg(line ORDER BY id) INTO booked FROM accounting.line AS line WHERE entry_id=e.id;
      IF cardinality(booked) NOT IN (2,4) OR cardinality(booked) IS NULL
         OR cardinality(booked) IS DISTINCT FROM jsonb_array_length(posting->'lines') THEN
        RAISE EXCEPTION 'Foreign bank receipt requires its complete ledger lines';
      END IF;
      FOR i IN 1..cardinality(booked) LOOP
        l := booked[i];
        expected := posting->'lines'->(i-1);
        IF l.account_code IS DISTINCT FROM expected->>'account'
           OR l.dimensions::jsonb IS DISTINCT FROM expected->'dimensions'
           OR l.side IS DISTINCT FROM expected->>'side'
           OR l.amount IS DISTINCT FROM (expected->>'amount')::numeric
           OR l.currency IS DISTINCT FROM expected->>'currency'
           OR l.original_amount IS DISTINCT FROM (expected->>'original_amount')::numeric
           OR l.rate IS DISTINCT FROM (expected->>'rate')::numeric
           OR l.rate_scale IS DISTINCT FROM (expected->>'rate_scale')::int
           OR l.rate_date IS DISTINCT FROM (expected->>'rate_date')::date
           OR l.rate_source IS DISTINCT FROM expected->>'rate_source'
           OR l.cash_activity IS DISTINCT FROM expected->>'cash_activity' OR l.quantity IS NOT NULL THEN
          RAISE EXCEPTION 'Foreign bank receipt ledger differs from the reviewed posting';
        END IF;
      END LOOP;
      cash_line := booked[1]; settlement_line := booked[2];
      IF NOT cash_line.cash OR cash_line.category <> 'asset' OR settlement_line.cash
         OR cash_line.account_code <> r.bank_account OR settlement_line.account_code <> r.settlement_account
         OR cash_line.account_id IS DISTINCT FROM mapping.ledger_account_id
         OR cash_line.dimensions::jsonb IS DISTINCT FROM mapping.dimensions::jsonb
         OR cash_line.dimensions::jsonb IS DISTINCT FROM cmd->'bank_dimensions'
         OR settlement_line.dimensions::jsonb IS DISTINCT FROM cmd->'settlement_dimensions'
         OR (settlement_line.dimensions->>'settlement_document') LIKE 'customer-return-credit:%'
         OR settlement_line.category <> (CASE WHEN s.direction='receipt' THEN 'asset' ELSE 'liability' END)
         OR cash_line.side <> direction_side OR settlement_line.side <> other_side
         OR cash_line.cash_activity IS DISTINCT FROM cmd->>'cash_activity'
         OR cash_line.cash_activity IS NULL OR cash_line.cash_activity NOT IN ('operating','investing','financing')
         OR settlement_line.cash_activity IS NOT NULL
         OR cash_line.currency <> s.currency OR settlement_line.currency <> s.currency
         OR cash_line.original_amount IS DISTINCT FROM s.amount
         OR settlement_line.original_amount IS DISTINCT FROM s.amount
         OR cash_line.rate IS DISTINCT FROM (quote->>'rate')::numeric
         OR cash_line.rate_scale IS DISTINCT FROM (quote->>'rate_scale')::int
         OR cash_line.rate_date IS DISTINCT FROM s.occurred_on
         OR cash_line.rate_source IS DISTINCT FROM quote->>'rate_source'
         OR ROW(settlement_line.rate,settlement_line.rate_scale,settlement_line.rate_date,settlement_line.rate_source)
            IS DISTINCT FROM ROW(cash_line.rate,cash_line.rate_scale,cash_line.rate_date,cash_line.rate_source)
         OR cash_line.amount <> round(s.amount * cash_line.rate / cash_line.rate_scale, 2)
         OR settlement_line.amount <> cash_line.amount
         OR (proof->>'allocated_book_amount')::numeric IS NULL
         OR (proof->>'allocated_book_amount')::numeric < 0 THEN
        RAISE EXCEPTION 'Foreign bank receipt has inconsistent cash and settlement positions';
      END IF;
      difference := cash_line.amount - (proof->>'allocated_book_amount')::numeric;
      SELECT * INTO settlement_before FROM accounting.foreign_bank_position_at_entry(e, settlement_line, s.currency);
      SELECT * INTO cash_before FROM accounting.foreign_bank_position_at_entry(e, cash_line, s.currency);
      IF (s.direction='receipt' AND settlement_before.original <= 0)
         OR (s.direction='payment' AND settlement_before.original >= 0)
         OR abs(settlement_before.original)<s.amount OR settlement_before.original*settlement_before.book<0
         OR cash_before.original<0 OR cash_before.book<0 THEN
        RAISE EXCEPTION 'Foreign bank receipt exceeds its verified pre-posting position';
      END IF;
      numerator := abs(settlement_before.book)*100*s.amount;
      carrying := (div(numerator,abs(settlement_before.original)) +
          CASE WHEN 2*mod(numerator,abs(settlement_before.original)) >= abs(settlement_before.original)
               THEN 1 ELSE 0 END)/100;
      cash_original_after := cash_before.original + CASE WHEN s.direction='receipt' THEN s.amount ELSE -s.amount END;
      cash_book_after := cash_before.book +
          CASE WHEN s.direction='receipt' THEN cash_line.amount ELSE -cash_line.amount END;
      IF carrying IS DISTINCT FROM (proof->>'allocated_book_amount')::numeric
         OR cash_original_after<0 OR cash_book_after<0 OR (cash_original_after=0 AND cash_book_after<>0)
         OR cash_book_after IS DISTINCT FROM (proof->>'cash_book_after')::numeric THEN
        RAISE EXCEPTION 'Foreign bank receipt differs from its verified carrying values';
      END IF;
      adjustment_side := CASE WHEN difference > 0 THEN direction_side ELSE other_side END;
      IF (difference=0 AND cardinality(booked)<>2) OR (difference<>0 AND (
          cardinality(booked)<>4 OR (booked[3]).cash OR (booked[4]).cash
          OR (booked[3]).currency<>'BYN' OR (booked[4]).currency<>'BYN'
          OR (booked[3]).account_code<>settlement_line.account_code
          OR (booked[3]).dimensions::jsonb<>settlement_line.dimensions::jsonb
          OR (booked[3]).side<>adjustment_side OR (booked[4]).side=adjustment_side
          OR (booked[3]).amount<>abs(difference) OR (booked[4]).amount<>abs(difference)
          OR (booked[3]).cash_activity IS NOT NULL OR (booked[4]).cash_activity IS NOT NULL
          OR (booked[3]).original_amount IS NOT NULL OR (booked[4]).original_amount IS NOT NULL
          OR (booked[3]).rate IS NOT NULL OR (booked[4]).rate IS NOT NULL
          OR (booked[3]).rate_scale IS NOT NULL OR (booked[4]).rate_scale IS NOT NULL
          OR (booked[3]).rate_date IS NOT NULL OR (booked[4]).rate_date IS NOT NULL
          OR (booked[3]).rate_source IS NOT NULL OR (booked[4]).rate_source IS NOT NULL
          OR (booked[4]).account_code IS DISTINCT FROM
               fx_policy->>(CASE WHEN adjustment_side='debit' THEN 'gain_account' ELSE 'loss_account' END)
          OR (booked[4]).dimensions::jsonb IS DISTINCT FROM
               fx_policy->(CASE WHEN adjustment_side='debit' THEN 'gain_dimensions' ELSE 'loss_dimensions' END)
          OR (booked[4]).category <> CASE WHEN adjustment_side='debit' THEN 'income' ELSE 'expense' END
        )) THEN
        RAISE EXCEPTION 'Foreign bank receipt has an inconsistent carrying adjustment';
      END IF;
    END $$;
    """)
    _replace_function("guard_bank_import_receipt", ANCHOR, FOREIGN_BRANCH + ANCHOR)
    _replace_function("require_byn_bank_import_source", BYN_SOURCE, SUPPORTED_SOURCE)
    op.execute("""
    CREATE FUNCTION accounting.require_foreign_bank_posting_receipt() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      IF EXISTS (SELECT 1 FROM accounting.entry WHERE id=NEW.correction_of AND rule_version='bank-fx-v1') THEN
        RAISE EXCEPTION 'Foreign bank settlement requires an explicit statement correction workflow';
      END IF;
      IF (NEW.rule_version='bank-fx-v1' OR EXISTS (
          SELECT 1 FROM finance.bank_transaction AS s
          WHERE s.currency IN ('USD','EUR') AND NEW.source='finance:bank-transaction:'||s.id
      )) AND NOT EXISTS (
          SELECT 1 FROM accounting.bank_import_receipt WHERE entry_id=NEW.id AND organization_id=NEW.organization_id
      ) THEN
        RAISE EXCEPTION 'Foreign bank settlement requires its immutable receipt';
      END IF;
      RETURN NEW;
    END $$;
    CREATE CONSTRAINT TRIGGER require_foreign_bank_posting_receipt
    AFTER INSERT ON accounting.entry DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN (NEW.rule_version='bank-fx-v1' OR NEW.source LIKE 'finance:bank-transaction:%' OR NEW.correction_of IS NOT NULL)
    EXECUTE FUNCTION accounting.require_foreign_bank_posting_receipt();
    """)


def downgrade():
    op.execute("""
      DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.entry WHERE rule_version='bank-fx-v1') THEN
          RAISE EXCEPTION 'Foreign bank settlement history requires the registered receipt guard';
        END IF;
      END $$;
      DROP TRIGGER require_foreign_bank_posting_receipt ON accounting.entry;
      DROP FUNCTION accounting.require_foreign_bank_posting_receipt();
    """)
    _replace_function("require_byn_bank_import_source", SUPPORTED_SOURCE, BYN_SOURCE)
    _replace_function("guard_bank_import_receipt", FOREIGN_BRANCH + ANCHOR, ANCHOR)
    op.execute("DROP FUNCTION accounting.verify_foreign_bank_receipt(accounting.bank_import_receipt, accounting.entry, finance.bank_transaction)")
    op.execute("DROP FUNCTION accounting.foreign_bank_position_at_entry(accounting.entry, accounting.line, text)")
