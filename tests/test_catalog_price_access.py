"""Private SQLite checks for organization-scoped catalog price publishing."""

from datetime import date, datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core.db.base import Base
from core.domain.installation import PlatformInstallation
from core.domain.models import AuditLog, IdentityInvitationRequest, Sku, User
from core.domain.reference import Currency, NomenclatureCategory
from core.services.auth import CurrentUser
from modules.accounting.models import Organization
from modules.sales.catalog_price_access import (
    CatalogPriceAuthorizationError,
    publish_price_as_user,
)
from modules.sales.catalog_price_models import CatalogPriceAccessGrant, CatalogPriceVersionRow
from modules.sales.catalog_price_store import PricePublicationCommand

TABLES = [
    Organization.__table__, Currency.__table__, NomenclatureCategory.__table__, Sku.__table__,
    PlatformInstallation.__table__, User.__table__, IdentityInvitationRequest.__table__,
    AuditLog.__table__, CatalogPriceAccessGrant.__table__, CatalogPriceVersionRow.__table__,
]


def command(**changes):
    fields = dict(
        organization_id=1, sku_id=10, currency="BYN", expected_revision=0,
        expected_installation_revision=1, effective_from=date(2026, 9, 1),
        state="active", gross_unit="100.00", vat_rate="20.00",
        vat_basis="Synthetic VAT", source_evidence="Synthetic approved source",
        request_key="access-1",
    )
    return PricePublicationCommand(**(fields | changes))


def user_row(
    user_id=1, *, username="director", role="director", subject="sub-director",
    status="active", deal_visibility="all", employee_id=None,
    expected_department=None, expected_role=None,
):
    return User(
        id=user_id, username=username, full_name=f"Synthetic {username}", role=role,
        keycloak_user_id=subject, status=status, deal_visibility=deal_visibility,
        employee_id=employee_id, expected_department=expected_department,
        expected_role=expected_role,
    )


def principal(row, *, roles=None, subject=True, issued_at=None):
    return CurrentUser(
        row.username, roles or [row.role],
        keycloak_user_id=row.keycloak_user_id if subject else None,
        issued_at=issued_at,
    )


def grant(user_id, authority="director", *, organization_id=1, active=True):
    return CatalogPriceAccessGrant(
        organization_id=organization_id, user_id=user_id,
        authority=authority, is_active=active,
    )


async def price_count(session):
    return await session.scalar(select(func.count()).select_from(CatalogPriceVersionRow))


@pytest_asyncio.fixture
async def private_db(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'catalog-price-access.sqlite3').as_posix()}",
        execution_options={"schema_translate_map": {"accounting": None, "sales": None}},
    )
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=TABLES))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all([
            Organization(id=1, name="Synthetic org 1", unp="999999991"),
            Organization(id=2, name="Synthetic org 2", unp="999999992"),
            Sku(id=10, code="SYN-10", title="Synthetic SKU", unit="шт", is_active=True),
            Currency(code="BYN", title="Synthetic BYN", is_active=True),
            PlatformInstallation(
                id=1, revision=1, organization_id=1, organization_unp="999999991",
                request_id="synthetic-installation", command_digest="0" * 64, actor="fixture",
            ),
        ])
        await session.commit()
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_director_with_org_director_grant_can_publish(private_db):
    async with private_db() as session:
        row = user_row(subject=None)
        session.add_all([row, grant(row.id)])
        await session.flush()
        result = await publish_price_as_user(
            session, command(), principal(row, subject=False), auth_mode="dev",
        )
        assert result.actor == f"app_user:{row.id}"
        await session.commit()
        assert await price_count(session) == 1


@pytest.mark.asyncio
async def test_assigned_sales_responsible_can_publish_own_crm_restricted_scope(private_db):
    async with private_db() as session:
        row = user_row(
            username="seller", role="sales", subject="sub-seller", deal_visibility="own",
            expected_department="Продажи", expected_role="sales",
        )
        session.add_all([row, grant(row.id, "price_responsible")])
        await session.flush()
        result = await publish_price_as_user(
            session, command(), principal(row), auth_mode="oidc",
        )
        assert result.actor == f"app_user:{row.id}"


