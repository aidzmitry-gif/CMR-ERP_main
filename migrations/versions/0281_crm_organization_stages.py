"""Bind additional CRM stages to one organization and preserve their history."""

import sqlalchemy as sa
from alembic import op

revision = "0281"
down_revision = "0280"
branch_labels = None
depends_on = None

TABLE = "crm_organization_stage"


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    connection.exec_driver_sql("LOCK TABLE sales.stage IN SHARE ROW EXCLUSIVE MODE")
    if connection.execute(sa.text("""
        SELECT 1 WHERE EXISTS (SELECT 1 FROM sales.stage WHERE code LIKE 'crmorg-%')
           OR EXISTS (SELECT 1 FROM sales.deal WHERE stage LIKE 'crmorg-%')
           OR EXISTS (SELECT 1 FROM sales.deal_stage_event
                      WHERE from_stage LIKE 'crmorg-%' OR to_stage LIKE 'crmorg-%')
    """)).first():
        raise RuntimeError("The organization stage code namespace is already in use")
    op.create_table(
        TABLE,
        sa.Column("code", sa.String(32), sa.ForeignKey("sales.stage.code"), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"),
                  nullable=False, index=True),
        sa.Column("retired_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("code LIKE 'crmorg-%'", name="organization_stage_namespace"),
        schema="sales",
    )
    op.execute("""
        CREATE FUNCTION sales.guard_crm_stage_definition() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP <> 'INSERT' AND OLD.code LIKE 'crmorg-%' THEN
            RAISE EXCEPTION 'Organization stage identity is immutable' USING ERRCODE = '23514';
          END IF;
          IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
          IF NEW.code LIKE 'crmorg-%' AND (
                 TG_OP <> 'INSERT' OR NEW.code !~ '^crmorg-[0-9a-f]{25}$'
                 OR NEW.kind <> 'normal' OR NOT NEW.is_active
             ) THEN
            RAISE EXCEPTION 'Invalid organization stage definition' USING ERRCODE = '23514';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER protect_crm_stage_definition
          BEFORE INSERT OR UPDATE OR DELETE ON sales.stage
          FOR EACH ROW EXECUTE FUNCTION sales.guard_crm_stage_definition();

        CREATE FUNCTION sales.require_crm_stage_scope() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NOT EXISTS (SELECT 1 FROM sales.crm_organization_stage WHERE code = NEW.code) THEN
            RAISE EXCEPTION 'Organization stage requires its scope' USING ERRCODE = '23514';
          END IF;
          RETURN NULL;
        END $$;
        CREATE CONSTRAINT TRIGGER require_crm_stage_scope
          AFTER INSERT ON sales.stage DEFERRABLE INITIALLY DEFERRED
          FOR EACH ROW WHEN (NEW.code LIKE 'crmorg-%')
          EXECUTE FUNCTION sales.require_crm_stage_scope();

        CREATE FUNCTION sales.protect_crm_stage_scope() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE stage_id integer; stage_funnel varchar;
        BEGIN
          IF TG_OP = 'INSERT' AND NEW.retired_at IS NULL THEN RETURN NEW; END IF;
          IF TG_OP <> 'UPDATE' THEN
            RAISE EXCEPTION 'Organization stage scope is durable' USING ERRCODE = '23514';
          END IF;
          IF (NEW.code, NEW.organization_id) IS DISTINCT FROM (OLD.code, OLD.organization_id)
             OR OLD.retired_at IS NOT NULL OR NEW.retired_at IS NULL THEN
            RAISE EXCEPTION 'Organization stage can only be retired once' USING ERRCODE = '23514';
          END IF;
          IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'Organization stage retirement requires READ COMMITTED' USING ERRCODE = '23514';
          END IF;
          -- Existing deal transitions and stage semantics already share this transaction lock.
          PERFORM pg_advisory_xact_lock(1935764588, 1);
          SELECT id, funnel INTO STRICT stage_id, stage_funnel FROM sales.stage WHERE code = OLD.code;
          IF EXISTS (SELECT 1 FROM sales.deal WHERE stage = OLD.code)
             OR EXISTS (
               SELECT 1 FROM sales.deal_stage_event WHERE from_stage = OLD.code OR to_stage = OLD.code
             )
             OR EXISTS (
               SELECT 1 FROM (
                 SELECT template FROM sales.crm_card_template_version
                 WHERE organization_id = OLD.organization_id AND entity = 'deal' AND funnel = stage_funnel
                 ORDER BY version DESC LIMIT 1
               ) published
               CROSS JOIN LATERAL jsonb_array_elements(published.template::jsonb->'fields') AS fields(field)
               WHERE NOT COALESCE((field->>'archived')::boolean, false)
                 AND (field->'rule'->>'mode') IN ('required', 'action')
                 AND COALESCE(field->'rule'->'stages', '[]'::jsonb) @> jsonb_build_array(stage_id)
             ) THEN
            RAISE EXCEPTION 'Organization stage is used by a deal, history or a published rule' USING ERRCODE = '23514';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER protect_crm_stage_scope
          BEFORE INSERT OR UPDATE OR DELETE ON sales.crm_organization_stage
          FOR EACH ROW EXECUTE FUNCTION sales.protect_crm_stage_scope();
        CREATE TRIGGER no_truncate_crm_stage_scope
          BEFORE TRUNCATE ON sales.crm_organization_stage
          FOR EACH STATEMENT EXECUTE FUNCTION sales.protect_crm_stage_scope();

        CREATE FUNCTION sales.check_crm_stage_assignment() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE stage_org integer; deal_org integer;
        BEGIN
          SELECT scope.organization_id INTO stage_org FROM sales.crm_organization_stage scope
          JOIN sales.stage stage ON stage.code = scope.code AND stage.funnel = NEW.funnel
          WHERE scope.code = NEW.stage AND scope.retired_at IS NULL;
          SELECT COALESCE(
            (SELECT organization_id FROM sales.deal_ownership WHERE deal_id = NEW.id),
            (SELECT organization_id FROM crm_direct_deal_intake WHERE deal_id = NEW.id),
            (SELECT organization_id FROM crm_work_intake WHERE deal_id = NEW.id)
          ) INTO deal_org;
          IF stage_org IS NULL OR deal_org IS DISTINCT FROM stage_org THEN
            RAISE EXCEPTION 'Organization stage requires a matching deal scope' USING ERRCODE = '23514';
          END IF;
          RETURN NULL;
        END $$;
        CREATE CONSTRAINT TRIGGER check_crm_stage_assignment
          AFTER INSERT OR UPDATE OF funnel, stage ON sales.deal DEFERRABLE INITIALLY DEFERRED
          FOR EACH ROW WHEN (NEW.stage LIKE 'crmorg-%')
          EXECUTE FUNCTION sales.check_crm_stage_assignment();

        CREATE FUNCTION sales.check_crm_stage_book_claim() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM sales.deal d LEFT JOIN sales.crm_organization_stage scope ON scope.code = d.stage
            WHERE d.id = NEW.deal_id AND d.stage LIKE 'crmorg-%'
              AND scope.organization_id IS DISTINCT FROM NEW.organization_id
          ) THEN
            RAISE EXCEPTION 'Organization stage and book claim must agree' USING ERRCODE = '23514';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER check_crm_stage_book_claim
          BEFORE INSERT ON sales.deal_ownership
          FOR EACH ROW EXECUTE FUNCTION sales.check_crm_stage_book_claim();
    """)


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Organization stage downgrade requires READ COMMITTED")
    connection.exec_driver_sql("LOCK TABLE sales.stage, sales.crm_organization_stage IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT 1 FROM sales.crm_organization_stage LIMIT 1").first():
        raise RuntimeError("Organization stage scope and history must be preserved")
    op.execute("DROP TRIGGER check_crm_stage_book_claim ON sales.deal_ownership")
    op.execute("DROP TRIGGER check_crm_stage_assignment ON sales.deal")
    op.execute("DROP TRIGGER require_crm_stage_scope ON sales.stage")
    op.execute("DROP TRIGGER protect_crm_stage_definition ON sales.stage")
    op.drop_table(TABLE, schema="sales")
    op.execute("""
        DROP FUNCTION sales.check_crm_stage_book_claim();
        DROP FUNCTION sales.check_crm_stage_assignment();
        DROP FUNCTION sales.protect_crm_stage_scope();
        DROP FUNCTION sales.require_crm_stage_scope();
        DROP FUNCTION sales.guard_crm_stage_definition();
    """)
