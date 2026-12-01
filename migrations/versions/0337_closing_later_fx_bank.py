"""Bind the exact later bank cash movements to the reviewed close."""

from importlib import import_module

from alembic import op

revision = "0337"
down_revision = "0336"
branch_labels = None
depends_on = None

previous = import_module("migrations.versions.0336_closing_later_fx_inflows")
ANCHOR = "              IS DISTINCT FROM planned->'later_cash_inflows'"
VERIFICATION = ANCHOR + "\n           OR (fx.snapshot::jsonb #> '{basis,later_bank_movements}')\n" \
    "              IS DISTINCT FROM planned->'later_bank_movements'"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        previous._rewrite(bind, ANCHOR, VERIFICATION)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Late FX bank movements downgrade requires READ COMMITTED")
    bind.exec_driver_sql("LOCK TABLE accounting.fx_revaluation_receipt IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("""
        SELECT EXISTS (SELECT 1 FROM accounting.fx_revaluation_receipt
            WHERE snapshot::jsonb->'basis' ? 'later_bank_movements')
    """).scalar_one():
        raise RuntimeError("Cannot downgrade with recorded late bank movement evidence")
    previous._rewrite(bind, VERIFICATION, ANCHOR)
