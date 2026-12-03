"""HTTP contract for the private catalog-price adapter."""

from datetime import date

import pytest
from sqlalchemy import func, select, update

from core.domain.installation import PlatformInstallation
from core.domain.models import Sku, User
from core.domain.reference import Currency
from core.services.auth import CurrentUser
from modules.accounting.models import Organization
from modules.sales import catalog_price_routes
from modules.sales.catalog_price_access import (
    CatalogPriceAuthorizationError,
    authorize_catalog_price_reader,
)
from modules.sales.catalog_price_models import CatalogPriceAccessGrant, CatalogPriceVersionRow
from modules.sales.catalog_price_store import (
    PricePublicationCommand,
    publish_price,
)
from modules.sales.catalog_pricing import PriceContractError


def auth_headers(username="seller", role="sales"):
    return {"X-User": username, "X-User-Roles": role}


def publication_body(**changes):
    return {
        "sku_id": 10,
        "currency": "BYN",
        "expected_revision": 0,
        "expected_installation_revision": 1,
        "effective_from": "2026-01-01",
        "state": "active",
        "gross_unit": "100.00",
        "vat_rate": "20.00",
        "vat_basis": "Synthetic VAT",
        "source_evidence": "Synthetic approved evidence",
        "request_key": "route-pub-1",
    } | changes


def store_command(**changes):
    fields = dict(
        organization_id=1, sku_id=10, currency="BYN", expected_revision=0,
        expected_installation_revision=1, effective_from=date(2026, 1, 1),
        state="active", gross_unit="100.00", vat_rate="20.00",
        vat_basis="Synthetic VAT", source_evidence="Synthetic fixture evidence",
        request_key="fixture-price-1",
    )
    return PricePublicationCommand(**(fields | changes))


async def seed_catalog(
    session, *, username="seller", role="sales", grant=True, restricted=False,
    user_status="active", installation_org=1, installation_revision=1,
):
    session.add_all([
        Organization(id=1, name="Synthetic price organization", unp="999999991"),
        Organization(id=2, name="Synthetic second organization", unp="999999992"),
        Sku(id=10, code="SYN-PRICE-10", title="Synthetic SKU 10", unit="шт", is_active=True),
        Sku(id=11, code="SYN-PRICE-11", title="Synthetic SKU 11", unit="шт", is_active=True),
        Currency(code="BYN", title="Synthetic BYN", is_active=True),
        Currency(code="USD", title="Synthetic USD", is_active=True),
        PlatformInstallation(
            id=1, revision=installation_revision, organization_id=installation_org,
            organization_unp="999999992" if installation_org == 2 else "999999991",
            request_id="synthetic-catalog-installation", command_digest="0" * 64,
            actor="fixture",
        ),
    ])
    row = User(
        username=username, full_name=f"Synthetic {username}", role=role,
        status=user_status, deal_visibility="own" if restricted else "all",
        expected_department="Продажи" if restricted else None,
        expected_role=role if restricted else None,
    )
    session.add(row)
    await session.flush()
    if grant:
        session.add(CatalogPriceAccessGrant(
            organization_id=1, user_id=row.id, authority="price_responsible", is_active=True,
        ))
    await session.commit()
    return row.id


async def publish_fixture_version(session, **changes):
    version = await publish_price(session, store_command(**changes), actor="fixture:catalog-price")
    await session.flush()
    return version


def assert_private(response):
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
async def test_publish_new_and_exact_replay_are_200_and_return_whitelisted_server_actor(api, session):
    await seed_catalog(session, grant=True)
    path = "/sales/organizations/1/catalog-price-versions"
    first = await api.post(path, json=publication_body(), headers=auth_headers())
    replay = await api.post(path, json=publication_body(), headers=auth_headers())
    assert first.status_code == replay.status_code == 200
    assert first.json() == replay.json()
    assert first.json()["actor"] == "app_user:1"
    assert set(first.json()) == {
        "id", "organization_id", "sku_id", "currency", "revision", "effective_from",
        "state", "gross_unit", "vat_rate", "vat_basis", "source_evidence", "actor",
        "content_digest",
    }
    assert_private(first)
    assert_private(replay)
    assert await session.scalar(select(func.count()).select_from(CatalogPriceVersionRow)) == 1


