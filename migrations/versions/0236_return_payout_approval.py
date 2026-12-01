"""Require an independent director decision before recording a return payout."""

import sqlalchemy as sa
from alembic import op

revision = "0236"
down_revision = "0235"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "return_payout_request",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("organization_id", sa.Integer,
                  sa.ForeignKey("accounting.organization.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("receipt_id", sa.Integer,
                  sa.ForeignKey("accounting.shipment_return_accounting_receipt.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("receipt_digest", sa.String(64), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("amount", sa.Numeric(20, 2), nullable=False),
        sa.Column("reason", sa.String(1000), nullable=False),
        sa.Column("requester", sa.String(200), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("director", sa.String(200)),
        sa.Column("decision_reason", sa.String(1000)),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("last_payment_entry_id", sa.Integer,
                  sa.ForeignKey("accounting.bank_import_receipt.entry_id", ondelete="RESTRICT")),
        sa.UniqueConstraint("organization_id", "request_key", name="uq_return_payout_org_request_key"),
        sa.CheckConstraint("amount > 0 AND length(reason) > 0 AND length(request_digest) = 64 "
                           "AND length(receipt_digest) = 64", name="return_payout_request_facts"),
        sa.CheckConstraint("(state = 'pending' AND director IS NULL AND decided_at IS NULL "
                           "AND decision_reason IS NULL AND last_payment_entry_id IS NULL) OR "
                           "(state IN ('approved', 'rejected', 'fulfilled') AND director IS NOT NULL "
                           "AND director <> requester AND decided_at IS NOT NULL AND decision_reason IS NOT NULL "
                           "AND (last_payment_entry_id IS NOT NULL) = (state = 'fulfilled'))",
                           name="return_payout_request_state"),
        schema="accounting",
    )
    op.create_index("ix_accounting_return_payout_request_receipt_id", "return_payout_request", ["receipt_id"],
                    schema="accounting")
    op.create_index("uq_return_payout_active_receipt", "return_payout_request", ["receipt_id"], unique=True,
                    postgresql_where=sa.text("state IN ('pending', 'approved')"), schema="accounting")
    op.execute("""
        CREATE FUNCTION accounting.protect_return_payout_request() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            anchor accounting.shipment_return_accounting_receipt%ROWTYPE;
            paid numeric;
            last_entry integer;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Return payout requests retain their history' USING ERRCODE = '23514';
            END IF;
            IF TG_OP = 'INSERT' THEN
                SELECT * INTO anchor FROM accounting.shipment_return_accounting_receipt
                    WHERE id = NEW.receipt_id FOR UPDATE;
                IF NOT FOUND OR NEW.state <> 'pending' OR anchor.organization_id <> NEW.organization_id
                    OR anchor.digest <> NEW.receipt_digest OR anchor.snapshot->'return_credit'->>'amount_byn' IS NULL THEN
                    RAISE EXCEPTION 'Return payout request must start on the exact credit' USING ERRCODE = '23514';
                END IF;
                SELECT COALESCE(SUM(amount), 0) INTO paid FROM accounting.bank_import_receipt
                    WHERE organization_id = NEW.organization_id
                    AND snapshot->'return_payout'->>'return_receipt_id' = NEW.receipt_id::text
                    AND snapshot->'return_payout'->>'return_digest' = NEW.receipt_digest;
                IF paid + NEW.amount > (anchor.snapshot->'return_credit'->>'amount_byn')::numeric THEN
                    RAISE EXCEPTION 'Return payout request exceeds the remaining credit' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;
            IF (to_jsonb(OLD) - ARRAY['state', 'director', 'decided_at', 'decision_reason', 'last_payment_entry_id'])
                 IS DISTINCT FROM
               (to_jsonb(NEW) - ARRAY['state', 'director', 'decided_at', 'decision_reason', 'last_payment_entry_id']) THEN
                RAISE EXCEPTION 'Return payout request facts are immutable' USING ERRCODE = '23514';
            END IF;
            IF OLD.state = 'pending' AND NEW.state IN ('approved', 'rejected') THEN
                RETURN NEW;
            END IF;
            IF OLD.state = 'approved' AND NEW.state = 'fulfilled'
                AND ROW(OLD.director, OLD.decided_at, OLD.decision_reason)
                    IS NOT DISTINCT FROM ROW(NEW.director, NEW.decided_at, NEW.decision_reason) THEN
                SELECT SUM(amount), MAX(entry_id) INTO paid, last_entry FROM accounting.bank_import_receipt
                    WHERE organization_id = NEW.organization_id
                    AND snapshot->'return_payout'->'approval'->>'request_id' = NEW.id::text;
                IF paid IS NOT DISTINCT FROM NEW.amount AND last_entry = NEW.last_payment_entry_id THEN
                    RETURN NEW;
                END IF;
            END IF;
            RAISE EXCEPTION 'Invalid return payout state transition' USING ERRCODE = '23514';
        END $$
    """)
    op.execute("""
        CREATE TRIGGER protect_return_payout_request BEFORE INSERT OR UPDATE OR DELETE
        ON accounting.return_payout_request FOR EACH ROW EXECUTE FUNCTION accounting.protect_return_payout_request()
    """)
    op.execute("""
        CREATE TRIGGER protect_return_payout_request_truncate BEFORE TRUNCATE ON accounting.return_payout_request
        FOR EACH STATEMENT EXECUTE FUNCTION accounting.reject_history_mutation()
    """)
    op.execute("""
        CREATE FUNCTION accounting.require_return_payout_approval() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            payout json := NEW.snapshot->'return_payout';
            approval accounting.return_payout_request%ROWTYPE;
            credit json;
            paid numeric;
        BEGIN
            IF payout IS NULL THEN
                IF EXISTS (SELECT 1 FROM accounting.line WHERE entry_id = NEW.entry_id
                    AND starts_with(dimensions->>'settlement_document', 'customer-return-credit:')) THEN
                    RAISE EXCEPTION 'Return payout requires an approved request' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;
            SELECT snapshot->'return_credit' INTO credit FROM accounting.shipment_return_accounting_receipt
                WHERE id = (payout->>'return_receipt_id')::integer AND organization_id = NEW.organization_id
                AND digest = payout->>'return_digest' FOR UPDATE;
            IF credit IS NULL THEN
                RAISE EXCEPTION 'Bank payout does not match the return credit' USING ERRCODE = '23514';
            END IF;
            SELECT * INTO approval FROM accounting.return_payout_request
                WHERE id = (payout->'approval'->>'request_id')::integer FOR UPDATE;
            IF NOT FOUND OR approval.organization_id <> NEW.organization_id OR approval.state <> 'approved'
                OR approval.receipt_id::text IS DISTINCT FROM payout->>'return_receipt_id'
                OR approval.receipt_digest IS DISTINCT FROM payout->>'return_digest'
                OR NEW.amount IS DISTINCT FROM (payout->>'amount_byn')::numeric THEN
                RAISE EXCEPTION 'Bank payout does not match an approved return request' USING ERRCODE = '23514';
            END IF;
            IF payout->>'settlement_document' IS DISTINCT FROM credit->'dimensions'->>'settlement_document'
                OR NOT EXISTS (
                    SELECT 1 FROM accounting.line line JOIN accounting.entry entry ON entry.id = line.entry_id
                    WHERE entry.id = NEW.entry_id AND entry.organization_id = NEW.organization_id
                    AND entry.operation = 'bank_settlement' AND line.side = 'debit' AND line.category = 'liability'
                    AND NOT line.cash AND line.currency = 'BYN' AND line.amount = NEW.amount
                    AND line.account_code = credit->>'account'
                    AND line.dimensions->>'settlement_document' = credit->'dimensions'->>'settlement_document'
                    AND line.dimensions->>'counterparty' = credit->'dimensions'->>'counterparty'
                    AND line.dimensions->>'contract' = credit->'dimensions'->>'contract'
                ) THEN
                RAISE EXCEPTION 'Ledger line does not settle the approved return credit' USING ERRCODE = '23514';
            END IF;
            SELECT COALESCE(SUM(amount), 0) INTO paid FROM accounting.bank_import_receipt
                WHERE organization_id = NEW.organization_id
                AND snapshot->'return_payout'->'approval'->>'request_id' = approval.id::text;
            IF paid + NEW.amount > approval.amount THEN
                RAISE EXCEPTION 'Return payout exceeds the approved amount' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER require_return_payout_approval BEFORE INSERT ON accounting.bank_import_receipt
        FOR EACH ROW EXECUTE FUNCTION accounting.require_return_payout_approval()
    """)
    op.execute("""
        CREATE FUNCTION accounting.verify_return_payout_commit() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            request_id integer := (NEW.snapshot->'return_payout'->'approval'->>'request_id')::integer;
            approval accounting.return_payout_request%ROWTYPE;
            paid numeric;
        BEGIN
            IF request_id IS NULL THEN RETURN NULL; END IF;
            SELECT * INTO approval FROM accounting.return_payout_request WHERE id = request_id;
            SELECT SUM(amount) INTO paid FROM accounting.bank_import_receipt
                WHERE organization_id = NEW.organization_id
                AND snapshot->'return_payout'->'approval'->>'request_id' = request_id::text;
            IF (paid = approval.amount AND approval.state <> 'fulfilled')
                OR (paid < approval.amount AND approval.state <> 'approved') THEN
                RAISE EXCEPTION 'Bank payout must advance its request atomically' USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER verify_return_payout_commit AFTER INSERT ON accounting.bank_import_receipt
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION accounting.verify_return_payout_commit()
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    if op.get_bind().execute(sa.text("SELECT EXISTS (SELECT 1 FROM accounting.return_payout_request)")).scalar():
        raise RuntimeError("Downgrade would remove the return payout approval history")
    op.execute("DROP TRIGGER verify_return_payout_commit ON accounting.bank_import_receipt")
    op.execute("DROP FUNCTION accounting.verify_return_payout_commit()")
    op.execute("DROP TRIGGER require_return_payout_approval ON accounting.bank_import_receipt")
    op.execute("DROP FUNCTION accounting.require_return_payout_approval()")
    op.drop_table("return_payout_request", schema="accounting")
    op.execute("DROP FUNCTION accounting.protect_return_payout_request()")
