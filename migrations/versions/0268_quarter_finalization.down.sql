-- Preserve the ability to validate every receipt written under this revision.
LOCK TABLE accounting.financial_quarter_close_receipt IN ACCESS EXCLUSIVE MODE;

DO $$
BEGIN
    IF EXISTS(SELECT 1 FROM accounting.financial_quarter_close_receipt
              WHERE command::jsonb->'month_evidence'='{}'::jsonb) THEN
        RAISE EXCEPTION 'Cannot remove quarter finalization with saved receipts';
    END IF;
END $$;

DROP TRIGGER a_capture_period_basis ON accounting.financial_quarter_close_receipt;
DROP FUNCTION accounting.validate_quarter_close_packet(integer);
ALTER FUNCTION accounting.validate_quarter_posting_packet(integer) RENAME TO validate_quarter_close_packet;
DROP FUNCTION accounting.validate_quarter_finalization(integer);
