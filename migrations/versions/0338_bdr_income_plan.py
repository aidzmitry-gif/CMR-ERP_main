"""Keep accrual income and expenses in one immutable BDR version."""

import sqlalchemy as sa
from alembic import op

revision = "0338"
down_revision = "0337"
branch_labels = None
depends_on = None

SCHEMA = "accounting"
BUDGET_CHECK = "ck_expense_budget_expense_budget_draft_only"
GROUP_CHECK = "ck_expense_group_expense_group_income_code"


def _budget_check(bases):
    op.drop_constraint(op.f(BUDGET_CHECK), "expense_budget", schema=SCHEMA, type_="check")
    op.create_check_constraint(
        op.f(BUDGET_CHECK), "expense_budget",
        f"currency = 'BYN' AND basis IN ({bases}) AND state = 'draft'", schema=SCHEMA,
    )


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.add_column(
        "expense_group", sa.Column("budget_income", sa.Boolean(), nullable=False, server_default=sa.false()), schema=SCHEMA,
    )
    op.create_check_constraint(
        op.f(GROUP_CHECK), "expense_group", "NOT budget_income OR code = 'budget_income'", schema=SCHEMA,
    )
    _budget_check("'cash','accrual','bdr'")
    op.execute("""
        CREATE FUNCTION accounting.guard_bdr_article() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE article_code text; income boolean; basis text; marker jsonb;
        BEGIN
          SELECT a.code, g.budget_income, b.basis INTO article_code, income, basis
          FROM accounting.expense_article a
          JOIN accounting.expense_group g ON g.organization_id=a.organization_id AND g.id=a.group_id
          JOIN accounting.expense_budget b ON b.organization_id=a.organization_id AND b.id=NEW.budget_id
          WHERE a.organization_id=NEW.organization_id AND a.id=NEW.article_id;
          marker := NEW.article_snapshot::jsonb #> '{group,budget_income}';
          IF income AND (basis <> 'bdr' OR marker IS DISTINCT FROM 'true'::jsonb
              OR article_code NOT IN ('budget_goods_sales','budget_service_sales','budget_other_ledger_income')
              OR NEW.article_snapshot::jsonb->>'code' IS DISTINCT FROM article_code)
             OR NOT COALESCE(income,false) AND marker IS NOT NULL THEN
            RAISE EXCEPTION 'Budget article direction does not match its catalog';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER zz_expense_budget_line_direction BEFORE INSERT ON accounting.expense_budget_line
        FOR EACH ROW EXECUTE FUNCTION accounting.guard_bdr_article();
    """)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.exec_driver_sql("LOCK TABLE accounting.expense_group, accounting.expense_budget IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("""
        SELECT EXISTS (SELECT 1 FROM accounting.expense_budget WHERE basis='bdr')
          OR EXISTS (SELECT 1 FROM accounting.expense_group WHERE budget_income)
    """).scalar_one():
        raise RuntimeError("Cannot downgrade with a recorded BDR or its income catalog")
    op.execute("DROP TRIGGER zz_expense_budget_line_direction ON accounting.expense_budget_line")
    op.execute("DROP FUNCTION accounting.guard_bdr_article()")
    _budget_check("'cash','accrual'")
    op.drop_constraint(op.f(GROUP_CHECK), "expense_group", schema=SCHEMA, type_="check")
    op.drop_column("expense_group", "budget_income", schema=SCHEMA)
