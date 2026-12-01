"""Add immutable native per-SKU gross price versions; no publication endpoint."""

import sqlalchemy as sa
from alembic import op

revision = "0205"
down_revision = "0204"
branch_labels = None
depends_on = None

# Exact Python 3.12 str.strip() edge set, repeated in the ORM mapping for
# private SQLite tests. SQL TRIM with this character argument is portable to
# PostgreSQL and SQLite; whitespace within a nonempty value is permitted.
_PYTHON_STRIP_CHARS = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
_STRIP_SQL = "'" + _PYTHON_STRIP_CHARS + "'"


def upgrade():
    op.create_table(
        "catalog_price_version",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False),
        sa.Column("sku_id", sa.Integer(), sa.ForeignKey("sku.id"), nullable=False),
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
        sa.Column("content_digest", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("organization_id", "request_key", name="uq_catalog_price_org_request_key"),
        sa.UniqueConstraint("organization_id", "sku_id", "currency", "revision",
                            name="uq_catalog_price_scope_revision"),
        sa.CheckConstraint("id > 0", name="catalog_price_id_positive"),
        sa.CheckConstraint("revision > 0", name="catalog_price_revision_positive"),
        sa.CheckConstraint("state IN ('active', 'withdrawn')", name="catalog_price_state"),
        sa.CheckConstraint(
            "(state = 'active' AND gross_unit IS NOT NULL AND gross_unit > 0 "
            "AND gross_unit < 1000000000000 AND vat_rate IS NOT NULL "
            "AND vat_rate >= 0 AND vat_rate <= 100 AND vat_basis IS NOT NULL) "
            "OR (state = 'withdrawn' AND gross_unit IS NULL AND vat_rate IS NULL "
            "AND vat_basis IS NULL)",
            name="catalog_price_state_fields",
        ),
        sa.CheckConstraint("currency = upper(currency) AND length(currency) = 3",
                           name="catalog_price_currency_code"),
        sa.CheckConstraint(f"vat_basis IS NULL OR (vat_basis = trim(vat_basis, {_STRIP_SQL}) "
                           "AND length(vat_basis) > 0)",
                           name="catalog_price_vat_basis_text"),
        sa.CheckConstraint(f"source_evidence = trim(source_evidence, {_STRIP_SQL}) "
                           "AND length(source_evidence) > 0",
                           name="catalog_price_source_evidence_text"),
        sa.CheckConstraint(f"actor = trim(actor, {_STRIP_SQL}) AND length(actor) > 0",
                           name="catalog_price_actor_text"),
        sa.CheckConstraint(f"request_key = trim(request_key, {_STRIP_SQL}) AND length(request_key) > 0",
                           name="catalog_price_request_key_text"),
        sa.CheckConstraint("request_digest ~ '^[0-9a-f]{64}$'",
                           name="catalog_price_request_digest_hex"),
        sa.CheckConstraint("content_digest ~ '^[0-9a-f]{64}$'",
                           name="catalog_price_content_digest_hex"),
        schema="sales",
    )
    op.execute("""
        CREATE FUNCTION sales.reject_catalog_price_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            RAISE EXCEPTION 'Catalog price version is immutable' USING ERRCODE = '23514';
        END $$
    """)
    op.execute("""
        CREATE TRIGGER immutable_catalog_price_version
        BEFORE UPDATE OR DELETE ON sales.catalog_price_version
        FOR EACH ROW EXECUTE FUNCTION sales.reject_catalog_price_mutation()
    """)
    op.execute("""
        CREATE TRIGGER no_truncate_catalog_price_version
        BEFORE TRUNCATE ON sales.catalog_price_version
        FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_catalog_price_mutation()
    """)


def downgrade():
    # Hold the lock through the count and drop, so a publisher cannot insert
    # between the emptiness check and table removal.
    connection = op.get_bind()
    connection.execute(sa.text("LOCK TABLE sales.catalog_price_version IN ACCESS EXCLUSIVE MODE"))
    if connection.execute(sa.text("SELECT count(*) FROM sales.catalog_price_version")).scalar_one():
        raise RuntimeError("Published catalog prices must be preserved; refusing downgrade")
    op.drop_table("catalog_price_version", schema="sales")
    op.execute("DROP FUNCTION sales.reject_catalog_price_mutation()")
