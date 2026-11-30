"""Keep private, immutable document branding revisions by seller organization."""

import sqlalchemy as sa
from alembic import op

revision = "0285"
down_revision = "0284"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "document_branding_revision",
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), primary_key=True),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("settings", sa.JSON(), nullable=False),
        sa.Column("changes", sa.JSON(), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("app_user.id"), nullable=False),
        sa.Column("restored_from", sa.Integer()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("revision > 0", name="document_branding_revision_positive"),
        sa.CheckConstraint("restored_from < revision", name="document_branding_restore_prior"),
        sa.ForeignKeyConstraint(
            ["organization_id", "restored_from"], ["sales.document_branding_revision.organization_id",
                                                    "sales.document_branding_revision.revision"],
            name="document_branding_restore_scope",
        ),
        schema="sales",
    )
    if op.get_context().dialect.name == "postgresql":
        op.execute("""
            CREATE FUNCTION sales.reject_document_branding_mutation() RETURNS trigger
            LANGUAGE plpgsql AS $$ BEGIN
              RAISE EXCEPTION 'Document branding versions are immutable' USING ERRCODE = '23514';
            END $$;
            CREATE TRIGGER immutable_document_branding
            BEFORE UPDATE OR DELETE ON sales.document_branding_revision
            FOR EACH ROW EXECUTE FUNCTION sales.reject_document_branding_mutation();
            CREATE TRIGGER no_truncate_document_branding
            BEFORE TRUNCATE ON sales.document_branding_revision
            FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_document_branding_mutation();
        """)


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one().lower() != "read committed":
            raise RuntimeError("Document branding downgrade requires READ COMMITTED")
        connection.exec_driver_sql("LOCK TABLE sales.document_branding_revision IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT 1 FROM sales.document_branding_revision LIMIT 1").first():
        raise RuntimeError("Document branding history must be preserved")
    op.drop_table("document_branding_revision", schema="sales")
    if connection.dialect.name == "postgresql":
        op.execute("DROP FUNCTION sales.reject_document_branding_mutation()")
