"""Require immutable FX evidence before a cash valuation line can commit."""

from alembic import op

revision = "0238"
down_revision = "0237"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION accounting.require_cash_fx_valuation_evidence() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE valuation jsonb;
        DECLARE expected_line jsonb;
        DECLARE expected_counterpart jsonb;
        DECLARE adjustment jsonb;
        DECLARE line_index integer;
        DECLARE ledger_lines accounting.line[];
        DECLARE ledger_count integer;
        DECLARE cash_line accounting.line;
        DECLARE counterpart accounting.line;
        BEGIN
          SELECT snapshot::jsonb INTO valuation FROM accounting.fx_revaluation_receipt
            WHERE entry_id=NEW.id AND organization_id=NEW.organization_id AND command->>'scope'='cash';
          IF NEW.rule_version IS DISTINCT FROM 'fx-cash-revaluation-v1' THEN
            IF valuation IS NOT NULL OR EXISTS (SELECT 1 FROM accounting.line WHERE entry_id=NEW.id AND cash) THEN
              RAISE EXCEPTION 'Cash FX valuation requires its dedicated reviewed rule';
            END IF;
            RETURN NEW;
          END IF;
          SELECT array_agg(l ORDER BY l.id), count(*) INTO ledger_lines, ledger_count
            FROM accounting.line l WHERE entry_id=NEW.id;
          IF valuation IS NULL OR NEW.opening OR ledger_count < 2
             OR ledger_count IS DISTINCT FROM jsonb_array_length(valuation->'posting_document'->'lines')
             OR ledger_count IS DISTINCT FROM 2 * jsonb_array_length(valuation->'adjustments') THEN
            RAISE EXCEPTION 'Cash FX valuation requires its immutable reviewed receipt';
          END IF;
          FOR pair_index IN 0..ledger_count / 2 - 1 LOOP
            line_index := pair_index * 2;
            cash_line := ledger_lines[line_index + 1];
            counterpart := ledger_lines[line_index + 2];
            expected_line := valuation->'posting_document'->'lines'->line_index;
            expected_counterpart := valuation->'posting_document'->'lines'->(line_index + 1);
            adjustment := valuation->'adjustments'->pair_index;
            IF NOT cash_line.cash OR cash_line.category <> 'asset' OR cash_line.currency <> 'BYN'
               OR cash_line.original_amount IS NOT NULL OR cash_line.quantity IS NOT NULL
               OR cash_line.cash_activity IS NOT NULL
               OR cash_line.rate IS NOT NULL OR cash_line.rate_scale IS NOT NULL
               OR cash_line.rate_date IS NOT NULL OR cash_line.rate_source IS NOT NULL
               OR expected_line->>'account' IS DISTINCT FROM cash_line.account_code
               OR expected_line->>'side' IS DISTINCT FROM cash_line.side
               OR expected_line->>'currency' IS DISTINCT FROM cash_line.currency
               OR (expected_line->>'amount')::numeric IS DISTINCT FROM cash_line.amount
               OR expected_line->'dimensions' IS DISTINCT FROM cash_line.dimensions::jsonb
               OR expected_line->>'original_amount' IS NOT NULL OR expected_line->>'quantity' IS NOT NULL
               OR expected_line->>'cash_activity' IS NOT NULL
               OR expected_line->>'rate' IS NOT NULL OR expected_line->>'rate_scale' IS NOT NULL
               OR expected_line->>'rate_date' IS NOT NULL OR expected_line->>'rate_source' IS NOT NULL
               OR adjustment->>'account' IS DISTINCT FROM cash_line.account_code
               OR adjustment->'dimensions' IS DISTINCT FROM cash_line.dimensions::jsonb
               OR adjustment->>'monetary_side' IS DISTINCT FROM cash_line.side
               OR abs((adjustment->>'delta')::numeric) IS DISTINCT FROM cash_line.amount
               OR COALESCE(adjustment->>'currency', 'BYN') = 'BYN' THEN
              RAISE EXCEPTION 'Cash FX valuation requires its reviewed cash position';
            END IF;
            IF counterpart.cash OR counterpart.currency <> 'BYN'
               OR counterpart.original_amount IS NOT NULL OR counterpart.quantity IS NOT NULL
               OR counterpart.cash_activity IS NOT NULL OR counterpart.amount <> cash_line.amount
               OR counterpart.rate IS NOT NULL OR counterpart.rate_scale IS NOT NULL
               OR counterpart.rate_date IS NOT NULL OR counterpart.rate_source IS NOT NULL
               OR counterpart.side = cash_line.side
               OR counterpart.category <> (CASE WHEN cash_line.side='debit' THEN 'income' ELSE 'expense' END)
               OR expected_counterpart->>'account' IS DISTINCT FROM counterpart.account_code
               OR expected_counterpart->>'side' IS DISTINCT FROM counterpart.side
               OR expected_counterpart->>'currency' IS DISTINCT FROM counterpart.currency
               OR (expected_counterpart->>'amount')::numeric IS DISTINCT FROM counterpart.amount
               OR expected_counterpart->'dimensions' IS DISTINCT FROM counterpart.dimensions::jsonb
               OR expected_counterpart->>'original_amount' IS NOT NULL OR expected_counterpart->>'quantity' IS NOT NULL
               OR expected_counterpart->>'cash_activity' IS NOT NULL
               OR expected_counterpart->>'rate' IS NOT NULL OR expected_counterpart->>'rate_scale' IS NOT NULL
               OR expected_counterpart->>'rate_date' IS NOT NULL OR expected_counterpart->>'rate_source' IS NOT NULL
               OR adjustment->>'counterpart' IS DISTINCT FROM counterpart.account_code
               OR adjustment->>'counterpart_side' IS DISTINCT FROM counterpart.side THEN
              RAISE EXCEPTION 'Cash FX valuation requires its reviewed gain or loss counterpart';
            END IF;
          END LOOP;
          RETURN NEW;
        END $$;
        CREATE CONSTRAINT TRIGGER require_cash_fx_valuation_evidence
        AFTER INSERT ON accounting.entry
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        WHEN (NEW.operation='fx_revaluation')
        EXECUTE FUNCTION accounting.require_cash_fx_valuation_evidence();
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM accounting.entry WHERE rule_version='fx-cash-revaluation-v1')
             OR EXISTS (SELECT 1 FROM accounting.fx_revaluation_receipt WHERE command->>'scope'='cash') THEN
            RAISE EXCEPTION 'Cash FX valuation history requires the registered valuation rules';
          END IF;
        END $$;
        DROP TRIGGER require_cash_fx_valuation_evidence ON accounting.entry;
        DROP FUNCTION accounting.require_cash_fx_valuation_evidence();
    """)
