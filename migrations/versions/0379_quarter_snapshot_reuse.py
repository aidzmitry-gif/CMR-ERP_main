"""Reuse the decoded quarter snapshot within each integrity check."""

from alembic import op

revision = "0379"
down_revision = "0378"
branch_labels = None
depends_on = None

POSTING = "accounting.validate_quarter_posting_packet(integer)"
FINALIZATION = "accounting.validate_quarter_finalization(integer)"
SNAPSHOT_CAST = "q.snapshot::jsonb"
DECLARATION = "DECLARE q accounting.financial_quarter_close_receipt;"
DECODED_DECLARATION = "DECLARE quarter_snapshot jsonb;\n" + DECLARATION.removeprefix("DECLARE ")
DEPRECIATION_PATCH = (
    "accounting.verify_quarter_depreciation(q, month_code, reviewed);",
    "accounting.verify_closing_depreciation(q.organization_id, q.actor, month_code, reviewed,\n"
    "        q.command::jsonb->'automatic_evidence', quarter_snapshot->'depreciation_postings');",
    1,
)


def _snapshot_patches(indent, basis_select, references):
    return (
        (SNAPSHOT_CAST, "quarter_snapshot", references),
        (DECLARATION, DECODED_DECLARATION, 1),
        (
            basis_select,
            f"{indent}quarter_snapshot := {SNAPSHOT_CAST};\n{basis_select}",
            1,
        ),
    )


PATCHES = (
    (POSTING, (
        *_snapshot_patches("  ", "  SELECT * INTO basis FROM accounting.period_root_basis", 8),
        DEPRECIATION_PATCH,
    )),
    (FINALIZATION, _snapshot_patches(
        "    ", "    SELECT * INTO STRICT basis FROM accounting.period_root_basis", 7,
    )),
)


def _apply(bind, signature, patches):
    definition = bind.exec_driver_sql(f"SELECT pg_get_functiondef('{signature}'::regprocedure)").scalar_one()
    for old, new, count in patches:
        if definition.count(old) != count:
            raise RuntimeError(f"Unexpected definition of {signature}: {old}")
        definition = definition.replace(old, new)
    bind.exec_driver_sql(definition, execution_options={"no_parameters": True})


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for signature, patches in PATCHES:
            _apply(bind, signature, patches)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        for signature, patches in reversed(PATCHES):
            _apply(bind, signature, ((new, old, count) for old, new, count in reversed(patches)))
