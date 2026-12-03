"""Create the tables needed by the phone relay in its disposable test schema."""

from sqlalchemy import DDL, MetaData
from sqlalchemy.schema import CreateSchema

from core.db.base import Base
from core.domain.models import AuditLog, Counterparty, OutboxEvent, SyncLink
from core.domain.reference import Currency
from modules.hr.models import Employee
from modules.sales.models import (
    CALL_COMMENT_REVISION_SQL,
    CALL_COMMENT_REVISION_TRIGGER_SQL,
    CallLog,
    CrmClient,
    Deal,
)


async def create_relay_tables(connection, schema):
    tables = [Counterparty.__table__, Currency.__table__, CrmClient.__table__, Deal.__table__,
              Employee.__table__, SyncLink.__table__, OutboxEvent.__table__, AuditLog.__table__]
    if schema is None:
        await connection.run_sync(Base.metadata.create_all, tables=[*tables, CallLog.__table__])
        return

    await connection.execute(CreateSchema(schema))
    await connection.run_sync(Base.metadata.create_all, tables=tables)
    metadata = MetaData(naming_convention=Base.metadata.naming_convention)
    Deal.__table__.to_metadata(metadata)
    call_table = CallLog.__table__.to_metadata(metadata)
    await connection.run_sync(call_table.create)
    # The model's PostgreSQL DDL uses a literal schema outside schema_translate_map.
    await connection.execute(DDL(CALL_COMMENT_REVISION_SQL.replace("sales.", f"{schema}.")))
    await connection.execute(DDL(CALL_COMMENT_REVISION_TRIGGER_SQL.replace("sales.", f"{schema}.")))
