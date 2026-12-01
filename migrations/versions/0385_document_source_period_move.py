"""Preserve source document lineage when a correction crosses archive periods."""

import sqlalchemy as sa
from alembic import op

revision = "0385"
down_revision = "0384"
branch_labels = None
depends_on = None


_GUARDS = """
CREATE FUNCTION guard_document_source_move() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    old_revision document_source_revision;
    new_revision document_source_revision;
    observed timestamp;
BEGIN
    IF TG_OP <> 'INSERT' THEN RAISE EXCEPTION 'DOCUMENT_SOURCE_APPEND_ONLY'; END IF;
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'DOCUMENT_ISOLATION_REQUIRED';
    END IF;

    SELECT * INTO old_revision FROM document_source_revision WHERE id=NEW.previous_revision_id;
    SELECT * INTO new_revision FROM document_source_revision WHERE id=NEW.next_revision_id;
    IF old_revision.id IS NULL OR new_revision.id IS NULL OR old_revision.namespace=new_revision.namespace THEN
        RAISE EXCEPTION 'DOCUMENT_MOVE_IDENTITY';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('document:'||least(old_revision.namespace,new_revision.namespace),0));
    PERFORM pg_advisory_xact_lock(hashtextextended('document:'||greatest(old_revision.namespace,new_revision.namespace),0));

    observed := (new_revision.source_text::json->>'Date')::timestamp;
    IF new_revision.revision_no<>1 OR old_revision.organization_sha256<>new_revision.organization_sha256
       OR old_revision.entity<>new_revision.entity OR old_revision.source_guid<>new_revision.source_guid
       OR old_revision.source_scope<>'BOUND_ORGANIZATION' OR new_revision.source_scope<>old_revision.source_scope
       OR NOT (new_revision.holds::jsonb @> old_revision.holds::jsonb)
       OR (observed >= old_revision.period_start AND observed < old_revision.period_end) THEN
        RAISE EXCEPTION 'DOCUMENT_MOVE_SCOPE';
    END IF;
    IF EXISTS (
        SELECT 1 FROM document_source_revision r
        WHERE r.entity=old_revision.entity AND r.source_guid=old_revision.source_guid
          AND ((r.namespace=old_revision.namespace AND
                (r.revision_no>old_revision.revision_no OR r.data_version=new_revision.data_version))
               OR (r.namespace=new_revision.namespace AND r.revision_no>new_revision.revision_no))
    ) THEN
        RAISE EXCEPTION 'DOCUMENT_MOVE_STALE';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER immutable_document_source_move BEFORE INSERT OR UPDATE OR DELETE
    ON document_source_move FOR EACH ROW EXECUTE FUNCTION guard_document_source_move();
CREATE TRIGGER no_truncate_document_source_move BEFORE TRUNCATE
    ON document_source_move FOR EACH STATEMENT EXECUTE FUNCTION guard_document_source_move();

CREATE FUNCTION reject_moved_document_source() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- The existing archive insert trigger acquires the namespace lock first.
    IF EXISTS (
        SELECT 1 FROM document_source_revision r
        JOIN document_source_move m ON m.previous_revision_id=r.id
        WHERE r.namespace=NEW.namespace AND r.entity=NEW.entity AND r.source_guid=NEW.source_guid
    ) THEN
        RAISE EXCEPTION 'DOCUMENT_SOURCE_MOVED';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER reject_moved_document_source BEFORE INSERT ON document_source_revision
    FOR EACH ROW EXECUTE FUNCTION reject_moved_document_source();
"""


def upgrade():
    op.create_table(
        "document_source_move",
        sa.Column("previous_revision_id", sa.Integer(), sa.ForeignKey("document_source_revision.id"),
                  primary_key=True, autoincrement=False),
        sa.Column("next_revision_id", sa.Integer(), sa.ForeignKey("document_source_revision.id"),
                  nullable=False, unique=True),
        sa.CheckConstraint("previous_revision_id < next_revision_id", name="document_source_move_forward"),
    )
    if op.get_context().dialect.name == "postgresql":
        op.execute(_GUARDS)


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("""
            DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM document_source_move) THEN
                    RAISE EXCEPTION 'DOCUMENT_SOURCE_MOVES_REQUIRE_EXPLICIT_ROLLBACK';
                END IF;
            END $$;
            DROP TRIGGER reject_moved_document_source ON document_source_revision;
            DROP FUNCTION reject_moved_document_source();
        """)
    op.drop_table("document_source_move")
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP FUNCTION guard_document_source_move()")
