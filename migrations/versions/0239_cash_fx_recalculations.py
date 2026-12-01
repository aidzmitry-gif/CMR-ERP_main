"""Protect dated cash FX postings and require their complete reviewed batch."""

from alembic import op

revision = "0239"
down_revision = "0238"
branch_labels = None
depends_on = None

MONTHLY_SOURCE = "'accounting:fx-revaluation:'||NEW.organization_id||':'||NEW.month"


def _install_receipt_guard(source):
    op.execute(f"""
        CREATE OR REPLACE FUNCTION accounting.guard_fx_revaluation_receipt() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE e accounting.entry%ROWTYPE; p accounting.period%ROWTYPE;
        BEGIN
          IF NEW.request_key IS DISTINCT FROM (NEW.request_key::uuid)::text
             OR NEW.command->>'request_key' IS DISTINCT FROM NEW.request_key
             OR NEW.command->>'policy_id' IS NULL
             OR NEW.command->>'expected_generation' IS NULL
             OR NEW.snapshot->>'organization_id' IS DISTINCT FROM NEW.organization_id::text
             OR NEW.snapshot->>'month' IS DISTINCT FROM NEW.month
             OR NEW.snapshot->>'source_version' IS DISTINCT FROM NEW.source_version::text
             OR NEW.command_digest IS DISTINCT FROM accounting.financial_sha(NEW.command::jsonb)
             OR NEW.digest IS DISTINCT FROM accounting.financial_sha(jsonb_build_object(
                  'organization_id',NEW.organization_id,'request_key',NEW.request_key,
                  'kind','fx_revaluation','month',NEW.month,'source_version',NEW.source_version,'command',NEW.command,
                  'command_digest',NEW.command_digest,'snapshot',NEW.snapshot,'entry_id',NEW.entry_id,
                  'actor',NEW.actor)) THEN
            RAISE EXCEPTION 'FX revaluation receipt identity or digest is invalid';
          END IF;
          SELECT * INTO p FROM accounting.period WHERE organization_id=NEW.organization_id AND month=NEW.month;
          IF p.closed THEN RAISE EXCEPTION 'FX revaluation cannot be recorded in a closed period'; END IF;
          IF NEW.entry_id IS NULL THEN RETURN NEW; END IF;
          SELECT * INTO e FROM accounting.entry WHERE id=NEW.entry_id;
          IF NOT FOUND OR e.organization_id IS DISTINCT FROM NEW.organization_id
             OR e.source IS DISTINCT FROM ({source})
             OR e.source_version IS DISTINCT FROM NEW.source_version
             OR e.operation IS DISTINCT FROM 'fx_revaluation'
             OR e.actor IS DISTINCT FROM NEW.actor
             OR e.posting_date IS DISTINCT FROM (NEW.command->>'posting_date')::date
             OR e.policy_id IS DISTINCT FROM (NEW.command->>'policy_id')::integer
             OR NEW.snapshot->>'digest' IS DISTINCT FROM e.digest THEN
            RAISE EXCEPTION 'FX revaluation receipt does not match its ledger entry';
          END IF;
          RETURN NEW;
        END $$;
    """)


