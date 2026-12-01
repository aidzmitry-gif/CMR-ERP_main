"""Opt-in to the personal seller queue at authenticated linked lead intake."""

from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import select, text

from core.domain.installation import PlatformInstallation
from core.services.installation_settings import current_instance


async def work_intake_available(session):
    # Current transactional rollout uses PostgreSQL. Older schemas and
    # SQLite installations keep their previous, ownership-only behavior.
    return session.get_bind().dialect.name == "postgresql" and bool(await session.scalar(
        text("SELECT to_regclass('crm_work_intake') IS NOT NULL"),
    ))


@dataclass(frozen=True)
class DealIntakeSources:
    lead: bool = False
    direct: bool = False
    call: bool = False


async def deal_intake_sources(session) -> DealIntakeSources:
    if session.get_bind().dialect.name != "postgresql":
        return DealIntakeSources()
    row = (await session.execute(text(
        "SELECT to_regclass('crm_work_intake') IS NOT NULL, "
        "to_regclass('crm_direct_deal_intake') IS NOT NULL, "
        "to_regclass('sales.call_deal_creation_receipt') IS NOT NULL"
    ))).one()
    return DealIntakeSources(lead=row[0], direct=row[1], call=row[2])


async def current_intake_installation(session, core, user):
    if not await work_intake_available(session):
        return None
    initial = await session.get(PlatformInstallation, 1, populate_existing=True)
    gateway = getattr(core.services, "accounting", None)
    if initial is None or gateway is None:
        return None
    organization_id, revision = initial.organization_id, initial.revision
    try:
        # Grants can be revoked concurrently. Take the book's standard lock
        # before the installation lock and verify membership again under it.
        await gateway.source_member(session, organization_id, user)
        installation = await session.scalar(select(PlatformInstallation).where(
            PlatformInstallation.id == 1, PlatformInstallation.organization_id == organization_id,
            PlatformInstallation.revision == revision,
        ).with_for_update(read=True).execution_options(populate_existing=True))
        if installation is None:
            return None
        identity = await current_instance(session, user, gateway, None)
    except HTTPException:
        # Lead capture itself has always been available without access to the
        # configured seller. In that case no queue context is recorded.
        return None
    if (identity["configuration"] == "platform_settings" and identity["revision"] == installation.revision
            and identity["organization"]["id"] == installation.organization_id):
        return installation
    return None


async def active_intake_employee(session, employee_id):
    return bool(await session.scalar(text(
        "SELECT 1 FROM hr.employee WHERE id = :employee_id AND status = 'active' FOR SHARE",
    ), {"employee_id": employee_id}))
