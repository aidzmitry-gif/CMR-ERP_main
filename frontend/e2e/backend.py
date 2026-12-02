"""Dedicated E2E-only application with synthetic fixtures and no external connections."""
import asyncio
import ipaddress
import json
import os
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

# Test-only egress guard: retain Docker loopback publication while denying every
# application-initiated non-loopback TCP connection and external DNS lookup.
_connect, _connect_ex, _getaddrinfo = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo

def local_host(host):
    if host in (None, 'localhost', '0.0.0.0', '::'):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False

def check_address(address):
    if isinstance(address, tuple) and not local_host(address[0]):
        raise OSError('E2E forbids external network connections')

def connect(sock, address):
    check_address(address)
    return _connect(sock, address)

def connect_ex(sock, address):
    check_address(address)
    return _connect_ex(sock, address)

def getaddrinfo(host, *args, **kwargs):
    if not local_host(host):
        raise OSError('E2E forbids external DNS')
    return _getaddrinfo(host, *args, **kwargs)

socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = connect, connect_ex, getaddrinfo

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.e2e_invoice_database import (  # noqa: E402
    configure_async_postgres_loop,
    postgres_test_url,
)

postgres_url = postgres_test_url()
test_directory = TemporaryDirectory(prefix='crm-playwright-')
database_path = Path(test_directory.name) / 'synthetic.db'
# The invoice seeder runs in a separate process; an explicit dedicated path
# lets both processes use the same synthetic database.
if not postgres_url and os.environ.get('E2E_SQLITE_PATH'):
    candidate = Path(os.environ['E2E_SQLITE_PATH']).resolve()
    expected = Path(__file__).resolve().parents[2] / 'e2e.db'
    if candidate != expected or candidate.exists():
        raise RuntimeError('E2E_SQLITE_PATH must be a new workspace e2e.db')
    database_path = candidate
os.environ.update(AIOS_ENVIRONMENT='dev', AIOS_AUTH_MODE='dev',
                  AIOS_DATABASE_URL=postgres_url or f'sqlite+aiosqlite:///{database_path.as_posix()}',
                  AIOS_SALES_EMAIL_ENABLED='false', AIOS_AI_ENABLED='false',
                  AIOS_SMTP_HOST='127.0.0.1', AIOS_SMTP_FROM='crm@example.test', AIOS_SMTP_TLS='false')
# Settings and the egress guard must be installed before application imports.
from sqlalchemy import text  # noqa: E402

from config.access import USERS  # noqa: E402
from core.domain.models import Counterparty, Sku, User  # noqa: E402
from core.runtime.app import create_app  # noqa: E402
from modules.hr.models import Employee  # noqa: E402
from modules.integrations.models import StockItem  # noqa: E402
from modules.sales.models import PriceQuote  # noqa: E402

USERS.extend([
    {'username':'e2e_owner', 'full_name':'Контрольный менеджер E2E', 'role':'sales'},
    {'username':'e2e_foreign', 'full_name':'Чужой менеджер E2E', 'role':'sales'},
])

app = create_app()
db = app.state.core.services.db

@asynccontextmanager
async def lifespan(_app):
    await db.connect()
    yield
    await db.disconnect()

app.router.lifespan_context = lifespan

@app.get('/__e2e_isolation')
def isolation():
    return {'chain': 'CRM-READY-001-H04-E2E', 'synthetic_only': True,
            'background_workers': False, 'email_enabled': False, 'egress_guard': True}

