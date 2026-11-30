"""Bind verified subsequent cash inflows to the close plan and FX receipt."""

from alembic import op

revision = "0336"
down_revision = "0335"
branch_labels = None
depends_on = None

VERIFIERS = (
    "accounting.verify_monthly_fx(accounting.financial_close_receipt)",
    "accounting.verify_quarter_fx(accounting.financial_close_receipt,jsonb)",
)
ANCHOR = "           OR fx.command::jsonb->'rates' IS DISTINCT FROM planned->'rates'"
VERIFICATION = ANCHOR + "\n           OR (fx.snapshot::jsonb #> '{basis,later_cash_inflows}')\n" \
    "              IS DISTINCT FROM planned->'later_cash_inflows'"


def _rewrite(bind, old, new):
    for name in VERIFIERS:
        definition = bind.exec_driver_sql(f"SELECT pg_get_functiondef('{name}'::regprocedure)").scalar_one()
        if definition.count(old) != 1:
            raise RuntimeError(f"Unexpected late cash inflow verification in {name}")
        bind.exec_driver_sql(definition.replace(old, new, 1), execution_options={"no_parameters": True})


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        _rewrite(bind, ANCHOR, VERIFICATION)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Late FX inflows downgrade requires READ COMMITTED")
    bind.exec_driver_sql("LOCK TABLE accounting.fx_revaluation_receipt IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("""
        SELECT EXISTS (SELECT 1 FROM accounting.fx_revaluation_receipt
            WHERE snapshot::jsonb->'basis' ? 'later_cash_inflows')
    """).scalar_one():
        raise RuntimeError("Cannot downgrade with recorded late cash inflow evidence")
    _rewrite(bind, VERIFICATION, ANCHOR)
