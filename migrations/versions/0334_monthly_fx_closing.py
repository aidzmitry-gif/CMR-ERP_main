"""Validate FX receipts and exact saved provider quotes in automatic monthly closing."""

from alembic import op

revision = "0334"
down_revision = "0333"
branch_labels = None
depends_on = None

VERIFY = """
CREATE FUNCTION accounting.verify_monthly_fx(r accounting.financial_close_receipt) RETURNS integer[]
LANGUAGE plpgsql AS $check$
DECLARE
    plans jsonb := r.snapshot::jsonb #> '{automatic_review,automatic_checks,fx_plan}';
    postings jsonb := r.snapshot::jsonb->'fx_postings';
    ids integer[] := '{}';
    planned jsonb;
    recorded jsonb;
    rate jsonb;
    quote_id integer;
    scope_code text;
    fx accounting.fx_revaluation_receipt;
BEGIN
    IF plans IS NULL AND postings IS NULL THEN RETURN ids; END IF;
    IF jsonb_typeof(plans) IS DISTINCT FROM 'array' OR jsonb_array_length(plans) NOT BETWEEN 1 AND 2
       OR jsonb_typeof(postings) IS DISTINCT FROM 'array'
       OR jsonb_array_length(postings) IS DISTINCT FROM jsonb_array_length(plans)
       OR jsonb_array_length(plans) <> (SELECT count(DISTINCT item->>'scope') FROM jsonb_array_elements(plans) item)
       OR jsonb_array_length(postings) <> (SELECT count(DISTINCT item->>'scope') FROM jsonb_array_elements(postings) item) THEN
        RAISE EXCEPTION 'Automatic FX requires one receipt for each reviewed scope';
    END IF;
    FOR planned IN SELECT value FROM jsonb_array_elements(plans) LOOP
        scope_code := planned->>'scope';
        SELECT value INTO recorded FROM jsonb_array_elements(postings) WHERE value->>'scope'=scope_code;
        SELECT * INTO fx FROM accounting.fx_revaluation_receipt WHERE id=(recorded->>'receipt_id')::integer;
        IF scope_code NOT IN ('cash','noncash') OR fx.id IS NULL
           OR fx.organization_id IS DISTINCT FROM r.organization_id OR fx.actor IS DISTINCT FROM r.actor
           OR fx.month IS DISTINCT FROM r.month OR fx.digest IS DISTINCT FROM recorded->>'digest'
           OR to_jsonb(fx.entry_id) IS DISTINCT FROM nullif(recorded->'entry_id','null'::jsonb)
           OR coalesce(fx.command->>'scope','noncash') IS DISTINCT FROM scope_code
           OR fx.command->>'posting_date' IS DISTINCT FROM planned->>'posting_date'
           OR fx.command->>'evidence' IS DISTINCT FROM planned->>'evidence'
           OR fx.command::jsonb->'rates' IS DISTINCT FROM planned->'rates'
           OR fx.command::jsonb->'policy_id' IS DISTINCT FROM planned->'policy_id'
           OR accounting.financial_sha(fx.snapshot::jsonb #> '{basis,source_lines}')
              IS DISTINCT FROM planned->>'source_lines_digest'
           OR fx.snapshot::jsonb->'adjustments' IS DISTINCT FROM planned->'adjustments'
           OR (r.snapshot::jsonb #> ARRAY['preview','fx_valuation','receipts',scope_code,'receipt_id'])
              IS DISTINCT FROM to_jsonb(fx.id)
           OR (fx.entry_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM accounting.entry_transaction
                WHERE entry_id=fx.entry_id AND root_transaction=txid_current())) THEN
            RAISE EXCEPTION 'Automatic FX receipt differs from the reviewed scope or ledger';
        END IF;
        IF jsonb_typeof(planned->'quote_audit_ids') IS DISTINCT FROM 'array'
           OR jsonb_array_length(planned->'quote_audit_ids') IS DISTINCT FROM jsonb_array_length(planned->'rates') THEN
            RAISE EXCEPTION 'Automatic FX requires exact saved provider quotes';
        END IF;
        FOR rate, quote_id IN
            SELECT a.value, (b.value #>> '{}')::integer
            FROM jsonb_array_elements(planned->'rates') WITH ORDINALITY a(value, position)
            JOIN jsonb_array_elements(planned->'quote_audit_ids') WITH ORDINALITY b(value, position) USING (position)
        LOOP
            IF rate->>'rate_source' IS DISTINCT FROM 'НБРБ: запись журнала № '||quote_id
               OR rate->>'rate_date' IS DISTINCT FROM planned->>'posting_date'
               OR NOT EXISTS (SELECT 1 FROM public.audit_log a WHERE a.id=quote_id
                    AND a.actor='nbrb' AND a.action='currency.nbrb.quote' AND a.detail->>'source'='NBRB'
                    AND a.entity_ref='nbrb:'||(rate->>'currency')||':'||(rate->>'rate_date')
                    AND a.detail->>'currency'=rate->>'currency' AND a.detail->>'date'=rate->>'rate_date'
                    AND a.detail::jsonb->'scale'=rate->'rate_scale'
                    AND (a.detail->>'official_rate')::numeric=(rate->>'rate')::numeric) THEN
                RAISE EXCEPTION 'Automatic FX rate differs from the saved provider quote';
            END IF;
        END LOOP;
        IF fx.entry_id IS NOT NULL THEN ids := array_append(ids, fx.entry_id); END IF;
    END LOOP;
    RETURN ids;
END
$check$;
"""

