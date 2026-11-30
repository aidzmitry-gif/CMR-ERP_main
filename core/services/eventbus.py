"""Событийная шина — паттерн transactional outbox.

Доменные события пишутся в таблицу ``outbox_event`` в той же транзакции, что и
изменение состояния (гарантия at-least-once). Доставку подписчикам выполняет
relay: сейчас — поллинг БД, целевой вариант — консьюмер Redis Streams (§ часть 3).
"""
from __future__ import annotations

import inspect
import logging
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Callable

from sqlalchemy import BigInteger, and_, case, cast, func, literal, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.errors import is_retryable_transaction_error
from core.domain.models import AuditLog, OutboxEvent

logger = logging.getLogger("aios.eventbus")

# Only these handlers are independent call projections. Finance and unknown event
# types retain fail-stop delivery; a broad telephony.* prefix is not sufficient.
_ISOLATED_CALL_EVENTS = (
    "telephony.call.incoming",
    "telephony.call.answered",
    "telephony.call.ended",
    "telephony.call.transfer",
)


def _call_id(value: object) -> str | None:
    # Match sales.record_event's identity, including Python's whitespace rules.
    return (value.strip() or None) if isinstance(value, str) else None


def _organization_recovery_owner(organization_event_types):
    raw_id = OutboxEvent.payload["organization_id"]
    text_id = raw_id.as_string()
    # PostgreSQL JSON text alone would identify the string "1" as organization 1.
    # Guard the conversion as well so malformed data cannot abort discovery.
    numeric_id = case((and_(
        OutboxEvent.event_type.in_(organization_event_types), OutboxEvent.version == 1,
        func.json_typeof(raw_id) == "number", text_id.regexp_match(r"^[1-9][0-9]{0,9}$"),
    ), cast(text_id, BigInteger)))
    return case((numeric_id <= 2147483647, numeric_id))


def _organization_recovery_heads(event_types, owner):
    pending = select(
        OutboxEvent.id, owner.label("organization_id"),
    ).where(
        OutboxEvent.processed_at.is_(None), OutboxEvent.event_type.in_(event_types),
    ).cte()
    first = select(func.min(pending.c.id)).scalar_subquery()
    barrier = select(func.min(pending.c.id)).where(pending.c.organization_id.is_(None)).scalar_subquery()
    # Only the oldest row per book can advance. A shared dependency stays in
    # order across all books, including rows before the recovery paging cursor.
    return select(func.min(pending.c.id).label("event_id"), pending.c.organization_id).where(
        or_(barrier.is_(None), pending.c.id < barrier, and_(pending.c.id == barrier, pending.c.id == first)),
    ).group_by(pending.c.organization_id).subquery()


@dataclass
class EventContext:
    """Контекст доставки события обработчику: relay-сессия + фасад сервисов ядра.

    Передаётся обработчикам, объявившим второй параметр (напр. AI-агенты, которым
    нужен доступ к шлюзу LLM и шине). Обработчики с одним параметром (только
    ``payload``) продолжают работать без изменений (§2.5 — AI как обработчик событий).
    """

    session: AsyncSession
    services: object
    _after_commit: list[Callable[[], object]] | None = field(default=None, repr=False)
    event_id: int | None = None
    occurred_at: datetime | None = None

    def after_commit(self, callback: Callable[[], object]) -> object | None:
        """Defer a relay notification; direct callers retain immediate delivery."""
        if self._after_commit is None:
            return callback()
        self._after_commit.append(callback)
        return None


def _wants_ctx(handler: Callable) -> bool:
    """Принимает ли обработчик контекст (второй параметр)?"""
    try:
        return len(inspect.signature(handler).parameters) >= 2
    except (ValueError, TypeError):
        return False


