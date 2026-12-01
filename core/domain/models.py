"""Общее ядро (shared kernel) — ORM-модели сущностей, нужных всем модулям.

Контрагент, контакт, SKU/номенклатура и пользователь живут здесь, и все модули
читают их через ядро, а не дублируют у себя (§2.4). Таблицы — в схеме по умолчанию
(``public``); таблицы модулей живут в собственных схемах.
"""
from __future__ import annotations

from datetime import datetime
from hashlib import blake2b

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.orm import Mapped, Session, mapped_column

from core.db.base import Base


class Counterparty(Base):
    """Контрагент (клиент или поставщик) — эталонная запись (golden record).

    Дубли склеиваются MDM-сервисом ядра (``core.services.mdm``): дубль архивируется
    (``is_active=False``) и ссылается на эталон (``merged_into_id``); merge обратим.
    """

    __tablename__ = "counterparty"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    # Kept for compatibility until sales records migrate to ID links.
    display_name: Mapped[str | None] = mapped_column(String(255))
    legal_name: Mapped[str | None] = mapped_column(String(255))
    unp: Mapped[str | None] = mapped_column(String(32))  # УНП (РБ) — natural key
    is_active: Mapped[bool] = mapped_column(default=True, server_default="true")
    # ссылка дубля на эталон, в который он слит (NULL — самостоятельная запись)
    merged_into_id: Mapped[int | None] = mapped_column(ForeignKey("counterparty.id"))
    # происхождение по полям (field-level provenance): {поле: {"source": ..., "at": ...}}.
    # Источник КАЖДОГО поля, а не записи целиком → survivorship-движок знает, что синк
    # вправе перезаписать, а что закреплено за ЕГР/ERP/ручным вводом (M2 дорожной карты).
    provenance: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    requisites: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    revision: Mapped[int] = mapped_column(default=1, server_default="1", nullable=False)

    __mapper_args__ = {"version_id_col": revision}


