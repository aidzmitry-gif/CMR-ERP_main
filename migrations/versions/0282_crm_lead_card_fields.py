"""Accept immutable converted-lead provenance for CRM card values."""

from alembic import op

revision = "0282"
down_revision = "0281"
branch_labels = None
depends_on = None


def _replace_origin_check(*, allow_lead: bool) -> None:
    lead_check = "OR sales.crm_lead_card_organization(NEW.deal_id) IS NOT NULL" if allow_lead else ""
    op.execute(f"""
        CREATE OR REPLACE FUNCTION sales.require_crm_custom_origin() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'UPDATE' THEN
            IF (NEW.deal_id, NEW.funnel) IS DISTINCT FROM (OLD.deal_id, OLD.funnel) THEN
              RAISE EXCEPTION 'CRM field values must keep their original deal and funnel' USING ERRCODE = '23514';
            END IF;
          END IF;
          IF EXISTS (SELECT 1 FROM sales.deal_ownership o WHERE o.deal_id = NEW.deal_id)
             OR EXISTS (SELECT 1 FROM crm_direct_deal_intake i WHERE i.deal_id = NEW.deal_id)
             {lead_check} THEN
            RETURN NEW;
          END IF;
          RAISE EXCEPTION 'CRM field values require confirmed deal provenance' USING ERRCODE = '23514';
        END $$;
    """)


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        CREATE FUNCTION sales.crm_lead_card_organization(deal_key integer)
        RETURNS integer LANGUAGE sql STABLE AS $$
          SELECT organization_id FROM public.crm_work_intake WHERE deal_id = deal_key
        $$;
    """)
    _replace_origin_check(allow_lead=True)


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one().lower() != "read committed":
        raise RuntimeError("CRM lead field downgrade requires READ COMMITTED")
    connection.exec_driver_sql("LOCK TABLE sales.deal_custom_card_values IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1 FROM sales.deal_custom_card_values v
        WHERE NOT EXISTS (SELECT 1 FROM sales.deal_ownership o WHERE o.deal_id = v.deal_id)
          AND NOT EXISTS (SELECT 1 FROM crm_direct_deal_intake i WHERE i.deal_id = v.deal_id)
        LIMIT 1
    """).first():
        raise RuntimeError("Converted lead CRM field values must be preserved before downgrading")
    _replace_origin_check(allow_lead=False)
    op.execute("DROP FUNCTION sales.crm_lead_card_organization(integer)")
