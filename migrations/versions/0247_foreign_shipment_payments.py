"""Allow verified customer bank payments between posted foreign shipment acts."""
from pathlib import Path

from alembic import op

revision = "0247"
down_revision = "0246"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8-sig"))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.shipment_accounting_receipt, accounting.bank_import_receipt
          IN ACCESS EXCLUSIVE MODE;
        DO $restore$
        BEGIN
          IF EXISTS (SELECT 1 FROM accounting.shipment_accounting_receipt r
            WHERE r.command->>'format'='fx-shipment-v1'
              AND r.snapshot::jsonb->'fx_basis'->'valuation' ? 'interim_payments'
          ) THEN
            RAISE EXCEPTION 'Cannot downgrade with recorded interim FX shipment payments';
          END IF;
          IF EXISTS (
            SELECT 1 FROM accounting.bank_import_receipt b
            JOIN accounting.entry e ON e.id=b.entry_id AND e.rule_version='bank-fx-v1'
            JOIN accounting.line l ON l.entry_id=e.id AND l.currency<>'BYN'
            CROSS JOIN LATERAL accounting.foreign_bank_position_at_entry(e,l,l.currency) exact
            CROSS JOIN LATERAL accounting.foreign_bank_position_before_ordinal(e,l,l.currency) previous
            CROSS JOIN LATERAL (SELECT CASE WHEN l.side='debit' THEN 1 ELSE -1 END AS multiplier) sign
            WHERE ROW(exact.original,exact.book) IS DISTINCT FROM ROW(previous.original,previous.book)
            AND CASE
              WHEN l.cash THEN
                previous.original<0 OR previous.book<0
                OR previous.original+sign.multiplier*l.original_amount<0
                OR previous.book+sign.multiplier*l.amount<0
                OR (previous.original+sign.multiplier*l.original_amount=0
                    AND previous.book+sign.multiplier*l.amount<>0)
                OR previous.book+sign.multiplier*l.amount IS DISTINCT FROM
                   (b.snapshot->'foreign_settlement'->>'cash_book_after')::numeric
              WHEN b.command->>'advance_invoice_id' IS NULL THEN
                (l.side='credit' AND previous.original<=0)
                OR (l.side='debit' AND previous.original>=0)
                OR abs(previous.original)<b.amount OR previous.original*previous.book<0
                OR accounting.fx_shipment_share(abs(previous.book)*100,b.amount,abs(previous.original))/100
                   IS DISTINCT FROM (b.snapshot->'foreign_settlement'->>'allocated_book_amount')::numeric
              ELSE false
            END
          ) THEN
            RAISE EXCEPTION 'Cannot downgrade with verified foreign bank carrying history';
          END IF;
          EXECUTE replace(pg_get_functiondef(
                'accounting.foreign_bank_position_before_ordinal(accounting.entry,accounting.line,text)'::regprocedure),
              'accounting.foreign_bank_position_before_ordinal','accounting.foreign_bank_position_at_entry');
          EXECUTE replace(pg_get_functiondef(
                'accounting.verify_fx_shipment_history_before_payments(integer,integer,jsonb,text)'::regprocedure),
              'accounting.verify_fx_shipment_history_before_payments','accounting.verify_fx_shipment_history');
        END
        $restore$;
        DROP FUNCTION accounting.foreign_bank_position_before_ordinal(accounting.entry,accounting.line,text);
        DROP FUNCTION accounting.verify_fx_shipment_history_before_payments(integer,integer,jsonb,text);
        DROP FUNCTION accounting.fx_shipment_interim_payments(integer,integer,jsonb);
    """)
