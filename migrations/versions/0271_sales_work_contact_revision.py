"""Track semantic mutations that can invalidate undoing a sales contact."""

import sqlalchemy as sa
from alembic import op

revision = "0271"
down_revision = "0270"
branch_labels = None
depends_on = None

DIRECT_SOURCES = ("deal_item", "deal_document", "deal_task_crm_link")
STEP_PROJECTIONS = ("deal_meeting_step", "deal_next_step_binding")


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "work_contact_revision",
        sa.Column("deal_id", sa.Integer, sa.ForeignKey("sales.deal.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("revision", sa.BigInteger, nullable=False),
        sa.CheckConstraint("revision > 0", name="work_contact_revision_positive"),
        schema="sales",
    )
    op.execute("""
        CREATE FUNCTION sales.advance_work_contact_revision() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        DECLARE
            before_row jsonb;
            after_row jsonb;
            affected integer[];
        BEGIN
            -- Derived updates from other triggers already have a source mutation.
            -- V4 receipt insertion publishes its new task binding after its proof is built.
            IF TG_NARGS = 2 AND pg_trigger_depth() > 1 THEN RETURN NULL; END IF;
            IF TG_OP <> 'INSERT' THEN before_row := to_jsonb(OLD); END IF;
            IF TG_OP <> 'DELETE' THEN after_row := to_jsonb(NEW); END IF;
            IF before_row IS NOT DISTINCT FROM after_row THEN RETURN NULL; END IF;

            IF TG_ARGV[0] = 'document_id' THEN
                SELECT array_agg(d.deal_id) INTO affected
                  FROM sales.deal_document d WHERE d.id IN (
                    (before_row->>'document_id')::integer, (after_row->>'document_id')::integer
                  );
            ELSIF TG_ARGV[0] = 'task' THEN
                SELECT array_agg(link.deal_id) INTO affected
                  FROM sales.deal_task_crm_link link WHERE link.task_id IN (
                    (before_row->>'id')::integer, (after_row->>'id')::integer
                  );
                affected := affected || ARRAY[(before_row->>'deal_id')::integer, (after_row->>'deal_id')::integer];
            ELSE
                affected := ARRAY[(before_row->>TG_ARGV[0])::integer, (after_row->>TG_ARGV[0])::integer];
            END IF;
            INSERT INTO sales.work_contact_revision AS current (deal_id, revision)
                SELECT d.id, 1 FROM sales.deal d WHERE d.id = ANY (affected) ORDER BY d.id
            ON CONFLICT (deal_id) DO UPDATE SET revision = current.revision + 1;
            RETURN NULL;
        END
        $$
    """)
    op.execute("""
        CREATE TRIGGER sales_work_contact_revision AFTER UPDATE ON sales.deal
        FOR EACH ROW EXECUTE FUNCTION sales.advance_work_contact_revision('id')
    """)
    for table in DIRECT_SOURCES:
        op.execute(f"""
            CREATE TRIGGER sales_work_contact_revision AFTER INSERT OR UPDATE OR DELETE ON sales.{table}
            FOR EACH ROW EXECUTE FUNCTION sales.advance_work_contact_revision('deal_id')
        """)
    for table in STEP_PROJECTIONS:
        op.execute(f"""
            CREATE TRIGGER sales_work_contact_revision AFTER INSERT OR UPDATE OR DELETE ON sales.{table}
            FOR EACH ROW EXECUTE FUNCTION sales.advance_work_contact_revision('deal_id', 'projection')
        """)
    op.execute("""
        CREATE TRIGGER sales_work_contact_revision AFTER INSERT OR UPDATE OR DELETE ON sales.deal_task
        FOR EACH ROW EXECUTE FUNCTION sales.advance_work_contact_revision('task')
    """)
    op.execute("""
        CREATE TRIGGER sales_work_contact_revision AFTER INSERT OR UPDATE OR DELETE ON sales.invoice_settlement
        FOR EACH ROW EXECUTE FUNCTION sales.advance_work_contact_revision('document_id')
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    sources = ("deal", "deal_task", *DIRECT_SOURCES, *STEP_PROJECTIONS, "invoice_settlement")
    connection = op.get_bind()
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Work contact revisions require a READ COMMITTED downgrade guard")
    connection.exec_driver_sql("LOCK TABLE " + ", ".join(f"sales.{name}" for name in (
        *sources, "work_contact_revision",
    )) + " IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT 1 FROM sales.work_contact_revision LIMIT 1").first():
        raise RuntimeError("Work contact revision history must be preserved; refusing downgrade")
    for table in reversed(sources):
        op.execute(f"DROP TRIGGER sales_work_contact_revision ON sales.{table}")
    op.execute("DROP FUNCTION sales.advance_work_contact_revision()")
    op.drop_table("work_contact_revision", schema="sales")