async def seed():
    marker = Path(test_directory.name) / 'seed.json'
    if marker.exists():
        return
    await db.connect()
    async with db.session_factory() as session:
        if postgres_url:
            occupied = await session.scalar(text("SELECT EXISTS (SELECT 1 FROM app_user)"))
            if occupied:
                raise RuntimeError("Browser invoice tests require an empty migrated PostgreSQL database")
            await session.execute(text(
                "CREATE TABLE browser_e2e_fixture (id integer primary key, synthetic_only boolean not null)"
            ))
            await session.execute(text("INSERT INTO browser_e2e_fixture VALUES (1, true)"))
        buyer = Counterparty(name='Контроль E2E — синтетический покупатель', unp='123456789')
        stocked = Sku(code='QA-STOCK', title='Контрольный аккумулятор — в наличии', unit='шт')
        ordered = Sku(code='QA-ORDER', title='Контрольный аккумулятор — под заказ', unit='шт')
        owner = User(username='e2e_owner', full_name='Контрольный менеджер E2E', employee_id=2901,
                     department='Продажи', role='sales', status='active', deal_visibility='own')
        foreign = User(username='e2e_foreign', full_name='Чужой менеджер E2E', employee_id=2902,
                       department='Продажи', role='sales', status='active', deal_visibility='own')
        # The shared auth setup logs in this dev username as director. Bind that
        # synthetic identity to an actual employee so self-service endpoints
        # exercise the same identity contract as production, without bypasses.
        director = User(username='kharkovich_d', full_name='Контрольный директор E2E', employee_id=2903,
                        department='Контроль E2E', role='director', status='active')
        director_employee = Employee(id=2903, full_name=director.full_name, department='Контроль E2E',
                                     position='E2E director', status='active')
        owner_employee = Employee(id=2901, full_name=owner.full_name, department='Продажи',
                                  position='E2E sales', status='active')
        foreign_employee = Employee(id=2902, full_name=foreign.full_name, department='Продажи',
                                    position='E2E sales', status='active')
        session.add_all([buyer, stocked, ordered, owner_employee, foreign_employee, director_employee,
                         owner, foreign, director])
        await session.flush()
        session.add_all([StockItem(sku_code=stocked.code, qty_available=10, qty_reserved=0),
                         StockItem(sku_code=ordered.code, qty_available=0, qty_reserved=0),
                         PriceQuote(sku_code=ordered.code, counterparty=buyer.name, price=150)])
        await session.commit()
        marker.write_text(json.dumps({'synthetic_only': True, 'order_sku_id': ordered.id,
                                     'stock_sku_id': stocked.id, 'owner_employee_id': 2901}))
    await db.disconnect()


def cover_browser_requests(asgi_app, output: Path):
    """Measure requests after Playwright starts its authentication setup."""
    from coverage import Coverage

    marker = output.with_name(output.name + '.ready')
    pending = output.with_name(output.name + '.tmp')
    database = 'postgres' if postgres_url else 'sqlite'
    measurement = Coverage(
        config_file=str(Path(__file__).resolve().parents[2] / 'pyproject.toml'),
        data_file=str(pending),
        context=f'playwright-{database}',
    )
    started = False

    async def measured(scope, receive, send):
        nonlocal started
        if scope['type'] == 'lifespan':
            async def stop_before_shutdown():
                message = await receive()
                if started and message['type'] == 'lifespan.shutdown':
                    measurement.stop()
                return message

            async def save_after_shutdown(message):
                if started and message['type'] == 'lifespan.shutdown.complete':
                    measurement.save()
                    pending.replace(output)
                await send(message)

            await asgi_app(scope, stop_before_shutdown, save_after_shutdown)
            return
        if scope['type'] == 'http' and not started and marker.is_file():
            measurement.start()
            started = True
        await asgi_app(scope, receive, send)

    return measured


if __name__ == '__main__':
    import uvicorn
    configure_async_postgres_loop()
    bind_host = os.environ.get('E2E_BIND_HOST', '127.0.0.1')
    if bind_host not in ('127.0.0.1', '0.0.0.0'):
        raise ValueError('Unsupported E2E bind address')
    bind_port = int(os.environ.get('E2E_BIND_PORT', '8000'))
    if not 1024 <= bind_port <= 65535:
        raise ValueError('Unsupported E2E bind port')
    async def serve():
        await seed()
        output = os.environ.get('E2E_BACKEND_COVERAGE')
        server_app = cover_browser_requests(app, Path(output)) if output else app
        await uvicorn.Server(uvicorn.Config(server_app, host=bind_host, port=bind_port)).serve()

    asyncio.run(serve())
