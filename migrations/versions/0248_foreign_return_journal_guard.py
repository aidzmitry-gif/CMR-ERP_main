"""Bind foreign customer return pages to one verified return package."""

from pathlib import Path

from alembic import op

revision = "0248"
down_revision = "0247"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.entry, accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
        DO $verify$
        BEGIN
            IF EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_receipt
                       WHERE snapshot::jsonb ? 'fx_return_basis')
                OR EXISTS (SELECT 1 FROM accounting.entry WHERE starts_with(rule_version, 'fx-return-v1:')) THEN
                RAISE EXCEPTION 'Cannot downgrade with recorded foreign customer returns';
            END IF;
        END
        $verify$;
        DROP TRIGGER require_fx_return_entry_package ON accounting.entry;
        DROP TRIGGER require_fx_return_receipt_package ON accounting.shipment_return_accounting_receipt;
        DROP TRIGGER guard_final_fx_return_line ON accounting.line;
        DROP TRIGGER guard_fx_return_correction ON accounting.entry;
        DROP FUNCTION accounting.guard_fx_return_correction();
        DROP FUNCTION accounting.guard_final_fx_return_line();
        DROP FUNCTION accounting.require_fx_return_entry_package();
        DROP FUNCTION accounting.require_fx_return_receipt_package();
        DROP FUNCTION accounting.validate_fx_return_package(integer);
        DROP FUNCTION accounting.validate_fx_return_cost(accounting.shipment_return_accounting_receipt,
            accounting.shipment_accounting_receipt);
        DROP FUNCTION accounting.fx_return_late_costs(accounting.shipment_return_accounting_receipt,
            accounting.shipment_accounting_receipt);
        DROP FUNCTION accounting.validate_fx_return_expense_debits(accounting.late_cost_receipt);
        DROP FUNCTION accounting.validate_fx_return_commercial(accounting.shipment_return_accounting_receipt,
            accounting.shipment_accounting_receipt,accounting.policy,text,text);
        DROP FUNCTION accounting.fx_return_invoice_position(accounting.entry,text,jsonb,text);
        DO $restore$
        DECLARE
            definition text := pg_get_functiondef(
                'accounting.foreign_bank_position_at_entry(accounting.entry,accounting.line,text)'::regprocedure);
            clause constant text := 'OR accounting.fx_return_carry_currency(history,line)=currency_code';
        BEGIN
            IF cardinality(string_to_array(definition,clause))<>2 THEN
                RAISE EXCEPTION 'Unexpected foreign return carrying position';
            END IF;
            EXECUTE replace(definition,clause,'');
        END
        $restore$;
        DROP FUNCTION accounting.fx_return_carry_currency(accounting.entry,accounting.line);
    """)