def upgrade() -> None:
    _install_receipt_guard(MONTHLY_SOURCE + """
      || CASE WHEN NEW.snapshot->'basis'->'recalculation' IS NULL THEN ''
              ELSE ':'||'cash-recalculation:'||(NEW.command->>'posting_date') END
    """)
    op.execute("""
        CREATE FUNCTION accounting.guard_cash_fx_recalculation_batch() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE link jsonb := NEW.snapshot->'basis'->'recalculation';
        DECLARE steps jsonb := NEW.snapshot->'basis'->'correction'->'later_revaluations';
        DECLARE basis jsonb := NEW.snapshot->'basis';
        DECLARE adjustments jsonb := NEW.snapshot->'adjustments';
        DECLARE posting jsonb := NEW.snapshot->'posting_document';
        DECLARE original accounting.fx_revaluation_receipt%ROWTYPE;
        DECLARE parent accounting.fx_revaluation_receipt%ROWTYPE;
        DECLARE step jsonb;
        DECLARE planned jsonb;
        DECLARE required jsonb;
        DECLARE effects jsonb;
        DECLARE source_mismatch boolean;
        BEGIN
          IF link IS NOT NULL OR NEW.command->>'correction_reference' IS NOT NULL THEN
            IF NEW.snapshot->>'basis_digest' IS DISTINCT FROM accounting.financial_sha(basis)
               OR NEW.command->>'basis_digest' IS DISTINCT FROM NEW.snapshot->>'basis_digest'
               OR NEW.command->>'digest' IS DISTINCT FROM NEW.snapshot->>'digest'
               OR NEW.snapshot->>'entry_id' IS DISTINCT FROM NEW.entry_id::text
               OR jsonb_typeof(adjustments) IS DISTINCT FROM 'array'
               OR basis->'adjustments' IS DISTINCT FROM adjustments
               OR basis->'posting' IS DISTINCT FROM posting
               OR (NEW.entry_id IS NULL AND (adjustments <> '[]'::jsonb OR posting IS DISTINCT FROM 'null'::jsonb))
               OR (NEW.entry_id IS NOT NULL AND (adjustments = '[]'::jsonb OR jsonb_typeof(posting) IS DISTINCT FROM 'object'))
               OR (NEW.entry_id IS NULL AND NEW.snapshot->>'digest' IS DISTINCT FROM accounting.financial_sha(
                     jsonb_build_object('basis', NEW.snapshot->>'basis_digest', 'posting', NULL))) THEN
              RAISE EXCEPTION 'Cash FX recalculation requires its complete reviewed posting';
            END IF;
          END IF;
          IF steps IS NOT NULL OR NEW.command->>'correction_reference' IS NOT NULL THEN
            IF link IS NOT NULL OR NEW.command->>'scope' IS DISTINCT FROM 'cash'
               OR NEW.command->>'correction_reference' IS NULL THEN
              RAISE EXCEPTION 'Cash FX batch requires a reviewed correction';
            END IF;
            WITH expected AS (
              SELECT line.account_code, line.dimensions::jsonb, line.currency
              FROM accounting.entry AS entry
              JOIN accounting.line AS line ON line.entry_id=entry.id
              JOIN accounting.policy AS policy
                ON policy.organization_id=entry.organization_id AND policy.id=(NEW.command->>'policy_id')::int
              WHERE entry.organization_id=NEW.organization_id
                AND entry.posting_date <= (NEW.command->>'posting_date')::date
                AND line.cash AND line.currency <> 'BYN'
                AND (policy.currency_revaluation::jsonb->'monetary_accounts') ? line.account_code
            ), reviewed AS (
              SELECT value->>'account', value->'dimensions', value->>'currency'
              FROM jsonb_array_elements(basis->'source_lines')
            )
            SELECT EXISTS (
              (SELECT * FROM expected EXCEPT SELECT * FROM reviewed)
              UNION ALL
              (SELECT * FROM reviewed EXCEPT SELECT * FROM expected)
            ) INTO source_mismatch;
            IF source_mismatch THEN
              RAISE EXCEPTION 'Cash FX recalculation basis must include each ledger position';
            END IF;
            steps := coalesce(steps, '[]'::jsonb);
            SELECT coalesce(jsonb_agg(jsonb_build_array(item->'posting_date', item->'source_receipt_id',
                      item->'source_receipt_digest') ORDER BY item->>'posting_date'), '[]'::jsonb)
              INTO planned FROM jsonb_array_elements(steps) AS step(item);
            SELECT coalesce(jsonb_agg(jsonb_build_array(on_date, id, digest) ORDER BY on_date), '[]'::jsonb)
              INTO required FROM (
                SELECT DISTINCT ON (receipt.command->>'posting_date')
                  receipt.command->>'posting_date' AS on_date, receipt.id, receipt.digest
                FROM accounting.fx_revaluation_receipt AS receipt
                WHERE receipt.organization_id=NEW.organization_id AND receipt.id < NEW.id
                  AND receipt.command->>'scope'='cash'
                  AND receipt.command->>'posting_date' > NEW.command->>'posting_date'
                  AND EXISTS (
                    SELECT 1 FROM jsonb_array_elements(basis->'source_lines') AS origin(position)
                    JOIN jsonb_array_elements(receipt.snapshot::jsonb->'basis'->'source_lines') AS future(position)
                    ON future.position->'account'=origin.position->'account'
                      AND future.position->'dimensions'=origin.position->'dimensions'
                      AND future.position->'currency'=origin.position->'currency'
                  )
                ORDER BY receipt.command->>'posting_date', receipt.source_version DESC
              ) AS original_receipts;
            IF planned IS DISTINCT FROM required THEN
              RAISE EXCEPTION 'Cash FX recalculation batch must include each current dependent date';
            END IF;
            IF (SELECT count(DISTINCT item->>'request_key') FROM jsonb_array_elements(steps) AS step(item))
                    <> jsonb_array_length(steps) THEN
              RAISE EXCEPTION 'Cash FX recalculation requires a distinct request for each dependent date';
            END IF;
            FOR step IN SELECT value FROM jsonb_array_elements(steps) LOOP
              IF NOT EXISTS (
                SELECT 1 FROM accounting.fx_revaluation_receipt AS child
                WHERE child.organization_id=NEW.organization_id
                  AND child.request_key=step->>'request_key'
                  AND child.snapshot->'basis'->'recalculation'->>'parent_request_key'=NEW.request_key
                  AND child.command->>'posting_date'=step->>'posting_date'
                  AND child.snapshot->'basis'->'recalculation'->>'source_receipt_id'=step->>'source_receipt_id'
                  AND child.snapshot->'basis'->'recalculation'->>'source_receipt_digest'=step->>'source_receipt_digest'
              ) THEN
                RAISE EXCEPTION 'Cash FX recalculation batch is incomplete';
              END IF;
            END LOOP;
          END IF;
          IF link IS NULL THEN RETURN NEW; END IF;
          SELECT * INTO parent FROM accounting.fx_revaluation_receipt
            WHERE organization_id=NEW.organization_id AND request_key=link->>'parent_request_key';
          SELECT * INTO original FROM accounting.fx_revaluation_receipt
            WHERE organization_id=NEW.organization_id AND id=(link->>'source_receipt_id')::int;
          IF NEW.command->>'scope' IS DISTINCT FROM 'cash'
             OR parent.id IS NULL OR parent.actor IS DISTINCT FROM NEW.actor
             OR parent.command->>'correction_reference' IS NULL
             OR (parent.command->>'posting_date')::date >= (NEW.command->>'posting_date')::date
             OR original.id IS NULL OR original.command->>'scope' IS DISTINCT FROM 'cash'
             OR original.month IS DISTINCT FROM NEW.month OR original.source_version >= NEW.source_version
             OR original.digest IS DISTINCT FROM link->>'source_receipt_digest'
             OR original.command->>'posting_date' IS DISTINCT FROM NEW.command->>'posting_date'
             OR original.command->>'policy_id' IS DISTINCT FROM NEW.command->>'policy_id' THEN
            RAISE EXCEPTION 'Cash FX recalculation requires its reviewed earlier receipt and parent';
          END IF;
          SELECT value INTO step FROM jsonb_array_elements(
            parent.snapshot::jsonb->'basis'->'correction'->'later_revaluations')
            WHERE value->>'request_key'=NEW.request_key;
          SELECT coalesce(jsonb_agg(value-'line_ids' ORDER BY ordinal), '[]'::jsonb) INTO effects
            FROM jsonb_array_elements(NEW.snapshot::jsonb->'adjustments') WITH ORDINALITY AS item(value, ordinal);
          IF step IS NULL OR step->>'month' IS DISTINCT FROM NEW.month
             OR step->>'posting_date' IS DISTINCT FROM NEW.command->>'posting_date'
             OR step->>'evidence' IS DISTINCT FROM NEW.command->>'evidence'
             OR original.command::jsonb->'rates' IS DISTINCT FROM NEW.command::jsonb->'rates'
             OR (step - 'request_key' - 'month' - 'posting_date' - 'evidence' - 'adjustments' - 'source_lines_digest')
                    IS DISTINCT FROM link
             OR step->'adjustments' IS DISTINCT FROM effects
             OR step->>'source_lines_digest' IS DISTINCT FROM
                    accounting.financial_sha(NEW.snapshot::jsonb->'basis'->'source_lines') THEN
            RAISE EXCEPTION 'Cash FX recalculation does not match its reviewed batch';
          END IF;
          RETURN NEW;
        END $$;

        CREATE CONSTRAINT TRIGGER guard_cash_fx_recalculation_batch
        AFTER INSERT ON accounting.fx_revaluation_receipt
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION accounting.guard_cash_fx_recalculation_batch();
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM accounting.fx_revaluation_receipt
                     WHERE snapshot->'basis'->'recalculation' IS NOT NULL) THEN
            RAISE EXCEPTION 'Cash FX recalculation history requires its registered receipt rules';
          END IF;
        END $$;
        DROP TRIGGER guard_cash_fx_recalculation_batch ON accounting.fx_revaluation_receipt;
        DROP FUNCTION accounting.guard_cash_fx_recalculation_batch();
    """)
    _install_receipt_guard(MONTHLY_SOURCE)