class OutboxEventBus:
    """Шина событий поверх outbox-таблицы."""

    def __init__(self) -> None:
        self._handlers: dict[str, list[Callable]] = defaultdict(list)
        self._relay_cursors: dict[tuple[tuple[str, ...] | None, tuple[str, ...]], int] = {}

    def subscribe(self, event_type: str, handler: Callable) -> None:
        self._handlers[event_type].append(handler)

    def emit(self, session: AsyncSession, event_type: str, payload: dict, version: int = 1) -> OutboxEvent:
        """Записать событие в outbox в текущей транзакции (без немедленной доставки)."""
        event = OutboxEvent(event_type=event_type, version=version, payload=payload)
        session.add(event)
        return event

    async def dispatch(self, event_type: str, payload: dict, ctx: "EventContext | None" = None) -> None:
        """Вызвать подписчиков события (используется relay).

        Обработчик с двумя параметрами получает ``ctx`` (сессия + сервисы), с
        одним — только ``payload`` (обратная совместимость).
        """
        for handler in self._handlers.get(event_type, []):
            result = handler(payload, ctx) if _wants_ctx(handler) else handler(payload)
            if inspect.isawaitable(result):
                await result

    async def _deliver(self, session: AsyncSession, event: OutboxEvent, ctx: EventContext | None) -> None:
        # Keep the shared relay context: handlers attach batch deduplication state
        # to it, and older callers also use duck-typed contexts.
        previous_date = getattr(ctx, "occurred_at", None)
        previous_event_id = getattr(ctx, "event_id", None)
        if ctx is not None:
            ctx.occurred_at = event.created_at
            ctx.event_id = event.id
        try:
            await self.dispatch(event.event_type, event.payload, ctx)
        finally:
            if ctx is not None:
                ctx.occurred_at = previous_date
                ctx.event_id = previous_event_id
        event.processed_at = datetime.now(timezone.utc)
        # Successful delivery and its immutable audit share the same transaction.
        session.add(
            AuditLog(
                actor=str(event.payload.get("by") or event.payload.get("actor") or ""),
                action=event.event_type,
                entity_ref=str(event.payload.get("entity_ref") or ""),
                detail=event.payload,
            )
        )

    async def relay_pending(self, session_factory, services, *, event_types=None, limit=100,
                            organization_event_types=()) -> int:
        """Deliver a bounded snapshot with a fresh transaction per event.

        This worker owns its sessions. It never commits an ambient caller's work
        or carries one event's domain locks into another event. All handlers of
        one event, derived outbox rows, its audit and processed_at remain atomic.
        Newly emitted events are picked up on the next pass. Ordinary failures
        stop the normal pass; already committed earlier events remain durable.
        An explicit organization-scoped recovery can continue with independent
        books after rolling back the failed event.
        """
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Relay limit must be between 1 and 1000")
        filter_key = tuple(sorted(set(event_types))) if event_types is not None else None
        organization_key = tuple(sorted(set(organization_event_types)))
        if organization_key and (filter_key is None or not set(organization_key) <= set(filter_key)):
            raise ValueError("Organization recovery requires an explicit event filter")
        cursor_key = (filter_key, organization_key)
        cursor = self._relay_cursors.get(cursor_key, 0)
        recovery_owner = None
        async with session_factory() as discovery:
            if organization_key and discovery.get_bind().dialect.name == "postgresql":
                recovery_owner = _organization_recovery_owner(organization_key)
                heads = _organization_recovery_heads(filter_key, recovery_owner)
                event_id_column = heads.c.event_id
                query = select(event_id_column, heads.c.organization_id)
            else:
                event_id_column = OutboxEvent.id
                query = select(event_id_column, literal(None)).where(OutboxEvent.processed_at.is_(None))
                if filter_key is not None:
                    query = query.where(OutboxEvent.event_type.in_(filter_key))
            ordered = query.order_by(event_id_column).limit(limit)
            batch = (await discovery.execute(ordered.where(event_id_column > cursor))).all()
            if not batch and cursor:
                batch = (await discovery.execute(ordered)).all()
        delivered = 0
        for event_id, organization_id in batch:
            notifications = []
            async with session_factory() as session:
                ctx = EventContext(session, services, _after_commit=notifications)
                try:
                    constraints = {}
                    if recovery_owner is not None:
                        predecessor = select(OutboxEvent.id).where(
                            OutboxEvent.id < event_id, OutboxEvent.processed_at.is_(None),
                            OutboxEvent.event_type.in_(filter_key),
                        ).correlate(None)
                        if organization_id is not None:
                            predecessor = predecessor.where(
                                or_(recovery_owner.is_(None), recovery_owner == organization_id),
                            )
                        # A producer may commit a smaller ID after discovery.
                        # Read predecessors again in the statement locking this row.
                        constraints["_predecessor_pending"] = predecessor.exists()
                    delivered += await self.relay_once(session, ctx, event_types=filter_key,
                                                       _only_event_id=event_id, **constraints)
                except BaseException as error:
                    self._relay_cursors[cursor_key] = event_id - 1
                    await session.rollback()
                    if (organization_id is None or not isinstance(error, Exception)
                            or is_retryable_transaction_error(error)
                            or (isinstance(error, DBAPIError) and error.connection_invalidated)):
                        raise
                    self._relay_cursors[cursor_key] = event_id
                    logger.error("organization recovery relay error: event %d, organization %d (%s)",
                                 event_id, organization_id, type(error).__name__)
                    continue
            # Scheduling hint only. Isolated poison/locked rows must not starve
            # the next page. Ordinary errors stop before advancing this cursor.
            self._relay_cursors[cursor_key] = event_id
            for notify in notifications:
                try:
                    notify()
                except Exception as exc:
                    logger.error("post-commit relay notification error (%s)", type(exc).__name__)
        return delivered

    async def relay_once(
        self,
        session: AsyncSession,
        ctx: "EventContext | None" = None,
        *,
        event_types=None,
        _only_event_id: int | None = None,
        _predecessor_pending=None,
    ) -> int:
        """Доставить необработанные события подписчикам и пометить processed_at.

        Лок строк outbox (B1): без блокировки синхронный ``relay_once`` в
        ``convert_lead`` и фоновый ``_background_loop`` (поллинг 2с) выбрали бы ОДНИ
        и те же строки → двойная доставка события (двойная сделка/платёж — деньги
        собственника). Каноничный outbox-лок — ``SELECT ... FOR UPDATE SKIP LOCKED``:
        конкурентные релеи берут ДИЗЪЮНКТНЫЕ наборы, лок держится до ``commit`` ниже.
        SKIP LOCKED — только PostgreSQL; на SQLite (dev/тест — single-writer, гонки
        нет) деградируем до обычного SELECT.
        """
        stmt = (
            select(OutboxEvent)
            .where(OutboxEvent.processed_at.is_(None))
            .order_by(OutboxEvent.id)
        )
        if event_types is not None:
            stmt = stmt.where(OutboxEvent.event_type.in_(event_types))
        if _only_event_id is not None:
            stmt = stmt.where(OutboxEvent.id == _only_event_id)
        if _predecessor_pending is not None:
            stmt = stmt.where(~_predecessor_pending)
        if session.get_bind().dialect.name == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)
        rows = (await session.execute(stmt)).scalars().all()
        pending_calls: dict[str, deque[int]] = defaultdict(deque)
        phone_ids = [event.id for event in rows if event.event_type in _ISOLATED_CALL_EVENTS]
        if phone_ids:
            if session.get_bind().dialect.name == "sqlite":
                # sqlite3/aiosqlite legacy mode does not BEGIN for a SELECT.
                # Without a real outer transaction, RELEASE of our first
                # SAVEPOINT commits its writes, defeating a later outer rollback.
                # Inspect the driver, not SQLAlchemy's logical transaction flag;
                # leave an existing caller/modern-driver transaction intact.
                connection = await session.connection()
                raw = await connection.get_raw_connection()
                if not raw.driver_connection.in_transaction:
                    await connection.exec_driver_sql("BEGIN")
            # Ordinary MVCC read deliberately includes predecessors locked by a
            # different relay, even when event_types excludes them. Only fetch
            # identity fields, preserving JSON types and Python .strip() semantics.
            # A concurrently completed predecessor conservatively delays one tick.
            # Uncommitted producer inserts are outside this visible-pending contract.
            predecessors = await session.execute(
                select(OutboxEvent.id, OutboxEvent.payload["call_id"])
                .where(
                    OutboxEvent.processed_at.is_(None),
                    OutboxEvent.event_type.in_(_ISOLATED_CALL_EVENTS),
                    OutboxEvent.id <= max(phone_ids),
                )
                .order_by(OutboxEvent.id)
            )
            for event_id, value in predecessors:
                if key := _call_id(value):
                    pending_calls[key].append(event_id)

        delivered = 0
        notifications: list[Callable[[], object]] = []
        for event in rows:
            # A failed flush expires the ORM event on savepoint rollback. Keep
            # diagnostic and ordering values outside that expired instance.
            event_type, event_id = event.event_type, event.id
            logger.info("relay %s#%d -> %d", event_type, event_id, len(self._handlers.get(event_type, [])))
            if event_type not in _ISOLATED_CALL_EVENTS:
                await self._deliver(session, event, ctx)
                delivered += 1
                continue

            key = _call_id(event.payload.get("call_id")) if isinstance(event.payload, dict) else None
            predecessors = pending_calls.get(key) if key else None
            if predecessors and predecessors[0] < event_id:
                continue
            if ctx is None and any(_wants_ctx(handler) for handler in self._handlers.get(event_type, ())):
                # Missing caller context is a configuration error, not malformed
                # payload. Official call handlers otherwise return without writes.
                raise ValueError(f"EventContext is required for {event_type} delivery")

            # begin_nested unconditionally flushes earlier caller/batch writes.
            # Neither that flush nor physical SAVEPOINT creation may be swallowed
            # as a malformed telephone event.
            savepoint = await session.begin_nested()
            await session.connection()
            event_notifications: list[Callable[[], object]] = []
            event_ctx = replace(ctx, _after_commit=event_notifications) if ctx is not None else None
            try:
                await self._deliver(session, event, event_ctx)
                await session.flush()
            except Exception as exc:
                await savepoint.rollback()
                # Do not log provider payloads or SQL parameter values.
                logger.error("isolated telephony relay error: %s#%d (%s)", event_type, event_id, type(exc).__name__)
                continue
            # Releasing a savepoint and the outer commit are infrastructure errors,
            # not recoverable payload failures. Cancellation also propagates.
            await savepoint.commit()
            notifications.extend(event_notifications)
            delivered += 1
            if predecessors and predecessors[0] == event_id:
                predecessors.popleft()
        if rows:
            await session.commit()
            for notify in notifications:
                try:
                    notify()
                except Exception as exc:
                    # Delivery has committed. One best-effort SSE failure must
                    # neither report a database failure nor discard other cards.
                    logger.error("post-commit relay notification error (%s)", type(exc).__name__)
        return delivered
