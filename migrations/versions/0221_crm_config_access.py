"""Add empty append-only per-organization CRM configuration grant history.

The table records only explicit technical-specialist appointments. It has no
seed, backfill, assignment API, or implicit role grants.
"""

import sqlalchemy as sa
from alembic import op

revision = "0221"
down_revision = "0220"
branch_labels = None
depends_on = None


def _require_postgresql(connection) -> None:
    dialect = getattr(getattr(connection, "dialect", None), "name", None)
    if dialect != "postgresql":
        raise RuntimeError("CRM configuration grant history requires PostgreSQL")


def upgrade() -> None:
    connection = op.get_bind()
    _require_postgresql(connection)
    op.create_table(
        "crm_config_access_grant_revision",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(7), nullable=False),
        sa.Column("actor_identity", sa.String(200), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["accounting.organization.id"],
            name="fk_crm_config_grant_organization",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["app_user.id"], name="fk_crm_config_grant_user",
        ),
        sa.UniqueConstraint(
            "organization_id", "user_id", "revision",
            name="uq_crm_config_grant_org_user_revision",
        ),
        sa.CheckConstraint("id > 0", name="crm_config_grant_id_positive"),
        sa.CheckConstraint("organization_id > 0", name="crm_config_grant_org_positive"),
        sa.CheckConstraint("user_id > 0", name="crm_config_grant_user_positive"),
        sa.CheckConstraint("revision > 0", name="crm_config_grant_revision_positive"),
        sa.CheckConstraint(
            "state IN ('active', 'revoked')", name="crm_config_grant_state",
        ),
        sa.CheckConstraint(
            "actor_identity = trim(actor_identity) AND length(actor_identity) BETWEEN 1 AND 200",
            name="crm_config_grant_actor_identity",
        ),
        schema="sales",
    )
    op.execute("""
        CREATE FUNCTION sales.reject_crm_config_grant_revision_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            RAISE EXCEPTION 'CRM configuration grant revisions are immutable' USING ERRCODE = '23514';
        END $$
    """)
    op.execute("""
        CREATE TRIGGER immutable_crm_config_access_grant_revision
        BEFORE UPDATE OR DELETE ON sales.crm_config_access_grant_revision
        FOR EACH ROW EXECUTE FUNCTION sales.reject_crm_config_grant_revision_mutation()
    """)
    op.execute("""
        CREATE TRIGGER no_truncate_crm_config_access_grant_revision
        BEFORE TRUNCATE ON sales.crm_config_access_grant_revision
        FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_crm_config_grant_revision_mutation()
    """)


def downgrade() -> None:
    connection = op.get_bind()
    _require_postgresql(connection)
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if not isinstance(isolation, str) or isolation.lower() != "read committed":
        raise RuntimeError("CRM configuration grants require READ COMMITTED downgrade guard")
    connection.exec_driver_sql(
        "LOCK TABLE sales.crm_config_access_grant_revision IN ACCESS EXCLUSIVE MODE"
    )
    existing = connection.exec_driver_sql(
        "SELECT 1 FROM sales.crm_config_access_grant_revision LIMIT 1"
    ).first()
    if existing is not None:
        raise RuntimeError("CRM configuration grant history must be preserved; refusing downgrade")
    op.drop_table("crm_config_access_grant_revision", schema="sales")
    op.execute("DROP FUNCTION sales.reject_crm_config_grant_revision_mutation()")
