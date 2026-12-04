"""Preserve all source contacts linked to each imported Bitrix card."""

import sqlalchemy as sa
from alembic import op

revision = "0398"
down_revision = "0397"
branch_labels = None
depends_on = None


TABLE = "bitrix_card_contact_link"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("deal_id", sa.Integer(), nullable=True),
        sa.Column("lead_id", sa.Integer(), nullable=True),
        sa.Column("crm_contact_id", sa.Integer(), nullable=False),
        sa.Column("source_contact_id", sa.String(length=20), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("is_primary", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.CheckConstraint(
            "(deal_id IS NOT NULL AND lead_id IS NULL) OR "
            "(deal_id IS NULL AND lead_id IS NOT NULL)",
            name=op.f("ck_bitrix_card_contact_link_target"),
        ),
        sa.CheckConstraint("position >= 0", name=op.f("ck_bitrix_card_contact_link_position_nonnegative")),
        sa.CheckConstraint(
            "source_contact_id ~ '^[1-9][0-9]{0,19}$'",
            name=op.f("ck_bitrix_card_contact_link_source_contact_id_canonical_postgresql"),
        ),
        sa.UniqueConstraint(
            "deal_id", "source_contact_id", name="uq_bitrix_card_contact_link_deal_source_id",
        ),
        sa.UniqueConstraint(
            "lead_id", "source_contact_id", name="uq_bitrix_card_contact_link_lead_source_id",
        ),
        sa.UniqueConstraint(
            "deal_id", "crm_contact_id", name="uq_bitrix_card_contact_link_deal_contact_id",
        ),
        sa.UniqueConstraint(
            "lead_id", "crm_contact_id", name="uq_bitrix_card_contact_link_lead_contact_id",
        ),
        sa.UniqueConstraint(
            "deal_id", "position", name="uq_bitrix_card_contact_link_deal_position",
        ),
        sa.UniqueConstraint(
            "lead_id", "position", name="uq_bitrix_card_contact_link_lead_position",
        ),
        sa.ForeignKeyConstraint(
            ["deal_id"], ["sales.deal.id"],
            name=op.f("fk_bitrix_card_contact_link_deal_id_deal"), ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["lead_id"], ["leads.lead.id"],
            name=op.f("fk_bitrix_card_contact_link_lead_id_lead"), ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["crm_contact_id"], ["sales.crm_client_contact.id"],
            name=op.f("fk_bitrix_card_contact_link_crm_contact_id_crm_client_contact"),
            ondelete="RESTRICT",
        ),
        schema="public",
    )
    op.create_index(
        "uq_bitrix_card_contact_link_deal_primary", TABLE, ["deal_id"], unique=True, schema="public",
        postgresql_where=sa.text("deal_id IS NOT NULL AND is_primary"),
        sqlite_where=sa.text("deal_id IS NOT NULL AND is_primary"),
    )
    op.create_index(
        "uq_bitrix_card_contact_link_lead_primary", TABLE, ["lead_id"], unique=True, schema="public",
        postgresql_where=sa.text("lead_id IS NOT NULL AND is_primary"),
        sqlite_where=sa.text("lead_id IS NOT NULL AND is_primary"),
    )
    op.create_index("ix_bitrix_card_contact_contact_id", TABLE, ["crm_contact_id"], schema="public")


def downgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        connection.exec_driver_sql(
            "LOCK TABLE public.bitrix_card_contact_link IN ACCESS EXCLUSIVE MODE"
        )
    if connection.exec_driver_sql(
        "SELECT EXISTS (SELECT 1 FROM public.bitrix_card_contact_link)"
    ).scalar_one():
        raise RuntimeError("Cannot downgrade while Bitrix card contact links are populated")
    op.drop_table(TABLE, schema="public")
