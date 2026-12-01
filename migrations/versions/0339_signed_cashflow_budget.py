"""Add an immutable signed cash budget with typed flow categories."""

from importlib import import_module

import sqlalchemy as sa
from alembic import op

revision = "0339"
down_revision = "0338"
branch_labels = None
depends_on = None

previous = import_module("migrations.versions.0338_bdr_income_plan")
GROUP_CHECK = "ck_expense_group_expense_group_cashflow_code"


def _ordinary_month_guard(*, typed_variants):
    when = """WHEN ((NEW.article_snapshot::jsonb #> '{group,budget_cashflow}') IS DISTINCT FROM 'true'::jsonb)""" if typed_variants else ""
    op.execute("DROP TRIGGER valid_expense_months ON accounting.expense_budget_line")
    op.execute(
        "CREATE TRIGGER valid_expense_months BEFORE INSERT ON accounting.expense_budget_line "
        f"FOR EACH ROW {when} EXECUTE FUNCTION accounting.guard_expense_months()"
    )


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.add_column("expense_group", sa.Column("budget_cashflow", sa.Boolean(), nullable=False, server_default=sa.false()),
                  schema="accounting")
    op.create_check_constraint(op.f(GROUP_CHECK), "expense_group",
                               "NOT budget_cashflow OR code = 'budget_cashflow'", schema="accounting")
    previous._budget_check("'cash','accrual','bdr','bdds'")
    _ordinary_month_guard(typed_variants=True)
    op.execute(r"""
        CREATE FUNCTION accounting.guard_bdds_months() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE typed boolean; basis text; code text; marker jsonb; cell jsonb; amount text;
                positive constant text := '^(0|[1-9][0-9]{0,15})\.[0-9]{2}$';
        BEGIN
          SELECT g.budget_cashflow, b.basis, a.code INTO typed, basis, code
          FROM accounting.expense_article a
          JOIN accounting.expense_group g ON g.organization_id=a.organization_id AND g.id=a.group_id
          JOIN accounting.expense_budget b ON b.organization_id=a.organization_id AND b.id=NEW.budget_id
          WHERE a.organization_id=NEW.organization_id AND a.id=NEW.article_id;
          marker := NEW.article_snapshot::jsonb #> '{group,budget_cashflow}';
          IF basis IS DISTINCT FROM 'bdds' AND NOT COALESCE(typed,false) AND marker IS NULL THEN
            RETURN NEW;
          END IF;
          IF basis IS DISTINCT FROM 'bdds' OR typed IS DISTINCT FROM true
             OR marker IS DISTINCT FROM 'true'::jsonb
             OR code !~ '^budget_cash_(operating|investing|financing)_(inflow|outflow)$'
             OR NEW.article_snapshot::jsonb->>'code' IS DISTINCT FROM code THEN
            RAISE EXCEPTION 'Cash flow budget article does not match its catalog';
          END IF;
          IF jsonb_typeof(NEW.months::jsonb) IS DISTINCT FROM 'array' OR jsonb_array_length(NEW.months::jsonb)<>12 THEN
            RAISE EXCEPTION 'Expense budget requires twelve monthly cells';
          END IF;
          FOR cell IN SELECT value FROM jsonb_array_elements(NEW.months::jsonb) LOOP
            IF cell='null'::jsonb THEN CONTINUE; END IF;
            amount := cell #>> '{}';
            IF jsonb_typeof(cell) IS DISTINCT FROM 'string'
               OR (right(code,7)='_inflow' AND amount !~ positive)
               OR (right(code,8)='_outflow' AND amount <> '0.00'
                   AND (left(amount,1)<>'-' OR substr(amount,2) !~ positive OR amount='-0.00')) THEN
              RAISE EXCEPTION 'Cash flow budget cell has an invalid decimal or direction';
            END IF;
          END LOOP;
          RETURN NEW;
        END $$;
        CREATE TRIGGER zz_expense_budget_line_cashflow BEFORE INSERT ON accounting.expense_budget_line
        FOR EACH ROW EXECUTE FUNCTION accounting.guard_bdds_months();
    """)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.exec_driver_sql("LOCK TABLE accounting.expense_group, accounting.expense_budget IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("""
        SELECT EXISTS (SELECT 1 FROM accounting.expense_budget WHERE basis='bdds')
           OR EXISTS (SELECT 1 FROM accounting.expense_group WHERE budget_cashflow)
    """).scalar_one():
        raise RuntimeError("Cannot downgrade with a recorded cash flow budget or its catalog")
    op.execute("DROP TRIGGER zz_expense_budget_line_cashflow ON accounting.expense_budget_line")
    op.execute("DROP FUNCTION accounting.guard_bdds_months()")
    _ordinary_month_guard(typed_variants=False)
    previous._budget_check("'cash','accrual','bdr'")
    op.drop_constraint(op.f(GROUP_CHECK), "expense_group", schema="accounting", type_="check")
    op.drop_column("expense_group", "budget_cashflow", schema="accounting")
