"""Database admission for synthetic browser invoice fixtures."""

import asyncio
import os
import sys
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url


def configure_async_postgres_loop() -> None:
    if sys.platform == "win32" and postgres_test_url() is not None:
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def postgres_test_url() -> str | None:
    raw = os.environ.get("E2E_INVOICE_POSTGRES_URL")
    if not raw:
        return None
    url = make_url(raw)
    if (
        url.drivername != "postgresql+psycopg"
        or url.host != "127.0.0.1"
        or url.port is None
        or url.port < 1024
        or url.database != "erp_browser_e2e"
        or url.username != "erp_browser_e2e"
        or not url.password
        or url.query
    ):
        raise RuntimeError("Browser invoice PostgreSQL requires the dedicated loopback test database")
    return url.render_as_string(hide_password=False)


def invoice_fixture_url(root: Path) -> str:
    if os.environ.get("AIOS_E2E_SEED") != "1":
        raise RuntimeError("Browser invoice seeding was not enabled")
    url = postgres_test_url()
    if url is not None:
        return url
    path = root / "e2e.db"
    if not path.is_file() or path.is_symlink():
        raise RuntimeError("Only an existing dedicated e2e.db may be seeded")
    return URL.create("sqlite+aiosqlite", database=str(path)).render_as_string(hide_password=False)


async def require_browser_fixture(session) -> None:
    if session.get_bind().dialect.name == "postgresql":
        marker = await session.scalar(text("SELECT synthetic_only FROM browser_e2e_fixture WHERE id = 1"))
        if marker is not True:
            raise RuntimeError("Dedicated browser test database marker is missing")
