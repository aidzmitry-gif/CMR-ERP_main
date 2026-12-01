"""Anchor an advance payout decision to one verified incoming statement receipt."""

from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "0291"
down_revision = "0290"
branch_labels = None
depends_on = None

_replace = import_module("migrations.versions.0262_byn_cash_supplier_fx_payment")._replace
_guard = "accounting.protect_return_payout_request()"
_source_constraint = "ck_return_payout_request_return_payout_exactly_one_source"
_insert = "            IF TG_OP = 'INSERT' THEN"
_advance = """            IF NEW.advance_entry_id IS NOT NULL THEN
                IF TG_OP='INSERT' THEN
                    IF NEW.state<>'pending' THEN
                        RAISE EXCEPTION 'Advance payout must begin with a pending request' USING ERRCODE='23514';
                    END IF;
                    PERFORM accounting.verify_advance_payout_request(NEW);
                    RETURN NEW;
                END IF;
                IF OLD.state='pending' AND NEW.state='approved' THEN
                    PERFORM accounting.verify_advance_payout_request(NEW);
                END IF;
            END IF;
""" + _insert


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    table = "return_payout_request"
    op.add_column(table, sa.Column("advance_entry_id", sa.Integer()), schema="accounting")
    op.create_foreign_key("fk_return_payout_advance_entry", table, "bank_import_receipt", ["advance_entry_id"],
                          ["entry_id"], source_schema="accounting", referent_schema="accounting", ondelete="RESTRICT")
    op.alter_column(table, "receipt_id", nullable=True, schema="accounting")
    op.create_check_constraint(op.f(_source_constraint), table,
                               "(receipt_id IS NULL) <> (advance_entry_id IS NULL)", schema="accounting")
    op.create_index("uq_return_payout_active_advance", table, ["advance_entry_id"], unique=True, schema="accounting",
                    postgresql_where=sa.text("advance_entry_id IS NOT NULL AND state IN ('pending','approved')"))
    op.execute("""
        CREATE FUNCTION accounting.verify_advance_payout_request(request accounting.return_payout_request)
        RETURNS void LANGUAGE plpgsql AS $advance$
        DECLARE anchor accounting.bank_import_receipt;
        DECLARE split jsonb;
        DECLARE currency_code text;
        DECLARE nominal numeric;
        DECLARE balance numeric;
        DECLARE reserved numeric;
        BEGIN
            PERFORM 1 FROM accounting.organization WHERE id=request.organization_id FOR UPDATE;
            SELECT b.* INTO anchor FROM accounting.bank_import_receipt b JOIN accounting.entry e ON e.id=b.entry_id
                WHERE b.entry_id=request.advance_entry_id AND b.organization_id=request.organization_id
                  AND b.digest=request.receipt_digest AND e.organization_id=b.organization_id AND e.digest=b.digest
                  AND e.rule_version='bank-fx-v1' AND e.operation='bank_settlement';
            split := anchor.snapshot #> '{foreign_settlement,excess_advance}';
            currency_code := split->>'currency';
            nominal := (split->>'advance_original')::numeric;
            IF anchor.entry_id IS NULL OR split IS NULL OR currency_code IS NULL OR currency_code NOT IN ('USD','EUR')
                OR anchor.snapshot #>> '{source_snapshot,direction}' IS DISTINCT FROM 'receipt'
                OR nominal IS NULL OR nominal<=0 OR request.receipt_id IS NOT NULL
                OR request.request_key IS DISTINCT FROM (request.request_key::uuid)::text
                OR request.request_digest IS DISTINCT FROM accounting.financial_sha(jsonb_build_object(
                    'organization_id',request.organization_id,'advance_entry_id',request.advance_entry_id,
                    'receipt_digest',request.receipt_digest,'request_key',request.request_key,
                    'amount_original',request.amount::text,'currency',currency_code,
                    'reason',request.reason,'requester',request.requester)) THEN
                RAISE EXCEPTION 'Advance payout request must bind its exact incoming advance' USING ERRCODE='23514';
            END IF;
            SELECT coalesce(sum(CASE WHEN l.side='credit' THEN l.original_amount ELSE -l.original_amount END),0)
              INTO balance FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
              WHERE e.organization_id=request.organization_id AND l.account_code=split->>'advance_account'
                AND l.dimensions::jsonb=split->'advance_dimensions' AND l.currency=currency_code;
            SELECT coalesce(sum(q.amount),0) INTO reserved
              FROM accounting.return_payout_request q JOIN accounting.bank_import_receipt b ON b.entry_id=q.advance_entry_id
              WHERE q.organization_id=request.organization_id AND q.state IN ('pending','approved')
                AND q.id IS DISTINCT FROM request.id AND b.organization_id=request.organization_id
                AND b.snapshot #>> '{foreign_settlement,excess_advance,advance_account}'=split->>'advance_account'
                AND b.snapshot #>> '{foreign_settlement,excess_advance,currency}'=currency_code
                AND b.snapshot::jsonb #> '{foreign_settlement,excess_advance,advance_dimensions}'=split->'advance_dimensions';
            IF request.amount>least(nominal,balance-reserved) THEN
                RAISE EXCEPTION 'Advance payout request exceeds the available advance' USING ERRCODE='23514';
            END IF;
        END $advance$;
    """)
    _replace(_guard, _insert, _advance)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.return_payout_request IN ACCESS EXCLUSIVE MODE;
        DO $history$ BEGIN
          IF EXISTS (SELECT 1 FROM accounting.return_payout_request WHERE advance_entry_id IS NOT NULL) THEN
            RAISE EXCEPTION 'Advance payout request history requires its source guard';
          END IF;
        END $history$;
    """)
    _replace(_guard, _advance, _insert)
    op.execute("DROP FUNCTION accounting.verify_advance_payout_request(accounting.return_payout_request)")
    table = "return_payout_request"
    op.drop_index("uq_return_payout_active_advance", table_name=table, schema="accounting")
    op.drop_constraint(op.f(_source_constraint), table, type_="check", schema="accounting")
    op.alter_column(table, "receipt_id", nullable=False, schema="accounting")
    op.drop_constraint("fk_return_payout_advance_entry", table, type_="foreignkey", schema="accounting")
    op.drop_column(table, "advance_entry_id", schema="accounting")