PATCHES = {
    "accounting.verify_monthly_depreciation(accounting.financial_close_receipt)": (
        ("OR (postings='[]' AND reviewed->>'closing_basis_digest'",
         "OR (postings='[]' AND r.snapshot->'fx_postings' IS NULL AND reviewed->>'closing_basis_digest'"),
    ),
    "accounting.validate_close_periods()": (
        ("depreciation_ids integer[];", "depreciation_ids integer[]; fx_ids integer[];"),
        ("depreciation_ids:=accounting.verify_monthly_depreciation(r);",
         "depreciation_ids:=accounting.verify_monthly_depreciation(r);\n  fx_ids:=accounting.verify_monthly_fx(r);"),
        ("AND NOT (e.id=ANY(depreciation_ids))) THEN",
         "AND NOT (e.id=ANY(depreciation_ids)) AND NOT (e.id=ANY(fx_ids))) THEN"),
        ("to_jsonb(initial_generation+cardinality(depreciation_ids))",
         "to_jsonb(initial_generation+cardinality(depreciation_ids)+cardinality(fx_ids))"),
    ),
}


def _patch(bind, *, reverse=False):
    for name, replacements in PATCHES.items():
        definition = bind.exec_driver_sql(f"SELECT pg_get_functiondef('{name}'::regprocedure)").scalar_one()
        for original, replacement in replacements:
            before, after = (replacement, original) if reverse else (original, replacement)
            if definition.count(before) != 1:
                raise RuntimeError(f"Unexpected monthly closing definition in {name}: {before}")
            definition = definition.replace(before, after, 1)
        bind.exec_driver_sql(definition, execution_options={"no_parameters": True})


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.exec_driver_sql(VERIFY, execution_options={"no_parameters": True})
        _patch(bind)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Monthly FX downgrade requires READ COMMITTED")
    bind.exec_driver_sql("LOCK TABLE accounting.financial_close_receipt IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("""
        SELECT EXISTS(SELECT 1 FROM accounting.financial_close_receipt WHERE snapshot::jsonb ? 'fx_postings')
    """).scalar_one():
        raise RuntimeError("Cannot downgrade with recorded automatic FX closing")
    _patch(bind, reverse=True)
    bind.exec_driver_sql("DROP FUNCTION accounting.verify_monthly_fx(accounting.financial_close_receipt)")
