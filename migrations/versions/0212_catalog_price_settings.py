"""Add append-only organization catalog currency settings; no defaults or backfill."""

import sqlalchemy as sa
from alembic import op

revision = "0212"
down_revision = "0211"
branch_labels = None
depends_on = None

_PYTHON_STRIP_CHARS = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
_STRIP_SQL = "'" + _PYTHON_STRIP_CHARS + "'"


def upgrade() -> None:
    op.create_table(
        "catalog_price_settings_version",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), sa.ForeignKey("ref_currency.code"), nullable=True),
        sa.Column("request_key", sa.String(160), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("actor", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("organization_id", "revision", name="uq_catalog_price_settings_org_revision"),
        sa.UniqueConstraint("organization_id", "request_key", name="uq_catalog_price_settings_org_request"),
        sa.CheckConstraint("id > 0", name="id_positive"),
        sa.CheckConstraint("organization_id > 0", name="organization_positive"),
        sa.CheckConstraint("revision > 0", name="revision_positive"),
        sa.CheckConstraint(
            "currency IS NULL OR (length(currency) = 3 AND (currency COLLATE \"C\") ~ '^[A-Z]{3}$')",
            name="currency_ascii",
        ),
        sa.CheckConstraint(
            f"actor = trim(actor, {_STRIP_SQL}) AND length(actor) BETWEEN 1 AND 200",
            name="actor_text",
        ),
        sa.CheckConstraint(
            f"request_key = trim(request_key, {_STRIP_SQL}) AND length(request_key) BETWEEN 1 AND 160",
            name="request_key_text",
        ),
        sa.CheckConstraint(
            "length(request_digest) = 64 AND (request_digest COLLATE \"C\") ~ '^[0-9a-f]{64}$'",
            name="request_digest_hex",
        ),
        schema="sales",
    )
    op.execute("""
        CREATE FUNCTION sales.reject_catalog_price_settings_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            RAISE EXCEPTION 'Catalog price settings version is immutable' USING ERRCODE = '23514';
        END $$
    """)
    op.execute("""
        CREATE TRIGGER immutable_catalog_price_settings_version
        BEFORE UPDATE OR DELETE ON sales.catalog_price_settings_version
        FOR EACH ROW EXECUTE FUNCTION sales.reject_catalog_price_settings_mutation()
    """)
    op.execute("""
        CREATE TRIGGER no_truncate_catalog_price_settings_version
        BEFORE TRUNCATE ON sales.catalog_price_settings_version
        FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_catalog_price_settings_mutation()
    """)


def downgrade() -> None:
    connection = op.get_bind()
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if not isinstance(isolation, str) or isolation.lower() != "read committed":
        raise RuntimeError("Catalog price settings downgrade requires READ COMMITTED")
    # The count is a fresh READ COMMITTED snapshot taken after the lock. Keep
    # the lock until drop, so no version can appear after the emptiness check.
    connection.exec_driver_sql(
        "LOCK TABLE sales.catalog_price_settings_version IN ACCESS EXCLUSIVE MODE"
    )
    existing = connection.exec_driver_sql(
        "SELECT 1 FROM sales.catalog_price_settings_version LIMIT 1"
    ).first()
    if existing is not None:
        raise RuntimeError("Catalog price settings history must be preserved; refusing downgrade")
    op.drop_table("catalog_price_settings_version", schema="sales")
    op.execute("DROP FUNCTION sales.reject_catalog_price_settings_mutation()")