class CounterpartyBranch(Base):
    """A division of a legal entity, never another legal-UNP golden record."""

    __tablename__ = "counterparty_branch"
    __table_args__ = (
        UniqueConstraint("id", "legal_entity_id", name="uq_branch_id_parent"),
        CheckConstraint("tax_mode IN ('unknown', 'shared', 'independent')", name="ck_branch_tax_mode"),
        CheckConstraint("portal_branch_code IS NULL OR length(portal_branch_code) = 4", name="ck_branch_code_length"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    legal_entity_id: Mapped[int] = mapped_column(ForeignKey("counterparty.id", ondelete="RESTRICT"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    address: Mapped[str | None] = mapped_column(String(1000))
    tax_mode: Mapped[str] = mapped_column(String(16), default="unknown", server_default="unknown")
    portal_branch_code: Mapped[str | None] = mapped_column(String(4))
    is_active: Mapped[bool] = mapped_column(default=True, server_default="true")
    provenance: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    revision: Mapped[int] = mapped_column(default=1, server_default="1", nullable=False)

    __mapper_args__ = {"version_id_col": revision}


class CounterpartyBranchAlias(Base):
    """A source-specific branch identity; matching a legal UNP is insufficient."""

    __tablename__ = "counterparty_branch_alias"
    __table_args__ = (UniqueConstraint("source", "external_ref", name="uq_branch_alias_source_ref"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    branch_id: Mapped[int] = mapped_column(ForeignKey("counterparty_branch.id", ondelete="RESTRICT"), index=True)
    source: Mapped[str] = mapped_column(String(64))
    external_ref: Mapped[str] = mapped_column(String(255))


class CounterpartyAlias(Base):
    """Алиас/источник эталонной записи контрагента (golden record).

    Привязка внешних идентификаторов (1С, Bitrix) и слитых дублей к эталону. Позволяет
    резолвить ссылки из внешних систем и обратимо расклеивать merge.
    """

    __tablename__ = "counterparty_alias"
    __table_args__ = (UniqueConstraint("source", "external_ref", name="uq_counterparty_alias_source_ref"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    counterparty_id: Mapped[int] = mapped_column(ForeignKey("counterparty.id"))  # эталон
    source: Mapped[str] = mapped_column(String(32))  # "1c" | "bitrix" | "merge" | "erp"
    external_ref: Mapped[str] = mapped_column(String(128))  # id/код записи в источнике
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class SurvivorshipRule(Base):
    """Правило слияния по полю — «кто побеждает» при конфликте источников (M2).

    Survivorship как **данные, а не код**: для пары (сущность, поле) задаётся стратегия и,
    для ``source_priority``, упорядоченный список источников. Применяется при импорте из
    внешних систем и при merge дублей. Поля без своего правила берут дефолт ``non_empty_wins``.
    Так синк из 1С не затирает то, что закреплено за ЕГР/ERP/ручным вводом.
    """

    __tablename__ = "survivorship_rule"

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(32))  # "counterparty" | "sku" | ...
    field: Mapped[str] = mapped_column(String(64))
    # стратегия: source_priority | manual_only | most_recent | non_empty_wins
    strategy: Mapped[str] = mapped_column(String(32))
    # для source_priority — упорядоченный список источников ["egr","erp","manual","1c","bitrix"]
    source_priority: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")


class SyncLink(Base):
    """Связь записи ERP с внешней системой + статус выгрузки (M3, опция B плана).

    Одна таблица на любую сущность (``entity_type``) и любую внешнюю систему (``system``):
    хранит внешний id (``external_ref``, NULL пока не выгружено), происхождение (``origin``),
    направление и состояние очереди. ``CounterpartyAlias`` остаётся для MDM-провенанса/дедупа,
    а роль «ссылка в 1С + статус выгрузки» — здесь. ERP — система-истина: запись, рождённая
    в ERP (``origin="erp"``), ставится в очередь на выгрузку и доезжает в 1С с подтверждением.
    """

    __tablename__ = "sync_link"

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(32))  # "counterparty" | "sku"
    entity_id: Mapped[int] = mapped_column()
    system: Mapped[str] = mapped_column(String(32), default="1c", server_default="1c")
    external_ref: Mapped[str | None] = mapped_column(String(128))  # Ref_Key в 1С, NULL до выгрузки
    origin: Mapped[str] = mapped_column(String(16))  # "erp" | "1c" | "bitrix"
    direction: Mapped[str] = mapped_column(String(8), default="out", server_default="out")  # in|out
    # local — только в ERP; pending — в очереди; synced — выгружено; error — ошибка
    state: Mapped[str] = mapped_column(String(16), default="local", server_default="local")
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    error_text: Mapped[str | None] = mapped_column(String(255))


class Contact(Base):
    """Контактное лицо контрагента."""

    __tablename__ = "contact"
    __table_args__ = (
        ForeignKeyConstraint(["branch_id", "counterparty_id"],
                             ["counterparty_branch.id", "counterparty_branch.legal_entity_id"],
                             name="fk_contact_branch_parent", ondelete="RESTRICT"),
        CheckConstraint("branch_id IS NULL OR counterparty_id IS NOT NULL", name="ck_contact_branch_parent"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    counterparty_id: Mapped[int | None] = mapped_column(ForeignKey("counterparty.id"), active_history=True)
    branch_id: Mapped[int | None] = mapped_column(index=True)
    full_name: Mapped[str] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(64))
    email: Mapped[str | None] = mapped_column(String(255))
    is_primary: Mapped[bool] = mapped_column(default=False, server_default="false")


class CounterpartyUnpConflict(ValueError):
    """Новый/изменённый УНП уже принадлежит активному эталону."""

    def __init__(self, ids: list[int]) -> None:
        super().__init__("УНП уже принадлежит активному контрагенту")
        self.ids = ids


def lock_counterparty_unps(session: Session, unps: set[str]) -> None:
    """Общий transaction lock для API, импорта и прямых ORM-записей УНП."""
    if session.get_bind().dialect.name != "postgresql":
        return
    for unp in sorted(unps):
        digest = blake2b(f"counterparty-unp:{unp}".encode(), digest_size=8).digest()
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {
            "key": int.from_bytes(digest, "big", signed=True),
        })


@event.listens_for(Session, "before_flush")
def _counterparty_write_guards(session: Session, _context, _instances) -> None:
    """Обычные ORM writers участвуют в revision и проверке изменённого УНП.

    Bulk SQL не проходит ORM flush: импорт исторических дублей/миграции требуют
    собственной проверки. Неизменённый УНП, merge и unmerge legacy-записей не блокируем.
    """
    changed = set(session.new) | set(session.dirty) | set(session.deleted)
    parents: set[int] = set()
    candidates: list[Counterparty] = []
    for obj in changed:
        if isinstance(obj, Contact) and (obj in session.new or obj in session.deleted or session.is_modified(obj)):
            if obj.counterparty_id is not None:
                parents.add(obj.counterparty_id)
            parents.update(value for value in inspect(obj).attrs.counterparty_id.history.deleted if value is not None)
        if isinstance(obj, Counterparty) and obj not in session.deleted:
            unp = (obj.unp or "").strip()
            if (obj in session.new or inspect(obj).attrs.unp.history.has_changes()) and (
                obj.is_active is not False and len(unp) == 9 and unp.isascii() and unp.isdigit()
            ):
                candidates.append(obj)
    lock_counterparty_unps(session, {(obj.unp or "").strip() for obj in candidates})
    for obj in candidates:
        unp = (obj.unp or "").strip()
        ids = list(session.scalars(select(Counterparty.id).where(
            func.trim(Counterparty.unp) == unp, Counterparty.is_active.is_(True),
            Counterparty.id != obj.id if obj.id is not None else True,
        )))
        conflicts: list[int] = []
        for row_id in ids:
            existing = session.get(Counterparty, row_id)
            if existing is not None:
                state = inspect(existing)
                # Только реальные pending changes отменяют DB-совпадение:
                # неизменённый identity-map объект может быть устаревшим.
                if existing in session.deleted or (
                    state.attrs.is_active.history.has_changes() and existing.is_active is False
                ) or (
                    state.attrs.unp.history.has_changes() and (existing.unp or "").strip() != unp
                ):
                    continue
            conflicts.append(row_id)
        pending_duplicate = any(
            other is not obj and (other.unp or "").strip() == unp for other in candidates
        )
        if conflicts or pending_duplicate:
            raise CounterpartyUnpConflict(conflicts)
    for parent_id in sorted(parents):
        parent = session.get(Counterparty, parent_id)
        if parent is not None and parent not in session.deleted and parent not in session.new:
            # Изменённый Counterparty уже получит новую version_id при этом flush.
            if not session.is_modified(parent, include_collections=False):
                parent.revision += 1


class Sku(Base):
    """Единица номенклатуры (товарная позиция) — мастер-данные (golden record).

    ERP — система-источник номенклатуры; код — natural key (не зависит от 1С). «Горячие»
    поля, нужные продавцу/расчёту в момент сделки (вес, ТН ВЭД, срок годности) — типизированные
    колонки; длинный хвост характеристик — в ``attributes`` JSONB (концепция §4.3). Транзакционные
    данные (партии, landed cost, остатки) НЕ здесь — читаются через фасады ядра (CQRS, §6).
    """

    __tablename__ = "sku"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(64), unique=True)
    title: Mapped[str] = mapped_column(String(255))
    unit: Mapped[str] = mapped_column(String(16), default="шт", server_default="шт")
    # группа (категория) номенклатуры — ссылка на иерархический справочник (public)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("ref_nomenclature_category.id"))
    # «горячие» поля (M4): вес/объём для распределения фрахта, ТН ВЭД для пошлины (→ landed cost),
    # НДС-код (свой ∨ наследуется от группы), срок годности в днях для FEFO-алерта (<1 года).
    # Nullable — заполняются по мере данных.
    weight_kg: Mapped[float | None] = mapped_column()
    volume_m3: Mapped[float | None] = mapped_column()  # объём, м³ — разнесение фрахта по объёму
    tnved_code: Mapped[str | None] = mapped_column(String(16))  # код ТН ВЭД (пошлина из справочника)
    vat_code: Mapped[str | None] = mapped_column(String(16))  # свой код НДС (→ ref_vat_rate); None → от группы
    shelf_life_days: Mapped[int | None] = mapped_column()  # срок годности; None — бессрочно
    is_active: Mapped[bool] = mapped_column(default=True, server_default="true")  # архив, не удаление
    # переменные характеристики (цвет/размер упаковки/палета/тех.параметры) — JSONB, не EAV;
    # фасетный поиск млн+ SKU — через внешний search-движок.
    attributes: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    # происхождение по полям (field-level provenance, M2) — единый слой с Counterparty.
    provenance: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")


class CatalogSourceIdentity(Base):
    """Scoped incoming identity; held rows deliberately have no native target."""

    __tablename__ = "catalog_source_identity"
    __table_args__ = (
        UniqueConstraint("namespace", "entity", "source_guid", name="uq_catalog_source_identity"),
        CheckConstraint("kind IN ('sku','group','counterparty')", name="ck_catalog_source_kind"),
        CheckConstraint(
            "(sku_id IS NULL AND group_id IS NULL AND counterparty_id IS NULL) OR "
            "(kind='sku' AND sku_id IS NOT NULL AND group_id IS NULL AND counterparty_id IS NULL) OR "
            "(kind='group' AND group_id IS NOT NULL AND sku_id IS NULL AND counterparty_id IS NULL) OR "
            "(kind='counterparty' AND counterparty_id IS NOT NULL AND sku_id IS NULL AND group_id IS NULL)",
            name="ck_catalog_source_target",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    namespace: Mapped[str] = mapped_column(String(64))
    entity: Mapped[str] = mapped_column(String(128))
    source_guid: Mapped[str] = mapped_column(String(36))
    kind: Mapped[str] = mapped_column(String(16))
    sku_id: Mapped[int | None] = mapped_column(ForeignKey("sku.id", ondelete="RESTRICT"))
    group_id: Mapped[int | None] = mapped_column(ForeignKey("ref_nomenclature_category.id", ondelete="RESTRICT"))
    counterparty_id: Mapped[int | None] = mapped_column(ForeignKey("counterparty.id", ondelete="RESTRICT"))
    source_sha: Mapped[str] = mapped_column(String(64))
    revision_no: Mapped[int] = mapped_column()
    target_sha: Mapped[str | None] = mapped_column(String(64))
    holds: Mapped[list] = mapped_column(JSON)


class CatalogSourceRevision(Base):
    """Exact observed source text, never a reconstructed full source entity."""

    __tablename__ = "catalog_source_revision"
    __table_args__ = (
        UniqueConstraint("identity_id", "revision_no", name="uq_catalog_source_revision"),
        CheckConstraint("revision_no > 0", name="ck_catalog_source_revision_positive"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    identity_id: Mapped[int] = mapped_column(ForeignKey("catalog_source_identity.id", ondelete="RESTRICT"), index=True)
    revision_no: Mapped[int] = mapped_column()
    source_sha: Mapped[str] = mapped_column(String(64))
    data_version: Mapped[str] = mapped_column(String(255))
    previous_sha: Mapped[str | None] = mapped_column(String(64))
    # Text preserves original decimal lexemes rather than JSON/float coercion.
    source_text: Mapped[str] = mapped_column(Text)
    target_sha: Mapped[str | None] = mapped_column(String(64))
    holds: Mapped[list] = mapped_column(JSON)
    actor: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class User(Base):
    """Пользователь системы, связанный с сотрудником HR и identity в Keycloak."""

    __tablename__ = "app_user"
    __table_args__ = (
        CheckConstraint("deal_visibility IN ('all', 'own')", name="deal_visibility"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(128), unique=True)
    full_name: Mapped[str] = mapped_column(String(255))
    email: Mapped[str | None] = mapped_column(String(255), unique=True)
    # Мягкая ссылка: ядро не должно иметь FK-зависимость от опционального HR-модуля.
    employee_id: Mapped[int | None] = mapped_column(unique=True)
    department: Mapped[str | None] = mapped_column(String(128))
    role: Mapped[str | None] = mapped_column(String(64))
    # Независимо от рабочей роли: сервер читает актуальный scope на каждом запросе.
    deal_visibility: Mapped[str] = mapped_column(String(8), default="all", server_default="all")
    # При первичном приглашении здесь не ставятся рабочие отдел/роль. Они
    # остаются ожидаемыми до отдельного подтверждения руководителя; реальная
    # роль пользователя в этот момент — только ``onboarding``.
    expected_department: Mapped[str | None] = mapped_column(String(128))
    expected_role: Mapped[str | None] = mapped_column(String(64))
    keycloak_user_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(24), default="active", server_default="active")
    invited_at: Mapped[datetime | None] = mapped_column(DateTime)


class IdentityInvitationRequest(Base):
    """Надёжный журнал однократной отправки приглашения сотруднику.

    Запись создаётся и фиксируется *до* вызова Keycloak. Поэтому после сетевой
    ошибки автоматизация не повторяет потенциально уже отправленное письмо:
    запрос остаётся в состоянии ``sending``/``failed`` до отдельной сверки.
    Один сотрудник может иметь только одну автоматическую заявку; явная
    повторная отправка будет отдельной контролируемой операцией.
    """

    __tablename__ = "identity_invitation_request"

    id: Mapped[int] = mapped_column(primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    # Мягкие ссылки: shared kernel не создаёт зависимость от HR-модуля.
    employee_id: Mapped[int] = mapped_column(unique=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"), unique=True)
    username: Mapped[str] = mapped_column(String(128))
    email: Mapped[str] = mapped_column(String(255))
    department: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(128))
    # sending — внешний эффект возможен, повторять автоматически нельзя;
    # sent — CRM и Keycloak согласованы; failed — требуется ручная сверка.
    status: Mapped[str] = mapped_column(String(24), default="sending", server_default="sending")
    keycloak_user_id: Mapped[str | None] = mapped_column(String(64))
    error_code: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)


class IdentityAccessActivationRequest(Base):
    """Неавтоматическая активация рабочего доступа после onboarding.

    Как и приглашение, намерение фиксируется до вызова Keycloak. Любой
    неоднозначный внешний результат остаётся для ручной сверки: endpoint не
    повторяет изменение ролей автоматически.
    """

    __tablename__ = "identity_access_activation_request"

    id: Mapped[int] = mapped_column(primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), unique=True)
    employee_id: Mapped[int] = mapped_column(unique=True)
    expected_department: Mapped[str] = mapped_column(String(128))
    expected_role: Mapped[str] = mapped_column(String(64))
    actor: Mapped[str] = mapped_column(String(128))
    # sending — внешнее изменение ролей могло начаться; failed — нужна ручная
    # сверка Keycloak, succeeded — local и Keycloak подтверждённо согласованы.
    status: Mapped[str] = mapped_column(String(24), default="sending", server_default="sending")
    error_code: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
    activated_at: Mapped[datetime | None] = mapped_column(DateTime)


class IntakeIdentity(Base):
    """One external business enquiry; deliveries may arrive through several channels."""

    __tablename__ = "intake_identity"
    __table_args__ = (UniqueConstraint("namespace", "source_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    namespace: Mapped[str] = mapped_column(String(64))
    source_id: Mapped[str] = mapped_column(String(256))
    # Soft reference: the shared kernel does not depend on the optional leads schema.
    lead_id: Mapped[int | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class IntakeReceipt(Base):
    """Durable inbox. queued is transport acknowledgement, never lead delivery."""

    __tablename__ = "intake_receipt"
    __table_args__ = (
        UniqueConstraint("namespace", "delivery_id"),
        CheckConstraint("status IN ('queued', 'delivered', 'failed')", name="intake_status"),
        CheckConstraint(
            "status != 'delivered' OR delivered_at IS NOT NULL", name="intake_delivered_at"
        ),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    identity_id: Mapped[int] = mapped_column(ForeignKey("intake_identity.id"), index=True)
    namespace: Mapped[str] = mapped_column(String(64))
    delivery_id: Mapped[str] = mapped_column(String(256))
    payload_sha256: Mapped[str] = mapped_column(String(64))
    # Normalized text/provenance only; file bytes never enter the database or outbox.
    payload: Mapped[dict] = mapped_column(JSON)
    files: Mapped[list] = mapped_column(JSON, default=list, server_default="[]")
    status: Mapped[str] = mapped_column(String(16), default="queued", server_default="queued")
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime)


class OutboxEvent(Base):
    """Журнал доменных событий (transactional outbox).

    Пишется в одной транзакции с изменением состояния (гарантия at-least-once);
    relay доставляет подписчикам и проставляет ``processed_at`` (часть 3).
    Это инфраструктурная таблица ядра.
    """

    __tablename__ = "outbox_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_type: Mapped[str] = mapped_column(String(128))
    version: Mapped[int] = mapped_column(default=1, server_default="1")
    payload: Mapped[dict] = mapped_column(JSON)
    # PG stamped only for a tagged win envelope; NULL for legacy and SQLite.
    born_root_xid: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    processed_at: Mapped[datetime | None] = mapped_column(DateTime)


class Approval(Base):
    """Запрос на согласование (human-in-the-loop).

    Долгоживущий: висит в БД в ожидании решения человека, переживает рестарт.
    Маршрутизируется по роли (`route`), эскалируется по таймеру (`due_at`).
    Это инфраструктурная таблица ядра (часть 4).
    """

    __tablename__ = "approval"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(64))
    entity_ref: Mapped[str] = mapped_column(String(64))  # например "deal:7"
    subject: Mapped[str] = mapped_column(String(255))
    route: Mapped[str] = mapped_column(String(64))  # роль-согласующий
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    requested_by: Mapped[str] = mapped_column(String(128), default="", server_default="")
    decided_by: Mapped[str | None] = mapped_column(String(128))
    reason: Mapped[str | None] = mapped_column(String(255))
    escalation_level: Mapped[int] = mapped_column(default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    due_at: Mapped[datetime | None] = mapped_column(DateTime)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)


class AuditLog(Base):
    """Неизменяемый журнал аудита — проекция доменных событий (append-only, часть 5)."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    actor: Mapped[str] = mapped_column(String(200), default="", server_default="")
    action: Mapped[str] = mapped_column(String(128))
    entity_ref: Mapped[str] = mapped_column(String(64), default="", server_default="")
    detail: Mapped[dict] = mapped_column(JSON)
