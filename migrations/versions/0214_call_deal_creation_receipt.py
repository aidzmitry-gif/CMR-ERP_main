"""Immutable strict saved-call creation receipts; no existing call/deal backfill."""
import sqlalchemy as sa
from alembic import op

revision = "0214"
down_revision = "0213"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("call_deal_creation_receipt",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("call_log_id", sa.Integer(), sa.ForeignKey("sales.call_log.id"), nullable=False),
        sa.Column("deal_id", sa.Integer(), sa.ForeignKey("sales.deal.id"), nullable=False),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False),
        sa.Column("installation_revision", sa.Integer(), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("app_user.id"), nullable=False),
        sa.Column("actor", sa.String(200), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("original_request", sa.JSON(), nullable=False),
        sa.Column("original_call", sa.JSON(), nullable=False),
        sa.Column("original_result", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("call_log_id", name="uq_call_creation_call"),
        sa.UniqueConstraint("request_key", name="uq_call_creation_request"),
        sa.UniqueConstraint("deal_id", name="uq_call_creation_deal"),
        sa.CheckConstraint("installation_revision > 0", name="call_creation_installation_positive"),
        sa.CheckConstraint("id > 0 AND call_log_id > 0 AND deal_id > 0 AND organization_id > 0 AND actor_user_id > 0", name="call_creation_ids_positive"),
        sa.CheckConstraint("actor = 'app_user:' || actor_user_id::text", name="call_creation_actor"),
        sa.CheckConstraint("(request_key COLLATE \"C\") ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'", name="call_creation_uuid"),
        sa.CheckConstraint("(request_hash COLLATE \"C\") ~ '^[0-9a-f]{64}$'", name="call_creation_digest"),
        sa.CheckConstraint("json_typeof(original_request) = 'object' AND json_typeof(original_call) = 'object' AND json_typeof(original_result) = 'object'", name="call_creation_objects"),
        schema="sales")
    op.execute("""CREATE FUNCTION sales.reject_call_creation_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
          RAISE EXCEPTION 'Call creation receipt is immutable' USING ERRCODE = '23514';
        END $$""")
    op.execute("""CREATE TRIGGER immutable_call_creation_receipt BEFORE UPDATE OR DELETE
        ON sales.call_deal_creation_receipt FOR EACH ROW EXECUTE FUNCTION sales.reject_call_creation_mutation()""")
    op.execute("""CREATE TRIGGER no_truncate_call_creation_receipt BEFORE TRUNCATE
        ON sales.call_deal_creation_receipt FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_call_creation_mutation()""")


def downgrade() -> None:
    connection = op.get_bind()
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if not isinstance(isolation, str) or isolation.lower() != "read committed":
        raise RuntimeError("Call creation downgrade requires READ COMMITTED")
    connection.exec_driver_sql("LOCK TABLE sales.call_deal_creation_receipt IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("SELECT 1 FROM sales.call_deal_creation_receipt LIMIT 1").first() is not None:
        raise RuntimeError("Call creation history must be preserved; refusing downgrade")
    op.drop_table("call_deal_creation_receipt", schema="sales")
    op.execute("DROP FUNCTION sales.reject_call_creation_mutation()")