@pytest.mark.asyncio
async def test_publish_body_rejects_server_owned_identity_and_extra_fields(api, session):
    await seed_catalog(session, grant=True)
    path = "/sales/organizations/1/catalog-price-versions"
    for field, value in (
        ("organization_id", 1), ("actor", "client-actor"), ("user_id", 1),
        ("revision", 1), ("request_digest", "0" * 64), ("unexpected", True),
        ("sku_id", True), ("expected_revision", 1.0),
        ("effective_from", "20260101"), ("effective_from", "2026-02-30"),
        ("gross_unit", "1.0"), ("gross_unit", "1e2"), ("vat_rate", "20.000"),
    ):
        response = await api.post(
            path, json=publication_body(**{field: value}), headers=auth_headers(),
        )
        assert response.status_code == 422
        assert_private(response)


@pytest.mark.asyncio
async def test_publish_requires_active_grant_before_exact_replay(api, session):
    user_id = await seed_catalog(session, grant=True)
    path = "/sales/organizations/1/catalog-price-versions"
    first = await api.post(path, json=publication_body(), headers=auth_headers())
    assert first.status_code == 200
    await session.execute(update(CatalogPriceAccessGrant).where(
        CatalogPriceAccessGrant.organization_id == 1,
        CatalogPriceAccessGrant.user_id == user_id,
    ).values(is_active=False))
    await session.commit()
    replay = await api.post(path, json=publication_body(), headers=auth_headers())
    foreign_organization = await api.post(
        "/sales/organizations/2/catalog-price-versions",
        json=publication_body(), headers=auth_headers(),
    )
    missing_organization = await api.post(
        "/sales/organizations/999/catalog-price-versions",
        json=publication_body(), headers=auth_headers(),
    )
    assert replay.status_code == 403
    assert foreign_organization.status_code == missing_organization.status_code == 403
    assert replay.json() == foreign_organization.json() == missing_organization.json() == {
        "detail": "Catalog price access denied",
    }
    for response in (replay, foreign_organization, missing_organization):
        assert_private(response)
    assert await session.scalar(select(func.count()).select_from(CatalogPriceVersionRow)) == 1


@pytest.mark.asyncio
async def test_authorized_replay_survives_install_switch_but_new_key_conflicts(api, session):
    await seed_catalog(session, grant=True)
    path = "/sales/organizations/1/catalog-price-versions"
    first = await api.post(path, json=publication_body(), headers=auth_headers())
    assert first.status_code == 200
    await session.execute(update(PlatformInstallation).where(
        PlatformInstallation.id == 1,
    ).values(organization_id=2, organization_unp="999999992", revision=2))
    await session.commit()
    replay = await api.post(path, json=publication_body(), headers=auth_headers())
    assert replay.status_code == 200 and replay.json() == first.json()
    new_request = await api.post(
        path, json=publication_body(request_key="new-after-install-switch"), headers=auth_headers(),
    )
    assert new_request.status_code == 409
    assert_private(replay)
    assert_private(new_request)


@pytest.mark.asyncio
async def test_publish_rolls_back_when_response_materialization_fails(api, session, monkeypatch):
    await seed_catalog(session, grant=True)
    original = catalog_price_routes._version_out

    def fail_after_store(_version):
        raise RuntimeError("synthetic SQL credential marker")

    monkeypatch.setattr(catalog_price_routes, "_version_out", fail_after_store)
    response = await api.post(
        "/sales/organizations/1/catalog-price-versions",
        json=publication_body(), headers=auth_headers(),
    )
    monkeypatch.setattr(catalog_price_routes, "_version_out", original)
    assert response.status_code == 500
    assert "synthetic SQL credential marker" not in response.text
    assert_private(response)
    assert await session.scalar(select(func.count()).select_from(CatalogPriceVersionRow)) == 0


@pytest.mark.asyncio
async def test_sales_reader_allows_own_restricted_user_without_publisher_grant(api, session):
    await seed_catalog(session, grant=False, restricted=True)
    await publish_fixture_version(session)
    await session.commit()
    response = await api.get(
        "/sales/organizations/1/skus/10/catalog-price",
        params={"currency": "BYN", "as_of": "2026-01-01", "expected_installation_revision": "1"},
        headers=auth_headers(),
    )
    assert response.status_code == 200
    assert response.json()["installation_revision"] == 1
    assert response.json()["version"]["gross_unit"] == "100.00"
    assert_private(response)


