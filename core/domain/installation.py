"""Installation identity is shared by every application worker."""
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from core.db.base import Base


class PlatformInstallation(Base):
    __tablename__ = "platform_installation"
    __table_args__ = (
        CheckConstraint("id = 1", name="platform_installation_singleton"),
        CheckConstraint("revision > 0", name="platform_installation_revision"),
        CheckConstraint("organization_id > 0", name="platform_installation_organization"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer)
    # The core keeps a validated reference, without importing a module's ORM.
    organization_id: Mapped[int] = mapped_column(Integer)
    organization_unp: Mapped[str] = mapped_column(String(9))
    request_id: Mapped[str] = mapped_column(String(36))
    command_digest: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(200))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CrmWorkIntake(Base):
    """The installation where a seller took a lead, used only by personal CRM work."""

    __tablename__ = "crm_work_intake"
    __table_args__ = (
        CheckConstraint("installation_revision > 0", name="crm_work_intake_revision"),
        {"info": {"postgresql_only": True}},
    )

    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.lead.id"), primary_key=True)
    deal_id: Mapped[int | None] = mapped_column(ForeignKey("sales.deal.id"), unique=True)
    employee_id: Mapped[int] = mapped_column(ForeignKey("hr.employee.id"))
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id"))
    installation_revision: Mapped[int]


class CrmDirectDealIntake(Base):
    """The organization and author of a deal created on its CRM board."""

    __tablename__ = "crm_direct_deal_intake"
    __table_args__ = (
        CheckConstraint("installation_revision > 0", name="crm_direct_deal_intake_revision"),
        UniqueConstraint("actor_user_id", "request_key"),
        {"info": {"postgresql_only": True}},
    )

    deal_id: Mapped[int] = mapped_column(ForeignKey("sales.deal.id"), primary_key=True)
    initial_owner_id: Mapped[int] = mapped_column(ForeignKey("hr.employee.id"))
    organization_id: Mapped[int] = mapped_column(ForeignKey("accounting.organization.id"), index=True)
    installation_revision: Mapped[int]
    actor_user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"))
    request_key: Mapped[str] = mapped_column(String(36))
    request_digest: Mapped[str] = mapped_column(String(64))


class CrmRepeatOrderSource(Base):
    """The exact previous order chosen when the new deal was created."""

    __tablename__ = "crm_repeat_order_source"
    __table_args__ = (
        CheckConstraint("source_deal_id < deal_id", name="crm_repeat_order_previous_deal"),
        {"info": {"postgresql_only": True}},
    )

    deal_id: Mapped[int] = mapped_column(ForeignKey("crm_direct_deal_intake.deal_id"), primary_key=True)
    source_deal_id: Mapped[int] = mapped_column(ForeignKey("sales.deal.id"))
