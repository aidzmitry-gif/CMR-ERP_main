"""Store organization-scoped supplier service cards without changing expense rows."""
import sqlalchemy as sa
from alembic import op

revision = "0312"
down_revision = "0311"
branch_labels = None
depends_on = None

PRIMARY = "procurement.period_expense_primary_rows_valid(jsonb)"
BEFORE = "'net_amount','input_vat','inventory_allocation']"
AFTER = "'net_amount','input_vat','inventory_allocation','supplier_service_id','supplier_service']"


def _primary_fields(old, new):
    op.execute(f"""
        DO $edit$
        DECLARE body text := pg_get_functiondef('{PRIMARY}'::regprocedure);
        BEGIN
            IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
                RAISE EXCEPTION 'Unexpected primary expense row fields';
            END IF;
            EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
        END $edit$;
    """)


def upgrade():
    op.create_table(
        "supplier_service",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False),
        sa.Column("supplier_id", sa.Integer(), sa.ForeignKey("procurement.supplier.id"), nullable=False),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("unit_id", sa.Integer(), sa.ForeignKey("ref_unit.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("changed_by", sa.String(200), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("organization_id", "supplier_id", "code", name="uq_supplier_service_code"),
        sa.CheckConstraint("version > 0", name="supplier_service_version_positive"),
        schema="procurement",
    )
    if op.get_context().dialect.name != "postgresql":
        return
    _primary_fields(BEFORE, AFTER)
    op.execute("""
        CREATE FUNCTION procurement.guard_expense_service_snapshot() RETURNS trigger LANGUAGE plpgsql AS $guard$
        DECLARE
            service_line jsonb;
            doc jsonb := NEW.document::jsonb;
        BEGIN
            IF jsonb_typeof(doc->'expense_lines') IS DISTINCT FROM 'array' THEN RETURN NEW; END IF;
            FOR service_line IN SELECT item FROM jsonb_array_elements(doc->'expense_lines') AS line(item)
                                WHERE item ?| ARRAY['supplier_service_id','supplier_service']
            LOOP
                IF jsonb_typeof(service_line->'supplier_service_id') IS DISTINCT FROM 'number' THEN
                    RAISE EXCEPTION 'Primary expense service snapshot requires a service ID';
                END IF;
                PERFORM 1 FROM procurement.additional_expense_document d
                JOIN procurement.supplier_service s ON s.organization_id=d.organization_id
                JOIN public.ref_unit u ON u.id=s.unit_id
                WHERE d.id=NEW.expense_id AND s.id::text=service_line->>'supplier_service_id'
                  AND s.supplier_id::text=doc->'registration'->>'supplier_id'
                  AND s.is_active AND u.is_active
                  AND service_line->'supplier_service'=jsonb_build_object(
                      'id',s.id,'code',s.code,'title',s.title,'version',s.version,
                      'unit_id',u.id,'unit_code',u.code,'unit_title',u.title)
                FOR SHARE OF s,u;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Primary expense service snapshot does not match the supplier directory';
                END IF;
            END LOOP;
            RETURN NEW;
        END $guard$;

        CREATE TRIGGER checked_expense_service_snapshot BEFORE INSERT ON procurement.additional_expense_revision
            FOR EACH ROW WHEN (NEW.document::jsonb ? 'expense_lines')
            EXECUTE FUNCTION procurement.guard_expense_service_snapshot();
    """)


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("""
            DO $isolation$ BEGIN
                IF current_setting('transaction_isolation')<>'read committed' THEN
                    RAISE EXCEPTION 'Supplier service downgrade requires READ COMMITTED';
                END IF;
            END $isolation$;
        """)
        op.execute("LOCK TABLE procurement.additional_expense_revision, procurement.supplier_service IN ACCESS EXCLUSIVE MODE")
    connection = op.get_bind()
    if connection.exec_driver_sql("SELECT 1 FROM procurement.supplier_service LIMIT 1").first():
        raise RuntimeError("Cannot downgrade with supplier service cards")
    if connection.dialect.name == "postgresql":
        if connection.exec_driver_sql("""
            SELECT 1 FROM procurement.additional_expense_revision
            WHERE document::jsonb @? '$.expense_lines[*].supplier_service_id' LIMIT 1
        """).first():
            raise RuntimeError("Cannot downgrade with supplier service expense history")
        op.execute("DROP TRIGGER checked_expense_service_snapshot ON procurement.additional_expense_revision")
        op.execute("DROP FUNCTION procurement.guard_expense_service_snapshot()")
        _primary_fields(AFTER, BEFORE)
    op.drop_table("supplier_service", schema="procurement")
