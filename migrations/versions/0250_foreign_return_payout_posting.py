"""Verify statement-backed foreign return payouts in the existing bank posting transaction."""

from pathlib import Path

from alembic import op

revision = "0250"
down_revision = "0249"
branch_labels = None
depends_on = None

VERIFY_BANK = "accounting.verify_foreign_bank_receipt(accounting.bank_import_receipt,accounting.entry,finance.bank_transaction)"
APPROVAL = "accounting.require_return_payout_approval()"
PAYOUT = "r.snapshot::jsonb->'return_payout'"
OLD_PREFIX = "OR (settlement_line.dimensions->>'settlement_document') LIKE 'customer-return-credit:%'"
OLD_HASH = "'command',cmd,'posting',posting,'foreign_settlement',proof))"
OLD_APPROVAL = "            SELECT snapshot->'return_credit' INTO credit FROM accounting.shipment_return_accounting_receipt"
CHANGES = (
    (VERIFY_BANK, OLD_PREFIX, f"OR ({OLD_PREFIX[3:]} AND ({PAYOUT}) IS NULL)"),
    (VERIFY_BANK, OLD_HASH, OLD_HASH[:-1] + f" || CASE WHEN ({PAYOUT}) IS NULL THEN '{{}}'::jsonb "
     f"ELSE jsonb_build_object('return_payout',{PAYOUT}) END)"),
    (APPROVAL, OLD_APPROVAL, """            IF NEW.snapshot->'foreign_settlement' IS NOT NULL THEN
                PERFORM accounting.verify_foreign_return_payout(NEW);
                RETURN NEW;
            END IF;
""" + OLD_APPROVAL),
)


def _replace(signature, old, new):
    op.execute(f"""
        DO $change$
        DECLARE body text := pg_get_functiondef('{signature}'::regprocedure);
        BEGIN
            IF cardinality(string_to_array(body,$old${old}$old$)) <> 2 THEN
                RAISE EXCEPTION 'Unexpected existing bank payout protection';
            END IF;
            EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
        END
        $change$;
    """)


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    for signature, old, new in CHANGES:
        _replace(signature, old, new)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.bank_import_receipt IN ACCESS EXCLUSIVE MODE;
        DO $history$
        BEGIN
            IF EXISTS (SELECT 1 FROM accounting.bank_import_receipt
                       WHERE snapshot->'return_payout'->>'currency' IN ('USD','EUR')) THEN
                RAISE EXCEPTION 'Cannot downgrade with recorded foreign customer payouts';
            END IF;
        END
        $history$;
    """)
    for signature, old, new in reversed(CHANGES):
        _replace(signature, new, old)
    op.execute("DROP FUNCTION accounting.verify_foreign_return_payout(accounting.bank_import_receipt)")
