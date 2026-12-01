"""Allow return payout requests in the denomination of the locked credit receipt."""

from alembic import op

revision = "0249"
down_revision = "0248"
branch_labels = None
depends_on = None


def _replace_request_cap(*, foreign: bool) -> None:
    byn_limit = "(anchor.snapshot->'return_credit'->>'amount_byn')::numeric"
    byn_missing = "anchor.snapshot->'return_credit'->>'amount_byn' IS NULL"
    limit = "accounting.return_payout_request_limit(anchor.snapshot)"
    old_cap, new_cap = (byn_limit, limit) if foreign else (limit, byn_limit)
    old_missing, new_missing = (byn_missing, f"{limit} IS NULL") if foreign else (f"{limit} IS NULL", byn_missing)
    op.execute(f"""
        DO $replace$
        DECLARE
            definition text := pg_get_functiondef('accounting.protect_return_payout_request()'::regprocedure);
            old_missing constant text := $old_missing${old_missing}$old_missing$;
            old_cap constant text := $old_cap${old_cap}$old_cap$;
        BEGIN
            IF cardinality(string_to_array(definition,old_missing)) <> 2 THEN
                RAISE EXCEPTION 'Unexpected existing return request receipt guard';
            END IF;
            definition := replace(definition,old_missing,$new_missing${new_missing}$new_missing$);
            IF cardinality(string_to_array(definition,old_cap)) <> 2 THEN
                RAISE EXCEPTION 'Unexpected existing return request amount guard';
            END IF;
            EXECUTE replace(definition,old_cap,$new_cap${new_cap}$new_cap$);
        END
        $replace$;
    """)


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.return_payout_request IN ACCESS EXCLUSIVE MODE;
        CREATE FUNCTION accounting.return_payout_request_limit(snapshot json) RETURNS numeric
        LANGUAGE sql IMMUTABLE STRICT AS $limit$
            SELECT CASE
                WHEN snapshot->'fx_return_basis' IS NULL
                    THEN (snapshot->'return_credit'->>'amount_byn')::numeric
                WHEN snapshot->'fx_return_basis'->'settlement'->>'currency' IN ('USD','EUR')
                    THEN NULLIF((snapshot->'fx_return_basis'->'settlement'->>'refund_liability_original')::numeric,0)
            END
        $limit$;
    """)
    _replace_request_cap(foreign=True)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.return_payout_request IN ACCESS EXCLUSIVE MODE;
        DO $verify$
        BEGIN
            IF EXISTS (SELECT 1 FROM accounting.return_payout_request r
                JOIN accounting.shipment_return_accounting_receipt credit ON credit.id=r.receipt_id
                WHERE credit.snapshot->'fx_return_basis' IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade with recorded foreign customer payout requests';
            END IF;
        END
        $verify$;
    """)
    _replace_request_cap(foreign=False)
    op.execute("DROP FUNCTION accounting.return_payout_request_limit(json)")
