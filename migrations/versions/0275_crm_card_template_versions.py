"""Store immutable versions of shared CRM card templates."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0275"
down_revision = "0274"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "crm_card_template_version",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False),
        sa.Column("entity", sa.String(16), nullable=False),
        sa.Column("funnel", sa.String(32), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("installation_revision", sa.Integer(), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("app_user.id"), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("template", JSONB(), nullable=False),
        sa.Column("restored_from", sa.Integer()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("organization_id", "entity", "funnel", "version", name="uq_crm_card_template_scope_version"),
        sa.ForeignKeyConstraint(
            ["organization_id", "entity", "funnel", "restored_from"],
            ["sales.crm_card_template_version." + column for column in ("organization_id", "entity", "funnel", "version")],
            name="fk_crm_card_template_restore_scope",
        ),
        sa.CheckConstraint(
            "(entity = 'deal' AND funnel <> '') OR (entity IN ('lead', 'company', 'contact') AND funnel = '')",
            name="crm_card_template_entity_scope",
        ),
        sa.CheckConstraint("version > 0 AND installation_revision > 0", name="crm_card_template_positive_versions"),
        sa.CheckConstraint("restored_from > 0 AND restored_from < version", name="crm_card_template_prior_version"),
        sa.CheckConstraint("length(trim(reason)) >= 3", name="crm_card_template_audit_reason"),
        schema="sales",
    )
    op.execute("""
        CREATE FUNCTION sales.reject_crm_card_template_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
          RAISE EXCEPTION 'CRM card template versions are immutable' USING ERRCODE = '23514';
        END $$;
        CREATE TRIGGER immutable_crm_card_template_version
        BEFORE UPDATE OR DELETE ON sales.crm_card_template_version
        FOR EACH ROW EXECUTE FUNCTION sales.reject_crm_card_template_mutation();
        CREATE TRIGGER no_truncate_crm_card_template_version
        BEFORE TRUNCATE ON sales.crm_card_template_version
        FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_crm_card_template_mutation();
    """)


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if not isinstance(isolation, str) or isolation.lower() != "read committed":
        raise RuntimeError("CRM card template downgrade requires READ COMMITTED")
    connection.exec_driver_sql("LOCK TABLE sales.crm_card_template_version IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT 1 FROM sales.crm_card_template_version LIMIT 1").first():
        raise RuntimeError("CRM card template history must be preserved")
    op.drop_table("crm_card_template_version", schema="sales")
    op.execute("DROP FUNCTION sales.reject_crm_card_template_mutation()")