@pytest.mark.asyncio
async def test_grant_for_another_organization_does_not_authorize(private_db):
    async with private_db() as session:
        row = user_row()
        session.add_all([row, grant(row.id, organization_id=2)])
        await session.flush()
        with pytest.raises(CatalogPriceAuthorizationError):
            await publish_price_as_user(session, command(), principal(row), auth_mode="oidc")
        assert await price_count(session) == 0


@pytest.mark.asyncio
async def test_missing_or_revoked_grant_is_denied(private_db):
    async with private_db() as session:
        missing = user_row(user_id=1, username="missing", subject="sub-missing")
        revoked = user_row(user_id=2, username="revoked", subject="sub-revoked")
        session.add_all([missing, revoked, grant(revoked.id, active=False)])
        await session.flush()
        for row in (missing, revoked):
            with pytest.raises(CatalogPriceAuthorizationError):
                await publish_price_as_user(session, command(), principal(row), auth_mode="oidc")
        assert await price_count(session) == 0


@pytest.mark.asyncio
async def test_unlinked_super_user_is_denied(private_db):
    async with private_db() as session:
        user = CurrentUser("unlinked", ["admin"], keycloak_user_id="unlinked-sub")
        with pytest.raises(CatalogPriceAuthorizationError, match="persisted user"):
            await publish_price_as_user(session, command(), user, auth_mode="oidc")


@pytest.mark.asyncio
async def test_blocked_user_is_denied(private_db):
    async with private_db() as session:
        row = user_row(status="blocked")
        session.add_all([row, grant(row.id)])
        await session.flush()
        with pytest.raises(CatalogPriceAuthorizationError):
            await publish_price_as_user(session, command(), principal(row), auth_mode="oidc")


@pytest.mark.asyncio
async def test_onboarding_user_is_denied(private_db):
    async with private_db() as session:
        row = user_row(role="onboarding", status="onboarding")
        session.add_all([row, grant(row.id)])
        await session.flush()
        with pytest.raises(CatalogPriceAuthorizationError):
            await publish_price_as_user(session, command(), principal(row), auth_mode="oidc")


@pytest.mark.asyncio
async def test_stale_local_role_not_present_in_token_is_denied(private_db):
    async with private_db() as session:
        row = user_row(role="sales")
        session.add_all([row, grant(row.id)])
        await session.flush()
        with pytest.raises(CatalogPriceAuthorizationError):
            await publish_price_as_user(
                session, command(), principal(row, roles=["director"]), auth_mode="oidc",
            )
        fresh_sales = user_row(
            user_id=2, username="fresh-sales", role="sales", subject="sub-fresh-sales",
        )
        session.add_all([fresh_sales, grant(fresh_sales.id)])
        await session.flush()
        with pytest.raises(
            CatalogPriceAuthorizationError, match="Current director role is required",
        ):
            await publish_price_as_user(
                session, command(), principal(fresh_sales), auth_mode="oidc",
            )


@pytest.mark.asyncio
async def test_stale_oidc_issued_at_is_denied(private_db):
    async with private_db() as session:
        row = user_row(employee_id=71)
        session.add_all([
            row, grant(row.id),
            AuditLog(
                ts=datetime(2026, 1, 2), actor="synthetic", action="identity.user.crm_access_requested",
                entity_ref="employee:71", detail={},
            ),
        ])
        await session.flush()
        with pytest.raises(CatalogPriceAuthorizationError):
            await publish_price_as_user(
                session, command(),
                principal(row, issued_at=int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())),
                auth_mode="oidc",
            )


