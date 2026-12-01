"""Keep the authenticated commercial context of a seller's new lead."""

import sqlalchemy as sa
from alembic import op

revision = "0274"
down_revision = "0273"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "crm_work_intake",
        sa.Column("lead_id", sa.Integer(), sa.ForeignKey("leads.lead.id"), primary_key=True),
        sa.Column("deal_id", sa.Integer(), sa.ForeignKey("sales.deal.id"), unique=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("hr.employee.id"), nullable=False),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False),
        sa.Column("installation_revision", sa.Integer(), nullable=False),
        sa.CheckConstraint("installation_revision > 0", name=op.f("ck_crm_work_intake_crm_work_intake_revision")),
    )
    op.execute("""
        CREATE FUNCTION protect_crm_work_intake() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'INSERT' THEN
            IF NEW.deal_id IS NULL AND EXISTS (
                SELECT 1 FROM leads.lead l
                JOIN platform_installation i ON i.id = 1
                WHERE l.id = NEW.lead_id AND l.status = 'new' AND l.deal_id IS NULL
                  AND l.owner_id = NEW.employee_id AND l.crm_client_id IS NOT NULL
                  AND i.organization_id = NEW.organization_id AND i.revision = NEW.installation_revision
              )
            THEN RETURN NEW;
            END IF;
          END IF;
          IF TG_OP = 'UPDATE' THEN
            IF OLD.deal_id IS NULL AND NEW.deal_id IS NOT NULL
              AND (NEW.lead_id, NEW.employee_id, NEW.organization_id, NEW.installation_revision)
                = (OLD.lead_id, OLD.employee_id, OLD.organization_id, OLD.installation_revision)
              AND EXISTS (
                SELECT 1 FROM leads.lead l JOIN sales.deal d ON d.id = NEW.deal_id
                WHERE l.id = NEW.lead_id AND l.deal_id = d.id AND l.status = 'converted'
                  AND l.owner_id = NEW.employee_id AND d.owner_id = l.owner_id
                  AND d.number = 'CRM-LEAD-' || l.id::text
                  AND l.crm_client_id = d.crm_client_id
                  AND l.crm_contact_id IS NOT DISTINCT FROM d.crm_contact_id
              )
              AND NOT EXISTS (
                SELECT 1 FROM sales.deal_ownership o
                WHERE o.deal_id = NEW.deal_id AND o.organization_id <> NEW.organization_id
              )
            THEN RETURN NEW;
            END IF;
          END IF;
          RAISE EXCEPTION 'CRM work intake evidence cannot be modified' USING ERRCODE = '23514';
        END $$;
        CREATE TRIGGER immutable_crm_work_intake BEFORE INSERT OR UPDATE OR DELETE ON crm_work_intake
          FOR EACH ROW EXECUTE FUNCTION protect_crm_work_intake();
        CREATE TRIGGER no_truncate_crm_work_intake BEFORE TRUNCATE ON crm_work_intake
          FOR EACH STATEMENT EXECUTE FUNCTION protect_crm_work_intake();
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    connection = op.get_bind()
    connection.exec_driver_sql("LOCK TABLE crm_work_intake IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT 1 FROM crm_work_intake LIMIT 1").first():
        raise RuntimeError("CRM work intake evidence must be preserved")
    op.drop_table("crm_work_intake")
    op.execute("DROP FUNCTION protect_crm_work_intake()")