@pytest.mark.asyncio
async def test_sales_reader_rejects_missing_identity_and_fresh_identity_failures(api, session):
    await seed_catalog(session, grant=False)
    with pytest.raises(CatalogPriceAuthorizationError):
        await authorize_catalog_price_reader(
            session, 1, 1, CurrentUser("unlinked-admin", ["admin"]), auth_mode="dev",
        )
    await session.rollback()
    for index, (role, status, claimed_roles) in enumerate((
        ("sales", "blocked", ["sales"]),
        ("onboarding", "onboarding", ["onboarding"]),
        ("sales", "active", ["director"]),
        ("warehouse", "active", ["warehouse"]),
    ), start=1):
        row = User(
            username=f"denied-reader-{index}", full_name=f"Synthetic denied {index}",
            role=role, status=status,
        )
        session.add(row)
        await session.flush()
        with pytest.raises(CatalogPriceAuthorizationError):
            await authorize_catalog_price_reader(
                session, 1, 1, CurrentUser(row.username, claimed_roles), auth_mode="dev",
            )
        await session.rollback()


@pytest.mark.asyncio
async def test_reader_checks_installed_scope_and_revision_before_price_queries(api, session, monkeypatch):
    await seed_catalog(session, grant=False)
    calls = 0

    async def unexpected_price_read(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("price read must follow installed context validation")

    monkeypatch.setattr(catalog_price_routes, "current_price", unexpected_price_read)
    foreign = await api.get(
        "/sales/organizations/2/skus/10/catalog-price",
        params={"currency": "BYN", "as_of": "2026-01-01", "expected_installation_revision": "1"},
        headers=auth_headers(),
    )
    stale = await api.get(
        "/sales/organizations/1/skus/10/catalog-price",
        params={"currency": "BYN", "as_of": "2026-01-01", "expected_installation_revision": "2"},
        headers=auth_headers(),
    )
    assert foreign.status_code == 403
    assert stale.status_code == 409
    assert calls == 0
    assert_private(foreign)
    assert_private(stale)


@pytest.mark.asyncio
async def test_as_of_currency_and_integer_query_strings_are_strict(api, session):
    await seed_catalog(session, grant=False)
    base = "/sales/organizations/1/skus/10/catalog-price"
    for params in (
        {"currency": "BYN", "as_of": "20260101", "expected_installation_revision": "1"},
        {"currency": "BYN", "as_of": "2026-02-30", "expected_installation_revision": "1"},
        {"currency": "byn", "as_of": "2026-01-01", "expected_installation_revision": "1"},
        {"currency": "BYN", "as_of": "2026-01-01", "expected_installation_revision": "1e0"},
        {"currency": "BYN", "as_of": "2026-01-01", "expected_installation_revision": "True"},
    ):
        response = await api.get(base, params=params, headers=auth_headers())
        assert response.status_code == 422
        assert_private(response)
    missing_as_of = await api.get(
        base, params={"currency": "BYN", "expected_installation_revision": "1"},
        headers=auth_headers(),
    )
    assert missing_as_of.status_code == 422
    assert_private(missing_as_of)


@pytest.mark.asyncio
async def test_current_price_selects_effective_revision_and_preserves_withdrawal_or_none(api, session):
    await seed_catalog(session, grant=False)
    await publish_fixture_version(session, request_key="timeline-1", gross_unit="100.00")
    await publish_fixture_version(
        session, expected_revision=1, request_key="timeline-2", gross_unit="110.00",
    )
    await publish_fixture_version(
        session, expected_revision=2, request_key="timeline-3", effective_from=date(2026, 2, 1),
        state="withdrawn", gross_unit=None, vat_rate=None, vat_basis=None,
    )
    await publish_fixture_version(
        session, expected_revision=3, request_key="timeline-4", effective_from=date(2026, 6, 1),
        gross_unit="120.00",
    )
    await session.commit()

    async def read(as_of, sku_id="10"):
        return await api.get(
            f"/sales/organizations/1/skus/{sku_id}/catalog-price",
            params={"currency": "BYN", "as_of": as_of, "expected_installation_revision": "1"},
            headers=auth_headers(),
        )

    tied = await read("2026-01-01")
    withdrawn = await read("2026-05-01")
    future = await read("2026-06-01")
    absent = await read("2026-06-01", sku_id="11")
    assert tied.json()["version"]["revision"] == 2
    assert withdrawn.json()["version"]["state"] == "withdrawn"
    assert withdrawn.json()["version"]["gross_unit"] is None
    assert future.json()["version"]["gross_unit"] == "120.00"
    assert absent.json()["version"] is None
    for response in (tied, withdrawn, future, absent):
        assert response.status_code == 200
        assert_private(response)


@pytest.mark.asyncio
async def test_history_is_exact_scope_cursorable_and_whitelists_snapshots(api, session):
    await seed_catalog(session, grant=False)
    await publish_fixture_version(session, request_key="history-1", gross_unit="100.00")
    await publish_fixture_version(
        session, expected_revision=1, request_key="history-2", gross_unit="110.00",
    )
    await publish_fixture_version(
        session, expected_revision=2, request_key="history-3", effective_from=date(2026, 2, 1),
        state="withdrawn", gross_unit=None, vat_rate=None, vat_basis=None,
    )
    await publish_fixture_version(
        session, expected_revision=3, request_key="history-4", effective_from=date(2026, 6, 1),
        gross_unit="120.00",
    )
    await publish_fixture_version(
        session, sku_id=11, expected_revision=0, request_key="history-other-sku",
    )
    await publish_fixture_version(
        session, currency="USD", expected_revision=0, request_key="history-other-currency",
    )
    await session.commit()
    await session.execute(update(PlatformInstallation).where(
        PlatformInstallation.id == 1,
    ).values(organization_id=2, organization_unp="999999992", revision=2))
    await session.commit()
    await publish_fixture_version(
        session, organization_id=2, expected_installation_revision=2,
        request_key="history-other-organization",
    )
    await session.commit()
    await session.execute(update(PlatformInstallation).where(
        PlatformInstallation.id == 1,
    ).values(organization_id=1, organization_unp="999999991", revision=3))
    await session.commit()
    path = "/sales/organizations/1/skus/10/catalog-price-versions"
    complete = await api.get(path, params={
        "currency": "BYN", "expected_installation_revision": "3",
    }, headers=auth_headers())
    older = await api.get(path, params={
        "currency": "BYN", "expected_installation_revision": "3", "before_revision": "3",
    }, headers=auth_headers())
    one_row = await api.get(path, params={
        "currency": "BYN", "expected_installation_revision": "3", "limit": "1",
    }, headers=auth_headers())
    too_many = await api.get(path, params={
        "currency": "BYN", "expected_installation_revision": "3", "limit": "101",
    }, headers=auth_headers())
    other_sku = await api.get(
        "/sales/organizations/1/skus/11/catalog-price-versions",
        params={"currency": "BYN", "expected_installation_revision": "3"},
        headers=auth_headers(),
    )
    other_organization = await api.get(
        "/sales/organizations/2/skus/10/catalog-price-versions",
        params={"currency": "BYN", "expected_installation_revision": "3"},
        headers=auth_headers(),
    )
    assert complete.status_code == older.status_code == one_row.status_code == other_sku.status_code == 200
    assert too_many.status_code == 422
    assert other_organization.status_code == 403
    assert complete.json()["limit"] == 50
    assert [row["revision"] for row in complete.json()["versions"]] == [4, 3, 2, 1]
    assert [row["revision"] for row in one_row.json()["versions"]] == [4]
    assert complete.json()["versions"][1]["state"] == "withdrawn"
    assert [row["revision"] for row in older.json()["versions"]] == [2, 1]
    for row in complete.json()["versions"]:
        assert "request_key" not in row and "request_digest" not in row
        assert set(row) == {
            "id", "organization_id", "sku_id", "currency", "revision", "effective_from",
            "state", "gross_unit", "vat_rate", "vat_basis", "source_evidence", "actor",
            "content_digest",
        }
    assert len(other_sku.json()["versions"]) == 1
    for response in (complete, older, one_row, other_sku, too_many, other_organization):
        assert_private(response)


@pytest.mark.asyncio
async def test_route_responses_are_no_store_and_hide_backend_errors(api, session, monkeypatch):
    user_id = await seed_catalog(session, grant=True)
    path = "/sales/organizations/1/skus/10/catalog-price"
    success = await api.get(path, params={
        "currency": "BYN", "as_of": "2026-01-01", "expected_installation_revision": "1",
    }, headers=auth_headers())
    validation = await api.get(path, params={
        "currency": "BYN", "as_of": "20260101", "expected_installation_revision": "1",
    }, headers=auth_headers())
    await session.execute(update(CatalogPriceAccessGrant).where(
        CatalogPriceAccessGrant.organization_id == 1,
        CatalogPriceAccessGrant.user_id == user_id,
    ).values(is_active=False))
    await session.commit()
    denied = await api.post(
        "/sales/organizations/1/catalog-price-versions",
        json=publication_body(), headers=auth_headers(),
    )
    conflict = await api.get(path, params={
        "currency": "BYN", "as_of": "2026-01-01", "expected_installation_revision": "2",
    }, headers=auth_headers())
    assert [success.status_code, validation.status_code, denied.status_code, conflict.status_code] == [
        200, 422, 403, 409,
    ]
    for response in (success, validation, denied, conflict):
        assert_private(response)

    async def unavailable(*_args, **_kwargs):
        raise ConnectionError("synthetic connection refused")

    monkeypatch.setattr(catalog_price_routes, "current_price", unavailable)
    unavailable_response = await api.get(path, params={
        "currency": "BYN", "as_of": "2026-01-01", "expected_installation_revision": "1",
    }, headers=auth_headers())
    assert unavailable_response.status_code == 503
    assert_private(unavailable_response)

    async def wrapped_unavailable(*_args, **_kwargs):
        try:
            raise ConnectionError("synthetic database connection refused")
        except ConnectionError as cause:
            raise RuntimeError("wrapped storage failure") from cause

    monkeypatch.setattr(catalog_price_routes, "current_price", wrapped_unavailable)
    wrapped_response = await api.get(path, params={
        "currency": "BYN", "as_of": "2026-01-01", "expected_installation_revision": "1",
    }, headers=auth_headers())
    assert wrapped_response.status_code == 503
    assert "wrapped storage failure" not in wrapped_response.text
    assert_private(wrapped_response)

    async def unexpected(*_args, **_kwargs):
        raise RuntimeError("synthetic SQL credential marker")

    monkeypatch.setattr(catalog_price_routes, "current_price", unexpected)
    unexpected_response = await api.get(path, params={
        "currency": "BYN", "as_of": "2026-01-01", "expected_installation_revision": "1",
    }, headers=auth_headers())
    assert unexpected_response.status_code == 500
    assert "synthetic SQL credential marker" not in unexpected_response.text
    assert_private(unexpected_response)

    async def permission_failure(*_args, **_kwargs):
        raise PermissionError("not a database availability error")

    monkeypatch.setattr(catalog_price_routes, "current_price", permission_failure)
    permission_response = await api.get(path, params={
        "currency": "BYN", "as_of": "2026-01-01", "expected_installation_revision": "1",
    }, headers=auth_headers())
    assert permission_response.status_code == 500
    assert "not a database availability error" not in permission_response.text
    assert_private(permission_response)

    monkeypatch.setattr(
        catalog_price_routes, "current_price",
        # Stored-digest failures are contract corruption and must not be called bad input.
        lambda *_args, **_kwargs: (_ for _ in ()).throw(PriceContractError("corrupt digest marker")),
    )
    corrupt = await api.get(path, params={
        "currency": "BYN", "as_of": "2026-01-01", "expected_installation_revision": "1",
    }, headers=auth_headers())
    assert corrupt.status_code == 500
    assert "corrupt digest marker" not in corrupt.text
    assert_private(corrupt)

    monkeypatch.setattr(
        catalog_price_routes, "price_history",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(PriceContractError("corrupt history marker")),
    )
    corrupt_history = await api.get(
        "/sales/organizations/1/skus/10/catalog-price-versions",
        params={"currency": "BYN", "expected_installation_revision": "1"},
        headers=auth_headers(),
    )
    assert corrupt_history.status_code == 500
    assert "corrupt history marker" not in corrupt_history.text
    assert_private(corrupt_history)

    await session.execute(update(CatalogPriceAccessGrant).where(
        CatalogPriceAccessGrant.organization_id == 1,
        CatalogPriceAccessGrant.user_id == user_id,
    ).values(is_active=True))
    await session.commit()
    route_publish = await api.post(
        "/sales/organizations/1/catalog-price-versions",
        json=publication_body(request_key="corrupt-replay-route"), headers=auth_headers(),
    )
    assert route_publish.status_code == 200
    await session.execute(update(CatalogPriceVersionRow).where(
        CatalogPriceVersionRow.request_key == "corrupt-replay-route",
    ).values(content_digest="f" * 64))
    await session.commit()
    corrupt_replay = await api.post(
        "/sales/organizations/1/catalog-price-versions",
        json=publication_body(request_key="corrupt-replay-route"), headers=auth_headers(),
    )
    assert corrupt_replay.status_code == 500
    assert "digest" not in corrupt_replay.text.lower()
    assert_private(corrupt_replay)
