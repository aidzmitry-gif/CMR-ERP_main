"""Keep the exact selected source of a new repeat order."""

import sqlalchemy as sa
from alembic import op

revision = "0283"
down_revision = "0282"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "crm_repeat_order_source",
        sa.Column("deal_id", sa.Integer(), sa.ForeignKey("crm_direct_deal_intake.deal_id"), primary_key=True),
        sa.Column("source_deal_id", sa.Integer(), sa.ForeignKey("sales.deal.id"), nullable=False),
        sa.CheckConstraint("source_deal_id < deal_id", name=op.f("ck_crm_repeat_order_source_crm_repeat_order_previous_deal")),
    )
    op.execute("""
        CREATE FUNCTION protect_crm_repeat_order_source() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'INSERT' THEN
            IF EXISTS (
                SELECT 1 FROM crm_direct_deal_intake intake
                JOIN sales.deal target ON target.id = intake.deal_id
                JOIN sales.deal source ON source.id = NEW.source_deal_id
                LEFT JOIN sales.deal_ownership book ON book.deal_id = source.id
                LEFT JOIN crm_direct_deal_intake direct ON direct.deal_id = source.id
                WHERE target.id = NEW.deal_id
                  AND target.funnel = 'repeat_clients' AND target.stage = 'rp_request'
                  AND target.crm_client_id = source.crm_client_id
                  AND target.crm_contact_id IS NOT DISTINCT FROM source.crm_contact_id
                  AND target.branch_id IS NOT DISTINCT FROM source.branch_id
                  AND target.owner_id = source.owner_id
                  AND intake.organization_id = COALESCE(book.organization_id, direct.organization_id,
                                                       sales.crm_lead_card_organization(source.id))
              ) THEN RETURN NEW;
            END IF;
          END IF;
          RAISE EXCEPTION 'CRM repeat order source must stay confirmed and immutable' USING ERRCODE = '23514';
        END $$;
        CREATE TRIGGER immutable_crm_repeat_order_source
          BEFORE INSERT OR UPDATE OR DELETE ON crm_repeat_order_source
          FOR EACH ROW EXECUTE FUNCTION protect_crm_repeat_order_source();
        CREATE TRIGGER no_truncate_crm_repeat_order_source
          BEFORE TRUNCATE ON crm_repeat_order_source
          FOR EACH STATEMENT EXECUTE FUNCTION protect_crm_repeat_order_source();
    """)


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one().lower() != "read committed":
        raise RuntimeError("CRM repeat order downgrade requires READ COMMITTED")
    connection.exec_driver_sql("LOCK TABLE crm_repeat_order_source IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT 1 FROM crm_repeat_order_source LIMIT 1").first():
        raise RuntimeError("Repeat order sources must be preserved before downgrading")
    op.drop_table("crm_repeat_order_source")
    op.execute("DROP FUNCTION protect_crm_repeat_order_source()")
