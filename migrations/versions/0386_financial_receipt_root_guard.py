"""Enforce one financial command per transaction after receipts are recorded."""

from alembic import op

revision = "0386"
down_revision = "0385"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        CREATE FUNCTION accounting.check_financial_receipt_root() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE quarter_key text;
        BEGIN
          IF NEW.kind = 'close' THEN
            SELECT command::jsonb->>'quarter_request_key' INTO quarter_key
            FROM accounting.financial_close_receipt WHERE id = NEW.receipt_id;
          END IF;

          -- Receipt rows from the same statement may all pass the earlier
          -- envelope check before the first transaction proof is recorded.
          IF EXISTS (
            SELECT 1 FROM accounting.financial_receipt_transaction t
            LEFT JOIN accounting.financial_close_receipt c
              ON t.kind = 'close' AND c.id = t.receipt_id
            WHERE t.organization_id = NEW.organization_id
              AND t.root_transaction = NEW.root_transaction
              AND (quarter_key IS NULL OR t.kind <> 'close'
                   OR c.command::jsonb->>'quarter_request_key' IS DISTINCT FROM quarter_key)
          ) THEN
            RAISE EXCEPTION 'Only one financial command per organization and root transaction is allowed';
          END IF;
          RETURN NEW;
        END $$;

        CREATE TRIGGER verify_financial_receipt_root
        BEFORE INSERT ON accounting.financial_receipt_transaction
        FOR EACH ROW EXECUTE FUNCTION accounting.check_financial_receipt_root();
    """)


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("""
            DROP TRIGGER verify_financial_receipt_root ON accounting.financial_receipt_transaction;
            DROP FUNCTION accounting.check_financial_receipt_root();
        """)
