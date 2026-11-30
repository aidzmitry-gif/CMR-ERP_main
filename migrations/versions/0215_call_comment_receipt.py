"""Strict call-note receipts and server revision; existing note text is untouched."""
import sqlalchemy as sa
from alembic import op

revision = "0215"
down_revision = "0214"
branch_labels = None
depends_on = None


CALL_COMMENT_REVISION_SQL = "CREATE FUNCTION sales.bump_call_comment_revision() RETURNS trigger\n    LANGUAGE plpgsql AS $$ BEGIN\n      IF TG_OP = 'INSERT' THEN\n        IF NEW.comment_revision IS DISTINCT FROM 0 THEN\n          RAISE EXCEPTION 'Call comment revision is server managed' USING ERRCODE = '23514';\n        END IF;\n      ELSE\n        IF NEW.comment_revision IS DISTINCT FROM OLD.comment_revision THEN\n          RAISE EXCEPTION 'Call comment revision is server managed' USING ERRCODE = '23514';\n        END IF;\n        IF NEW.comment IS DISTINCT FROM OLD.comment THEN\n          NEW.comment_revision := OLD.comment_revision + 1;\n        END IF;\n      END IF;\n      RETURN NEW;\n    END $$"

CALL_COMMENT_REVISION_TRIGGER_SQL = 'CREATE TRIGGER server_call_comment_revision BEFORE INSERT OR UPDATE\n    ON sales.call_log FOR EACH ROW EXECUTE FUNCTION sales.bump_call_comment_revision()'

CALL_COMMENT_RECEIPT_GUARD_SQL = "CREATE FUNCTION sales.reject_call_comment_receipt_mutation() RETURNS trigger\n    LANGUAGE plpgsql AS $$ BEGIN\n      RAISE EXCEPTION 'Call comment receipt is immutable' USING ERRCODE = '23514';\n    END $$"

CALL_COMMENT_RECEIPT_UPDATE_SQL = 'CREATE TRIGGER immutable_call_comment_receipt BEFORE UPDATE OR DELETE\n    ON sales.call_comment_receipt FOR EACH ROW EXECUTE FUNCTION sales.reject_call_comment_receipt_mutation()'

CALL_COMMENT_RECEIPT_TRUNCATE_SQL = 'CREATE TRIGGER no_truncate_call_comment_receipt BEFORE TRUNCATE\n    ON sales.call_comment_receipt FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_call_comment_receipt_mutation()'


def upgrade() -> None:
    op.add_column("call_log", sa.Column("comment_revision", sa.Integer(), nullable=False, server_default="0"), schema="sales")
    # Freeze the metadata convention's physical name, including direct Operations contexts.
    op.create_check_constraint(op.f("ck_call_log_call_comment_revision_nonnegative"), "call_log", "comment_revision >= 0", schema="sales")
    op.create_table("call_comment_receipt",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("call_log_id", sa.Integer(), sa.ForeignKey("sales.call_log.id"), nullable=False),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False),
        sa.Column("installation_revision", sa.Integer(), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("app_user.id"), nullable=False),
        sa.Column("actor", sa.String(200), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("original_request", sa.JSON(), nullable=False),
        sa.Column("before_snapshot", sa.JSON(), nullable=False),
        sa.Column("after_snapshot", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("request_key", name="uq_call_comment_request"),
        sa.CheckConstraint("id > 0 AND call_log_id > 0 AND organization_id > 0 AND actor_user_id > 0 AND installation_revision > 0", name="call_comment_ids_positive"),
        sa.CheckConstraint("actor = 'app_user:' || CAST(actor_user_id AS TEXT)", name="call_comment_actor"),
        sa.CheckConstraint("(request_key COLLATE \"C\") ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'", name="call_comment_uuid"),
        sa.CheckConstraint("(request_hash COLLATE \"C\") ~ '^[0-9a-f]{64}$'", name="call_comment_digest"),
        sa.CheckConstraint("json_typeof(original_request) = 'object' AND json_typeof(before_snapshot) = 'object' AND json_typeof(after_snapshot) = 'object'", name="call_comment_objects"),
        schema="sales")
    op.create_index("ix_sales_call_comment_receipt_call_log_id", "call_comment_receipt", ["call_log_id"], schema="sales")
    for sql in (CALL_COMMENT_REVISION_SQL, CALL_COMMENT_REVISION_TRIGGER_SQL, CALL_COMMENT_RECEIPT_GUARD_SQL,
                CALL_COMMENT_RECEIPT_UPDATE_SQL, CALL_COMMENT_RECEIPT_TRUNCATE_SQL):
        op.execute(sql)


def downgrade() -> None:
    connection = op.get_bind()
    isolation = connection.exec_driver_sql("SHOW transaction_isolation").scalar_one()
    if not isinstance(isolation, str) or isolation.lower() != "read committed":
        raise RuntimeError("Call comment downgrade requires READ COMMITTED")
    # Match writer order. Keep both locks until the transactional DDL completes.
    connection.exec_driver_sql("LOCK TABLE sales.call_log IN ACCESS EXCLUSIVE MODE")
    connection.exec_driver_sql("LOCK TABLE sales.call_comment_receipt IN ACCESS EXCLUSIVE MODE")
    if (connection.exec_driver_sql("SELECT 1 FROM sales.call_comment_receipt LIMIT 1").first() is not None
            or connection.exec_driver_sql("SELECT 1 FROM sales.call_log WHERE comment_revision <> 0 LIMIT 1").first() is not None):
        raise RuntimeError("Call comment history must be preserved; refusing downgrade")
    op.drop_table("call_comment_receipt", schema="sales")
    op.execute("DROP FUNCTION sales.reject_call_comment_receipt_mutation()")
    op.execute("DROP TRIGGER server_call_comment_revision ON sales.call_log")
    op.execute("DROP FUNCTION sales.bump_call_comment_revision()")
    op.drop_constraint(op.f("ck_call_log_call_comment_revision_nonnegative"), "call_log", schema="sales", type_="check")
    op.drop_column("call_log", "comment_revision", schema="sales")
