"""Contacts linked to an individual imported Bitrix lead or deal."""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from core.db.base import Base


class BitrixCardContactLink(Base):
    """Keep the source contact set and order for one CRM card."""

    __tablename__ = "bitrix_card_contact_link"
    __table_args__ = (
        CheckConstraint(
            "(deal_id IS NOT NULL AND lead_id IS NULL) OR "
            "(deal_id IS NULL AND lead_id IS NOT NULL)",
            name="target",
        ),
        CheckConstraint("position >= 0", name="position_nonnegative"),
        CheckConstraint(
            "source_contact_id ~ '^[1-9][0-9]{0,19}$'",
            name="source_contact_id_canonical_postgresql",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "length(source_contact_id) BETWEEN 1 AND 20 "
            "AND source_contact_id NOT GLOB '*[^0-9]*' "
            "AND source_contact_id NOT GLOB '0*'",
            name="source_contact_id_canonical_sqlite",
        ).ddl_if(dialect="sqlite"),
        UniqueConstraint(
            "deal_id", "source_contact_id", name="uq_bitrix_card_contact_link_deal_source_id",
        ),
        UniqueConstraint(
            "lead_id", "source_contact_id", name="uq_bitrix_card_contact_link_lead_source_id",
        ),
        UniqueConstraint(
            "deal_id", "crm_contact_id", name="uq_bitrix_card_contact_link_deal_contact_id",
        ),
        UniqueConstraint(
            "lead_id", "crm_contact_id", name="uq_bitrix_card_contact_link_lead_contact_id",
        ),
        UniqueConstraint(
            "deal_id", "position", name="uq_bitrix_card_contact_link_deal_position",
        ),
        UniqueConstraint(
            "lead_id", "position", name="uq_bitrix_card_contact_link_lead_position",
        ),
        Index(
            "uq_bitrix_card_contact_link_deal_primary",
            "deal_id",
            unique=True,
            postgresql_where=text("deal_id IS NOT NULL AND is_primary"),
            sqlite_where=text("deal_id IS NOT NULL AND is_primary"),
        ),
        Index(
            "uq_bitrix_card_contact_link_lead_primary",
            "lead_id",
            unique=True,
            postgresql_where=text("lead_id IS NOT NULL AND is_primary"),
            sqlite_where=text("lead_id IS NOT NULL AND is_primary"),
        ),
        Index("ix_bitrix_card_contact_contact_id", "crm_contact_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    deal_id: Mapped[int | None] = mapped_column(ForeignKey("sales.deal.id", ondelete="CASCADE"))
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("leads.lead.id", ondelete="CASCADE"))
    crm_contact_id: Mapped[int] = mapped_column(
        ForeignKey("sales.crm_client_contact.id", ondelete="RESTRICT"), nullable=False,
    )
    source_contact_id: Mapped[str] = mapped_column(String(20), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
