"""Continue foreign shipment posting in the exact chronological invoice chain."""

from pathlib import Path

from alembic import op

revision = "0245"
down_revision = "0244"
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
        DO $check$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM accounting.shipment_accounting_receipt
            WHERE command->>'format'='fx-shipment-v1'
               AND snapshot::jsonb->'fx_basis'->'valuation'->'earlier_acts'<>'[]'::jsonb
          ) THEN
            RAISE EXCEPTION 'Cannot downgrade with recorded subsequent foreign shipments';
          END IF;
        END
        $check$;

        DROP FUNCTION accounting.validate_foreign_shipment_receipt(integer);
        DROP FUNCTION accounting.verify_fx_shipment_value_for_write(integer,integer,jsonb,text);
        DROP FUNCTION accounting.verify_fx_shipment_value(integer,integer,jsonb);
        DROP FUNCTION accounting.verify_fx_shipment_history(integer,integer,jsonb,text);
        DROP FUNCTION accounting.fx_shipment_advance_claims(jsonb);
    """)
    folder = Path(__file__).parent
    valuation = (folder / "0243_verify_fx_shipment_value.sql").read_text(encoding="utf-8-sig")
    posting = (folder / "0244_foreign_shipment_posting.sql").read_text(encoding="utf-8-sig")
    op.execute(valuation[valuation.index("CREATE FUNCTION accounting.verify_fx_shipment_value("):])
    validator_end = posting.index("CREATE OR REPLACE FUNCTION accounting.validate_shipment_receipt(")
    op.execute(posting[:validator_end].replace(
        "EXECUTE replace(legacy,legacy_sig,'accounting.validate_legacy_shipment_receipt(receipt_id integer)');",
        "",
        1,
    ))
