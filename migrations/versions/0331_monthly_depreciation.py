"""Bind depreciation posted during one-month closing to its reviewed receipt."""

from pathlib import Path

from alembic import op

revision = "0331"
down_revision = "0330"
branch_labels = None
depends_on = None

PERIOD_GUARD = "accounting.validate_close_periods()"
PATCHES = (
    ("  new_target integer; final_org bigint;", "  new_target integer; final_org bigint; depreciation_ids integer[];"),
    (
        "  new_target:=CASE WHEN target_before IS NULL THEN 1 ELSE 0 END;",
        """  depreciation_ids:=accounting.verify_monthly_depreciation(r);
  new_target:=CASE WHEN target_before IS NULL THEN 1 ELSE 0 END;""",
    ),
    (
        "        AND e.id IS DISTINCT FROM r.monthly_entry_id AND e.id IS DISTINCT FROM r.annual_entry_id) THEN",
        """        AND e.id IS DISTINCT FROM r.monthly_entry_id AND e.id IS DISTINCT FROM r.annual_entry_id
        AND NOT (e.id=ANY(depreciation_ids))) THEN""",
    ),
    ("IS DISTINCT FROM to_jsonb(initial_generation) THEN",
     "IS DISTINCT FROM to_jsonb(initial_generation+cardinality(depreciation_ids)) THEN"),
)


def _rewrite_period_guard(bind, *, restore=False):
    definition = bind.exec_driver_sql(f"SELECT pg_get_functiondef('{PERIOD_GUARD}'::regprocedure)").scalar_one()
    for previous, next_definition in reversed(PATCHES) if restore else PATCHES:
        old, new = (next_definition, previous) if restore else (previous, next_definition)
        if definition.count(old) != 1:
            raise RuntimeError(f"Unexpected definition of {PERIOD_GUARD}: {old}")
        definition = definition.replace(old, new, 1)
    bind.exec_driver_sql(definition, execution_options={"no_parameters": True})


def _original_verifier():
    return Path(__file__).with_name("0330_quarter_depreciation.sql").read_text(encoding="utf-8")


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    # Both periods use the same amount, ledger, policy and root-transaction proof.
    shared = _original_verifier().replace(
        "accounting.verify_quarter_depreciation(\n    q accounting.financial_quarter_close_receipt, month_code text, reviewed jsonb",
        "accounting.verify_closing_depreciation(\n    org_key integer, expected_actor text, month_code text,\n"
        "    reviewed jsonb, automatic_evidence jsonb, postings jsonb",
        1,
    ).replace("q.snapshot::jsonb->'depreciation_postings'", "postings").replace(
        "(q.command::jsonb->'automatic_evidence')", "automatic_evidence",
    ).replace("q.organization_id", "org_key").replace("q.actor", "expected_actor")
    if "verify_closing_depreciation" not in shared or "q." in shared:
        raise RuntimeError("Unexpected depreciation verification definition")
    bind.exec_driver_sql(shared, execution_options={"no_parameters": True})
    bind.exec_driver_sql(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"),
                         execution_options={"no_parameters": True})
    _rewrite_period_guard(bind)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Monthly depreciation downgrade requires READ COMMITTED")
    bind.exec_driver_sql("LOCK TABLE accounting.financial_close_receipt IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("""
        SELECT 1 FROM accounting.financial_close_receipt WHERE command::jsonb ? 'automatic_request_digest' LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade after recording automatic monthly closing")
    _rewrite_period_guard(bind, restore=True)
    bind.exec_driver_sql(_original_verifier().replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1),
                         execution_options={"no_parameters": True})
    bind.exec_driver_sql("DROP FUNCTION accounting.verify_monthly_depreciation(accounting.financial_close_receipt)")
    bind.exec_driver_sql("DROP FUNCTION accounting.verify_closing_depreciation(integer,text,text,jsonb,jsonb,jsonb)")
