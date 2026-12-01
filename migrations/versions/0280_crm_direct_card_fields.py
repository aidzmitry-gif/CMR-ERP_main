"""Allow CRM field values for deals with an authenticated direct intake."""

from alembic import op

revision = "0280"
down_revision = "0279"
branch_labels = None
depends_on = None

TABLE = "deal_custom_card_values"
OLD_FK = "fk_deal_custom_card_values_deal_id_deal_ownership"
DEAL_FK = "fk_deal_custom_card_values_deal_id_deal"


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.drop_constraint(op.f(OLD_FK), TABLE, schema="sales", type_="foreignkey")
    op.create_foreign_key(op.f(DEAL_FK), TABLE, "deal", ["deal_id"], ["id"],
                          source_schema="sales", referent_schema="sales")
    op.execute("""
        CREATE FUNCTION sales.require_crm_custom_origin() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'UPDATE' THEN
            IF (NEW.deal_id, NEW.funnel) IS DISTINCT FROM (OLD.deal_id, OLD.funnel) THEN
              RAISE EXCEPTION 'CRM field values must keep their original deal and funnel' USING ERRCODE = '23514';
            END IF;
          END IF;
          IF EXISTS (SELECT 1 FROM sales.deal_ownership o WHERE o.deal_id = NEW.deal_id)
             OR EXISTS (SELECT 1 FROM crm_direct_deal_intake i WHERE i.deal_id = NEW.deal_id) THEN
            RETURN NEW;
          END IF;
          RAISE EXCEPTION 'CRM field values require confirmed deal provenance' USING ERRCODE = '23514';
        END $$;
        CREATE TRIGGER crm_custom_values_origin BEFORE INSERT OR UPDATE ON sales.deal_custom_card_values
          FOR EACH ROW EXECUTE FUNCTION sales.require_crm_custom_origin();
    """)


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one().lower() != "read committed":
        raise RuntimeError("CRM field downgrade requires READ COMMITTED")
    connection.exec_driver_sql("LOCK TABLE sales.deal_custom_card_values IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1 FROM sales.deal_custom_card_values v
        WHERE NOT EXISTS (SELECT 1 FROM sales.deal_ownership o WHERE o.deal_id = v.deal_id)
        LIMIT 1
    """).first():
        raise RuntimeError("Direct CRM field values must be preserved before downgrading")
    op.execute("DROP TRIGGER crm_custom_values_origin ON sales.deal_custom_card_values")
    op.execute("DROP FUNCTION sales.require_crm_custom_origin()")
    op.drop_constraint(op.f(DEAL_FK), TABLE, schema="sales", type_="foreignkey")
    op.create_foreign_key(op.f(OLD_FK), TABLE, "deal_ownership", ["deal_id"], ["deal_id"],
                          source_schema="sales", referent_schema="sales")
