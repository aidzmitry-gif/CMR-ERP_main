"""Bind a supplier bank return to its original fulfilled payment exactly once."""

from pathlib import Path

from alembic import op

revision = "0266"
down_revision = "0265"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.entry, accounting.bank_import_receipt,
            accounting.period_expense_reversal IN ACCESS EXCLUSIVE MODE;
        DO $restore$
        DECLARE
            targets text[] := ARRAY[
                'accounting.period_expense_payments(integer,integer,integer,integer)',
                'accounting.supplier_expense_plan_byn_payments(integer,integer,integer,integer,date)'];
            target text;
            current_ddl text;
            clause text;
            exclusion constant text := $exclude$
      AND NOT EXISTS (SELECT 1 FROM accounting.supplier_plan_payment_return bank_return
        WHERE bank_return.organization_id=org AND bank_return.expense_entry_id=original
          AND e.id IN (bank_return.original_entry_id,bank_return.entry_id)
          AND (cutoff_entry IS NULL OR bank_return.entry_id<cutoff_entry)$exclude$;
            correction constant text := $correction$
     OR EXISTS (SELECT 1 FROM accounting.supplier_plan_payment_return r WHERE r.entry_id=NEW.correction_of)$correction$;
        BEGIN
            IF EXISTS (SELECT 1 FROM accounting.bank_import_receipt
                       WHERE command::jsonb ? 'supplier_payment_return') THEN
                RAISE EXCEPTION 'Cannot downgrade with verified supplier bank returns';
            END IF;
            FOREACH target IN ARRAY targets LOOP
                clause := exclusion;
                IF starts_with(target, 'accounting.supplier_expense_plan_byn_payments') THEN
                    clause := clause || ' AND bank_return.posting_date<=as_of';
                END IF;
                clause := clause || ')';
                current_ddl := pg_get_functiondef(target::regprocedure);
                IF cardinality(string_to_array(current_ddl,clause))<>2 THEN
                    RAISE EXCEPTION 'Unexpected supplier payment proof definition';
                END IF;
                EXECUTE replace(current_ddl,clause,'');
            END LOOP;
            current_ddl := pg_get_functiondef('accounting.reject_supplier_plan_bank_correction()'::regprocedure);
            IF cardinality(string_to_array(current_ddl,correction))<>2 THEN
                RAISE EXCEPTION 'Unexpected supplier bank correction definition';
            END IF;
            EXECUTE replace(current_ddl,correction,'');
        END $restore$;
        DROP TRIGGER require_supplier_payment_return_receipt ON accounting.entry;
        DROP TRIGGER supplier_plan_payment_return_guard ON accounting.bank_import_receipt;
        DROP TRIGGER reject_expense_reversal_before_supplier_return ON accounting.period_expense_reversal;
        DROP FUNCTION accounting.require_supplier_payment_return_receipt();
        DROP FUNCTION accounting.guard_supplier_plan_payment_return();
        DROP FUNCTION accounting.reject_expense_reversal_before_supplier_return();
        DROP FUNCTION accounting.requires_supplier_payment_return(integer,integer);
        DROP FUNCTION accounting.supplier_return_matches(finance.bank_transaction,finance.bank_transaction);
        DROP FUNCTION accounting.supplier_return_reference(text,text);
        DROP VIEW accounting.supplier_plan_payment_return;
        DROP INDEX accounting.uq_supplier_plan_payment_return;
    """)
