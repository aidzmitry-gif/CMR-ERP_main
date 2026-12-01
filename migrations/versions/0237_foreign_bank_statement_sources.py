"""Admit USD/EUR statement evidence while preserving the BYN posting guard."""

from alembic import op

revision = "0237"
down_revision = "0236"
branch_labels = None
depends_on = None

_PROVENANCE = """
    (source_provider IS NULL AND source_external_id IS NULL AND source_kind IS NULL
      AND source_reference IS NULL AND direction='receipt') OR
    (source_provider IS NOT NULL AND length(btrim(source_provider))>0
      AND source_external_id IS NOT NULL AND length(btrim(source_external_id))>0
      AND source_kind IS NOT NULL AND source_kind IN ('file','api')
      AND source_reference IS NOT NULL AND length(btrim(source_reference))>0
      AND occurred_on IS NOT NULL AND amount>0 AND amount<1000000000000 AND {currency}
      AND account_code IS NOT NULL AND length(btrim(account_code))>0
      AND payment_id IS NULL AND allocation_id IS NULL AND match_status='unmatched')
"""


def _replace_constraint(currency_condition: str) -> None:
    op.execute(
        "ALTER TABLE finance.bank_transaction "
        "DROP CONSTRAINT bank_statement_provenance, "
        "ADD CONSTRAINT bank_statement_provenance CHECK ("
        + _PROVENANCE.format(currency=currency_condition)
        + ")"
    )


def upgrade() -> None:
    _replace_constraint("currency IN ('BYN','USD','EUR')")
    op.execute("""
        CREATE FUNCTION accounting.require_byn_bank_import_source() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF NOT EXISTS (
            SELECT 1 FROM finance.bank_transaction
            WHERE id = NEW.source_transaction_id AND currency = 'BYN'
            FOR UPDATE
          ) THEN
            RAISE EXCEPTION 'BYN bank receipt requires a BYN source';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER bank_import_receipt_byn_source
        BEFORE INSERT ON accounting.bank_import_receipt
        FOR EACH ROW EXECUTE FUNCTION accounting.require_byn_bank_import_source();
    """)


def downgrade() -> None:
    # Restoring the old check fails atomically if USD/EUR source history exists.
    _replace_constraint("currency='BYN'")
    op.execute("DROP TRIGGER bank_import_receipt_byn_source ON accounting.bank_import_receipt")
    op.execute("DROP FUNCTION accounting.require_byn_bank_import_source()")
