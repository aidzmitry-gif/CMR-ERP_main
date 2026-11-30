"""Allow audited funnel observation settings in the existing CRM version store."""

from alembic import op

revision = "0293"
down_revision = "0292"
branch_labels = None
depends_on = None

TABLE = "crm_card_template_version"
CONSTRAINT = "crm_card_template_entity_scope"
ORIGINAL = ("(entity IN ('deal', 'board_columns') AND funnel <> '') OR "
            "(entity IN ('lead', 'company', 'contact') AND funnel = '')")
EXPANDED = ("(entity IN ('deal', 'board_columns', 'stage_rules') AND funnel <> '') OR "
            "(entity IN ('lead', 'company', 'contact') AND funnel = '')")


def _replace_constraint(condition: str) -> None:
    op.drop_constraint(CONSTRAINT, TABLE, schema="sales", type_="check")
    op.create_check_constraint(CONSTRAINT, TABLE, condition, schema="sales")


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        _replace_constraint(EXPANDED)


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one().lower() != "read committed":
        raise RuntimeError("CRM stage rules downgrade requires READ COMMITTED")
    connection.exec_driver_sql("LOCK TABLE sales.crm_card_template_version IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql(
        "SELECT 1 FROM sales.crm_card_template_version WHERE entity = 'stage_rules' LIMIT 1"
    ).first():
        raise RuntimeError("CRM stage rule history must be preserved")
    _replace_constraint(ORIGINAL)
