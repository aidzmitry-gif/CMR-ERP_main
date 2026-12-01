"""Bind FX revaluations to the quarter review and its monthly receipts."""

from alembic import op

revision = "0335"
down_revision = "0334"
branch_labels = None
depends_on = None

PERIOD_PACKET = "accounting.validate_quarter_posting_packet(integer)"
MONTHLY_FX = "accounting.verify_monthly_fx(accounting.financial_close_receipt)"
QUARTER_FX = "accounting.verify_quarter_fx(accounting.financial_close_receipt,jsonb)"

PROJECTED_EFFECTS = """coalesce((SELECT jsonb_agg(effect.value - 'line_ids' ORDER BY effect.ordinality)
               FROM jsonb_array_elements(fx.snapshot::jsonb->'adjustments') WITH ORDINALITY effect), '[]'::jsonb)"""

VERIFIER_PATCH = (
    ("accounting.verify_monthly_fx(r accounting.financial_close_receipt)",
     "accounting.verify_quarter_fx(r accounting.financial_close_receipt, plans jsonb)"),
    ("    plans jsonb := r.snapshot::jsonb #> '{automatic_review,automatic_checks,fx_plan}';\n", ""),
    ("fx.snapshot::jsonb->'adjustments' IS DISTINCT FROM planned->'adjustments'",
     PROJECTED_EFFECTS + " IS DISTINCT FROM planned->'adjustments'"),
)

PACKET_PATCH = (
    ("month_depreciation integer[];", "month_depreciation integer[]; month_fx integer[]; fx_plan jsonb;"),
    ("    prior_entries:=CASE WHEN original IS NULL THEN 0 ELSE cardinality(posted_ids) END\n"
     "                   +cardinality(month_depreciation);",
     """    fx_plan:=reviewed #> '{automatic_checks,fx_plan}';
    IF (fx_plan IS NOT NULL OR member.snapshot::jsonb ? 'fx_postings')
       AND ((q.command::jsonb->'automatic_evidence') IS DISTINCT FROM 'true'::jsonb
            OR reviewed->'policy_id' IS DISTINCT FROM member.snapshot::jsonb #> '{preview,policy_id}') THEN
      RAISE EXCEPTION 'Quarter FX requires the reviewed automatic closing policy';
    END IF;
    month_fx:=accounting.verify_quarter_fx(member, fx_plan);
    prior_entries:=CASE WHEN original IS NULL THEN 0 ELSE cardinality(posted_ids) END
                   +cardinality(month_depreciation)+cardinality(month_fx);"""),
    ("posted_ids:=posted_ids||month_depreciation||array_remove",
     "posted_ids:=posted_ids||month_depreciation||month_fx||array_remove"),
)


def _definition(bind, signature):
    return bind.exec_driver_sql(f"SELECT pg_get_functiondef('{signature}'::regprocedure)").scalar_one()


def _apply(bind, signature, patches):
    definition = _definition(bind, signature)
    for old, new in patches:
        if definition.count(old) != 1:
            raise RuntimeError(f"Unexpected definition of {signature}: {old}")
        definition = definition.replace(old, new, 1)
    bind.exec_driver_sql(definition, execution_options={"no_parameters": True})


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    _apply(bind, MONTHLY_FX, VERIFIER_PATCH)
    _apply(bind, PERIOD_PACKET, PACKET_PATCH)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Quarterly FX downgrade requires READ COMMITTED")
    bind.exec_driver_sql("LOCK TABLE accounting.financial_close_receipt IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("""
        SELECT EXISTS(SELECT 1 FROM accounting.financial_close_receipt
            WHERE command::jsonb ? 'quarter_request_key' AND snapshot::jsonb ? 'fx_postings')
    """).scalar_one():
        raise RuntimeError("Cannot downgrade with recorded quarter FX closing")
    _apply(bind, PERIOD_PACKET, ((new, old) for old, new in reversed(PACKET_PATCH)))
    bind.exec_driver_sql(f"DROP FUNCTION {QUARTER_FX}")
