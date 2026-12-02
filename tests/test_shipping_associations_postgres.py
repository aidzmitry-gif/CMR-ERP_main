"""Frozen unallocated DDL on a fresh database; no runtime migration allocation."""
# ruff: noqa: F811 -- pytest imports the shared isolated database fixture
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from tests.accounting.test_postgres import pg_factory  # noqa: F401

pytestmark = pytest.mark.integration


async def test_fresh_database_cleanup_after_schema_setup_failure(monkeypatch):
    from tests import conftest as fixtures

    allocated = []

    def broken_schema(_command, *, env, **_kwargs):
        allocated.append(make_url(env["AIOS_DATABASE_URL"]))
        raise RuntimeError("synthetic proposal setup failure")

    monkeypatch.setattr(fixtures, "subprocess", SimpleNamespace(run=broken_schema))
    with pytest.raises(RuntimeError, match="synthetic proposal setup failure"):
        async with fixtures.accounting_pg_database("head"):
            pytest.fail("The fixture yielded a database after its migration failed")
    target, = allocated
    assert target.database.startswith("acc_test_")
    observer = create_async_engine(target.set(database="accounting_test"))
    try:
        async with observer.connect() as connection:
            assert await connection.scalar(text("SELECT count(*) FROM pg_database WHERE datname=:name"),
                                           {"name": target.database}) == 0
    finally:
        await observer.dispose()


async def test_shipping_history_statement_guards(pg_factory):
    tables = (
        "sales.shipping_envelope",
        "sales.order_invoice_association",
        "office.shipping_request",
        "office.office_invoice_association",
        "office.shipping_review_assignment",
    )
    async with pg_factory() as session:
        for table in tables:
            assert await session.scalar(text("SELECT to_regclass(:name)"), {"name": table}) == table
            await session.rollback()
            for statement in (f"UPDATE {table} SET id=id", f"DELETE FROM {table}", f"TRUNCATE {table} CASCADE"):
                # Even zero affected rows and cascade truncation cannot bypass
                # append-only history. The fixture owns this entire fresh DB.
                with pytest.raises(DBAPIError, match="Shipping history is immutable"):
                    await session.execute(text(statement))
                await session.rollback()
