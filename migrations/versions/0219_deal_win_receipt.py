"""Add an immutable receipt for opt-in Sales win commands."""

import sqlalchemy as sa
from alembic import op

revision = "0219"
down_revision = "0218"
branch_labels = None
depends_on = None


WIN_RECEIPT_GUARD_SQL = """CREATE FUNCTION sales.reject_deal_win_receipt_mutation() RETURNS trigger
    LANGUAGE plpgsql AS $$ BEGIN
      RAISE EXCEPTION 'Win receipt is immutable' USING ERRCODE = '23514';
    END $$"""

WIN_RECEIPT_UPDATE_SQL = """CREATE TRIGGER immutable_deal_win_receipt BEFORE UPDATE OR DELETE
    ON sales.deal_win_receipt FOR EACH ROW EXECUTE FUNCTION sales.reject_deal_win_receipt_mutation()"""

WIN_RECEIPT_TRUNCATE_SQL = """CREATE TRIGGER no_truncate_deal_win_receipt BEFORE TRUNCATE
    ON sales.deal_win_receipt FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_deal_win_receipt_mutation()"""


def upgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect not in {"postgresql", "sqlite"}:
        raise RuntimeError("Win receipt migration requires PostgreSQL or isolated SQLite")
    op.create_table(
        "deal_win_receipt",
        sa.Column("request_key", sa.String(length=36), primary_key=True),
        sa.Column("deal_id", sa.Integer(), sa.ForeignKey("sales.deal.id"), nullable=False),
        sa.Column("actor_subject", sa.String(length=64), nullable=False),
        sa.Column("command_hash", sa.String(length=64), nullable=False),
        sa.Column("command", sa.JSON(), nullable=False),
        sa.Column("from_funnel", sa.String(length=32), nullable=False),
        sa.Column("from_stage", sa.String(length=32), nullable=False),
        sa.Column("to_stage", sa.String(length=32), nullable=False),
        sa.Column("closed_date", sa.String(length=10), nullable=False),
        sa.Column("stage_event_id", sa.Integer(), sa.ForeignKey("sales.deal_stage_event.id"),
                  nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        schema="sales",
    )
    if dialect == "postgresql":
        for statement in (WIN_RECEIPT_GUARD_SQL, WIN_RECEIPT_UPDATE_SQL, WIN_RECEIPT_TRUNCATE_SQL):
            op.execute(statement)


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect == "postgresql":
        isolation = bind.exec_driver_sql("SHOW transaction_isolation").scalar_one()
        if not isinstance(isolation, str) or isolation.lower() != "read committed":
            raise RuntimeError("Win receipt downgrade requires READ COMMITTED")
        bind.exec_driver_sql("LOCK TABLE sales.deal_win_receipt IN ACCESS EXCLUSIVE MODE")
    elif dialect != "sqlite":
        raise RuntimeError("Win receipt downgrade requires PostgreSQL or isolated SQLite")
    receipt = sa.table("deal_win_receipt", sa.column("request_key"), schema="sales")
    if bind.execute(sa.select(sa.literal(1)).select_from(receipt).limit(1)).first() is not None:
        raise RuntimeError("Cannot downgrade while durable win receipts exist")
    op.drop_table("deal_win_receipt", schema="sales")
    if dialect == "postgresql":
        op.execute("DROP FUNCTION sales.reject_deal_win_receipt_mutation()")
