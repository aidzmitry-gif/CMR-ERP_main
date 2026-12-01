"""Keep direct CRM creation evidence before accounting ownership."""

import sqlalchemy as sa
from alembic import op

revision = "0279"
down_revision = "0278"
branch_labels = None
depends_on = None

TABLE = "crm_direct_deal_intake"


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        TABLE,
        sa.Column("deal_id", sa.Integer(), sa.ForeignKey("sales.deal.id"), primary_key=True),
        sa.Column("initial_owner_id", sa.Integer(), sa.ForeignKey("hr.employee.id"), nullable=False),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False, index=True),
        sa.Column("installation_revision", sa.Integer(), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("app_user.id"), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.CheckConstraint("installation_revision > 0", name=op.f("ck_crm_direct_deal_intake_crm_direct_deal_intake_revision")),
        sa.UniqueConstraint("actor_user_id", "request_key"),
    )
    op.execute("""
        CREATE FUNCTION protect_crm_direct_deal_intake() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'INSERT' THEN
            IF EXISTS (
                SELECT 1 FROM sales.deal d
                JOIN platform_installation i ON i.id = 1
                JOIN hr.employee e ON e.id = NEW.initial_owner_id AND e.status = 'active'
                JOIN app_user u ON u.id = NEW.actor_user_id AND u.status = 'active'
                WHERE d.id = NEW.deal_id AND d.crm_client_id IS NOT NULL
                  AND d.owner_id = NEW.initial_owner_id
                  AND i.organization_id = NEW.organization_id AND i.revision = NEW.installation_revision
                  AND NOT EXISTS (SELECT 1 FROM sales.deal_ownership o WHERE o.deal_id = d.id)
                  AND NOT EXISTS (SELECT 1 FROM crm_work_intake l WHERE l.deal_id = d.id)
              )
            THEN RETURN NEW;
            END IF;
          END IF;
          RAISE EXCEPTION 'Direct CRM deal intake evidence cannot be modified' USING ERRCODE = '23514';
        END $$;
        CREATE TRIGGER immutable_crm_direct_deal_intake
          BEFORE INSERT OR UPDATE OR DELETE ON crm_direct_deal_intake
          FOR EACH ROW EXECUTE FUNCTION protect_crm_direct_deal_intake();
        CREATE TRIGGER no_truncate_crm_direct_deal_intake
          BEFORE TRUNCATE ON crm_direct_deal_intake
          FOR EACH STATEMENT EXECUTE FUNCTION protect_crm_direct_deal_intake();
    """)


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one().lower() != "read committed":
        raise RuntimeError("CRM deal intake downgrade requires READ COMMITTED")
    connection.exec_driver_sql("LOCK TABLE crm_direct_deal_intake IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT 1 FROM crm_direct_deal_intake LIMIT 1").first():
        raise RuntimeError("Direct CRM deal intake evidence must be preserved")
    op.drop_table(TABLE)
    op.execute("DROP FUNCTION protect_crm_direct_deal_intake()")
