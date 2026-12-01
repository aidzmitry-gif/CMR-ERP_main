"""Post and attribute source-bound FX rounding for whole shipment journal pages."""

from pathlib import Path

from alembic import op

revision = "0246"
down_revision = "0245"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8-sig"))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.shipment_accounting_receipt IN ACCESS EXCLUSIVE MODE;
        DO $restore$
        DECLARE
          bank text := pg_get_functiondef('accounting.foreign_bank_position_at_entry(accounting.entry,accounting.line,text)'::regprocedure);
          addition constant text := E'\\n          OR accounting.fx_shipment_carry_currency(history,line)=currency_code';
        BEGIN
          IF EXISTS (
             SELECT 1 FROM accounting.shipment_accounting_receipt r
             WHERE r.command->>'format'='fx-shipment-v1' AND (
               jsonb_path_exists(r.snapshot::jsonb,'$.pages[*].foreign_line_basis[*].carry_kind')
               OR EXISTS (
                 SELECT 1 FROM jsonb_array_elements(r.snapshot::jsonb->'pages') p
                 JOIN accounting.line l ON l.entry_id=(p->>'entry_id')::int AND l.amount=0
               )
             )
          ) THEN
            RAISE EXCEPTION 'Cannot downgrade with recorded foreign shipment rounding';
          END IF;
          EXECUTE replace(pg_get_functiondef('accounting.validate_foreign_shipment_without_rounding(integer)'::regprocedure),
             'accounting.validate_foreign_shipment_without_rounding','accounting.validate_foreign_shipment_receipt');
          IF cardinality(string_to_array(bank,addition))<>2 THEN
            RAISE EXCEPTION 'Unexpected bank rounding definition';
          END IF;
          EXECUTE replace(bank,addition,'');
        END
        $restore$;
        DROP FUNCTION accounting.validate_foreign_shipment_without_rounding(integer);
        DROP FUNCTION accounting.fx_shipment_carry_currency(accounting.entry,accounting.line);
        DROP FUNCTION accounting.fx_shipment_expected_legs(jsonb);
    """)