@pytest.mark.asyncio
async def test_explicit_auth_mode_never_falls_back_between_subject_and_username(private_db):
    async with private_db() as session:
        row = user_row()
        session.add_all([row, grant(row.id)])
        await session.flush()
        with pytest.raises(CatalogPriceAuthorizationError, match="Keycloak subject"):
            await publish_price_as_user(
                session, command(), principal(row, subject=False), auth_mode="oidc",
            )
        with pytest.raises(CatalogPriceAuthorizationError, match="named dev identity"):
            await publish_price_as_user(session, command(), principal(row), auth_mode="dev")


@pytest.mark.asyncio
async def test_user_and_grant_are_refreshed_after_org_lock(private_db):
    async with private_db() as session:
        row = user_row()
        permission = grant(row.id)
        session.add_all([row, permission])
        await session.flush()
        user_id, grant_id = row.id, permission.id
        cached_user = await session.get(User, user_id)
        cached_grant = await session.scalar(select(CatalogPriceAccessGrant))
        assert cached_user is not None and cached_user.status == "active"
        assert cached_grant is not None and cached_grant.is_active
        await session.commit()
        async with private_db() as writer:
            await writer.execute(update(User).where(User.id == user_id).values(status="blocked"))
            await writer.execute(
                update(CatalogPriceAccessGrant).where(CatalogPriceAccessGrant.id == grant_id)
                .values(is_active=False)
            )
            await writer.commit()
        assert cached_user.status == "active" and cached_grant.is_active
        with pytest.raises(CatalogPriceAuthorizationError):
            await publish_price_as_user(session, command(), principal(row), auth_mode="oidc")
        assert cached_user.status == "blocked" and cached_grant.is_active
        await session.commit()
        async with private_db() as writer:
            await writer.execute(update(User).where(User.id == user_id).values(status="active"))
            await writer.commit()
        with pytest.raises(CatalogPriceAuthorizationError):
            await publish_price_as_user(session, command(), principal(row), auth_mode="oidc")
        assert cached_user.status == "active" and not cached_grant.is_active


@pytest.mark.asyncio
async def test_authorized_exact_replay_keeps_server_actor_and_revoke_blocks_replay(private_db):
    async with private_db() as session:
        row = user_row()
        permission = grant(row.id)
        session.add_all([row, permission])
        await session.commit()
        first = await publish_price_as_user(session, command(), principal(row), auth_mode="oidc")
        await session.commit()
        replay = await publish_price_as_user(session, command(), principal(row), auth_mode="oidc")
        assert replay == first and replay.actor == f"app_user:{row.id}"
        await session.commit()
        permission = await session.scalar(select(CatalogPriceAccessGrant).where(
            CatalogPriceAccessGrant.organization_id == 1,
            CatalogPriceAccessGrant.user_id == row.id,
        ))
        assert permission is not None
        permission.is_active = False
        await session.commit()
        with pytest.raises(CatalogPriceAuthorizationError):
            await publish_price_as_user(session, command(), principal(row), auth_mode="oidc")
        assert await price_count(session) == 1


@pytest.mark.asyncio
async def test_missing_grant_cannot_replay_an_existing_request(private_db):
    async with private_db() as session:
        publisher = user_row(user_id=1, username="publisher", subject="sub-publisher")
        no_grant = user_row(user_id=2, username="other", role="sales", subject="sub-other")
        session.add_all([publisher, grant(publisher.id), no_grant])
        await session.commit()
        first = await publish_price_as_user(
            session, command(), principal(publisher), auth_mode="oidc",
        )
        await session.commit()
        with pytest.raises(CatalogPriceAuthorizationError):
            await publish_price_as_user(
                session, command(), principal(no_grant), auth_mode="oidc",
            )
        assert await price_count(session) == 1 and first.actor == f"app_user:{publisher.id}"


@pytest.mark.asyncio
async def test_caller_rollback_removes_uncommitted_publication(private_db):
    async with private_db() as session:
        row = user_row()
        session.add_all([row, grant(row.id)])
        await session.commit()
        result = await publish_price_as_user(session, command(), principal(row), auth_mode="oidc")
        assert result.actor == f"app_user:{row.id}" and await price_count(session) == 1
        await session.rollback()
        assert await price_count(session) == 0
