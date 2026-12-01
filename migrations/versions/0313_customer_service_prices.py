"""Version customer-service prices independently of stock nomenclature."""
import sqlalchemy as sa
from alembic import op

revision = "0313"
down_revision = "0312"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "customer_service",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("unit_id", sa.Integer(), sa.ForeignKey("ref_unit.id"), nullable=False),
        sa.Column("actor", sa.String(200), nullable=False),
        sa.UniqueConstraint("organization_id", "code", name="uq_customer_service_code"),
        schema="sales",
    )
    op.create_table(
        "customer_service_price",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("service_id", sa.Integer(), sa.ForeignKey("sales.customer_service.id"), nullable=False),
        sa.Column("currency", sa.String(3), sa.ForeignKey("ref_currency.code"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("state", sa.String(9), nullable=False),
        sa.Column("gross_unit", sa.Numeric(14, 2), nullable=True),
        sa.Column("vat_rate", sa.Numeric(5, 2), nullable=True),
        sa.Column("vat_basis", sa.String(200), nullable=True),
        sa.Column("source_evidence", sa.String(1000), nullable=False),
        sa.Column("actor", sa.String(200), nullable=False),
        sa.Column("request_key", sa.String(160), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.UniqueConstraint("service_id", "currency", "revision", name="uq_customer_service_price_revision"),
        sa.UniqueConstraint("service_id", "request_key", name="uq_customer_service_price_request"),
        sa.CheckConstraint(
            "(state = 'active' AND gross_unit IS NOT NULL AND gross_unit > 0 AND gross_unit < 1000000000000 "
            "AND vat_rate IS NOT NULL AND vat_rate >= 0 AND vat_rate <= 100 AND vat_basis IS NOT NULL) "
            "OR (state = 'withdrawn' AND gross_unit IS NULL AND vat_rate IS NULL AND vat_basis IS NULL)",
            name="customer_service_price_terms",
        ),
        sa.CheckConstraint("revision > 0", name="customer_service_price_revision_positive"),
        schema="sales",
    )
    if op.get_context().dialect.name == "postgresql":
        for table in ("customer_service", "customer_service_price"):
            op.execute(f"""
                CREATE TRIGGER immutable_{table}
                    BEFORE UPDATE OR DELETE ON sales.{table}
                    FOR EACH ROW EXECUTE FUNCTION accounting.reject_history_mutation();
                CREATE TRIGGER no_truncate_{table}
                    BEFORE TRUNCATE ON sales.{table}
                    FOR EACH STATEMENT EXECUTE FUNCTION accounting.reject_history_mutation();
            """)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
            raise RuntimeError("Customer service downgrade requires READ COMMITTED")
        op.execute("LOCK TABLE sales.customer_service, sales.customer_service_price IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT 1 FROM sales.customer_service LIMIT 1").first():
        raise RuntimeError("Cannot downgrade with customer services or price history")
    op.drop_table("customer_service_price", schema="sales")
    op.drop_table("customer_service", schema="sales")
