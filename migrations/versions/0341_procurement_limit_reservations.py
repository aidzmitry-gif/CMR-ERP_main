"""Keep a versioned reservation and exception receipt for an owned purchase request."""

import sqlalchemy as sa
from alembic import op

revision = "0341"
down_revision = "0340"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.create_table(
        "procurement_limit_reservation",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("accounting.organization.id"), nullable=False),
        sa.Column("ownership_id", sa.Integer(), sa.ForeignKey("procurement.purchase_ownership.id"), nullable=False),
        sa.Column("article_id", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("command_hash", sa.String(64), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("cash_on", sa.Date(), nullable=False),
        sa.Column("actor", sa.String(200), nullable=False),
        sa.Column("receipt", sa.JSON(), nullable=False),
        sa.UniqueConstraint("organization_id", "request_key"),
        sa.UniqueConstraint("ownership_id", "revision"),
        sa.ForeignKeyConstraint(["organization_id", "article_id"], ["accounting.expense_article.organization_id", "accounting.expense_article.id"]),
        sa.CheckConstraint("revision > 0 AND amount > 0 AND state IN ('held','released')", name="procurement_limit_facts"),
        schema="accounting",
    )
    op.execute("""
        CREATE FUNCTION accounting.guard_procurement_limit_reservation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP <> 'INSERT' THEN
            RAISE EXCEPTION 'Procurement limit receipts are immutable';
          END IF;
          IF NOT EXISTS (SELECT FROM procurement.purchase_ownership
                         WHERE id=NEW.ownership_id AND organization_id=NEW.organization_id AND kind='request') THEN
            RAISE EXCEPTION 'Procurement reservation requires an owned request';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER guard_procurement_limit_reservation BEFORE INSERT OR UPDATE OR DELETE
          ON accounting.procurement_limit_reservation FOR EACH ROW
          EXECUTE FUNCTION accounting.guard_procurement_limit_reservation();
        CREATE TRIGGER guard_procurement_limit_truncate BEFORE TRUNCATE
          ON accounting.procurement_limit_reservation FOR EACH STATEMENT
          EXECUTE FUNCTION accounting.guard_procurement_limit_reservation();
    """)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.exec_driver_sql("LOCK TABLE accounting.procurement_limit_reservation IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM accounting.procurement_limit_reservation)").scalar_one():
        raise RuntimeError("Cannot remove recorded procurement limit decisions")
    op.drop_table("procurement_limit_reservation", schema="accounting")
    op.execute("DROP FUNCTION accounting.guard_procurement_limit_reservation()")
