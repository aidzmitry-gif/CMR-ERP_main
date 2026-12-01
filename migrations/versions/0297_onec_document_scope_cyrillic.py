"""Recognize Russian 1C document names even in a PostgreSQL C locale."""
from alembic import op

revision = "0297"
down_revision = "0296"
branch_labels = None
depends_on = None

_original = "^Document_[[:alnum:]_]+$"
# Explicit characters keep validation independent of locale-specific range ordering.
_letters = "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"
_expanded = f"^Document_[[:alnum:]_{_letters}{_letters.upper()}]+$"


def _replace(old, new):
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(f"""
        DO $patch$
        DECLARE definition text := pg_get_functiondef('public.guard_document_source_revision()'::regprocedure);
        BEGIN
          IF cardinality(string_to_array(definition, '{old}')) <> 2 THEN
            RAISE EXCEPTION 'Unexpected source revision validator';
          END IF;
          EXECUTE replace(definition, '{old}', '{new}');
        END $patch$;
    """)


def upgrade():
    _replace(_original, _expanded)


def downgrade():
    _replace(_expanded, _original)
