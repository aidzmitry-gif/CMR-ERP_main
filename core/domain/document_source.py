"""Immutable, held observations of source documents; no native document binding."""

from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    func,
    literal,
    select,
)
from sqlalchemy.orm import Mapped, mapped_column

from core.db.base import Base


class DocumentSourceRevision(Base):
    __tablename__ = "document_source_revision"
    __table_args__ = (
        UniqueConstraint(
            "namespace", "entity", "source_guid", "revision_no", name="uq_document_source_revision"
        ),
        UniqueConstraint(
            "namespace", "entity", "source_guid", "data_version", name="uq_document_source_version"
        ),
        CheckConstraint("revision_no > 0", name="positive"),
        CheckConstraint("period_start < period_end", name="period"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    namespace: Mapped[str] = mapped_column(String(64))
    entity: Mapped[str] = mapped_column(String(128))
    source_guid: Mapped[str] = mapped_column(String(36))
    source_scope: Mapped[str] = mapped_column(String(48))
    revision_no: Mapped[int] = mapped_column()
    source_sha: Mapped[str] = mapped_column(String(64))
    data_version: Mapped[str] = mapped_column(String(255))
    previous_sha: Mapped[str | None] = mapped_column(String(64))
    source_text: Mapped[str] = mapped_column(Text)
    holds: Mapped[list[str]] = mapped_column(JSON)
    actor: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    organization_sha256: Mapped[str] = mapped_column(String(64))
    period_start: Mapped[datetime] = mapped_column(DateTime)
    period_end: Mapped[datetime] = mapped_column(DateTime)
    entity_scopes_sha256: Mapped[str] = mapped_column(String(64))
    entity_scopes_text: Mapped[str] = mapped_column(Text)


class DocumentSourceMove(Base):
    """Verified successor of a source revision whose date changed archive periods."""

    __tablename__ = "document_source_move"
    __table_args__ = (
        CheckConstraint("previous_revision_id < next_revision_id", name="document_source_move_forward"),
    )

    previous_revision_id: Mapped[int] = mapped_column(
        ForeignKey("document_source_revision.id"), primary_key=True, autoincrement=False,
    )
    next_revision_id: Mapped[int] = mapped_column(ForeignKey("document_source_revision.id"), unique=True)


def source_is_current_in_namespace(source):
    """Exclude a retired namespace for this identity, including its earlier revisions."""
    previous = DocumentSourceRevision.__table__.alias("moved_source")
    move = DocumentSourceMove.__table__
    return ~select(1).select_from(previous.join(move, previous.c.id == move.c.previous_revision_id)).where(
        previous.c.namespace == source.namespace,
        previous.c.entity == source.entity,
        previous.c.source_guid == source.source_guid,
    ).correlate(source).exists()


def previous_source_namespaces(source):
    """Follow moves through earlier periods even if the destination had further revisions."""
    revisions = DocumentSourceRevision.__table__
    previous = revisions.alias("archive_previous")
    successor = revisions.alias("archive_successor")
    move = DocumentSourceMove.__table__
    lineage = select(literal(source.namespace, type_=String(64)).label("namespace")).cte(
        "source_lineage", recursive=True,
    )
    lineage = lineage.union_all(
        select(previous.c.namespace)
        .select_from(lineage.join(successor, successor.c.namespace == lineage.c.namespace)
                     .join(move, move.c.next_revision_id == successor.c.id)
                     .join(previous, previous.c.id == move.c.previous_revision_id))
        .where(successor.c.entity == source.entity, successor.c.source_guid == source.source_guid)
    )
    return select(lineage.c.namespace).where(lineage.c.namespace != source.namespace)
