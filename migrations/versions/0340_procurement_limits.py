"""Use the existing approval ledger for a separate procurement spending limit."""

from importlib import import_module

from alembic import op

revision = "0340"
down_revision = "0339"
branch_labels = None
depends_on = None

budget_schema = import_module("migrations.versions.0338_bdr_income_plan")


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        budget_schema._budget_check("'cash','accrual','bdr','bdds','limit'")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.exec_driver_sql("LOCK TABLE accounting.expense_budget IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM accounting.expense_budget WHERE basis='limit')").scalar_one():
        raise RuntimeError("Cannot downgrade with a recorded procurement limit")
    budget_schema._budget_check("'cash','accrual','bdr','bdds'")
