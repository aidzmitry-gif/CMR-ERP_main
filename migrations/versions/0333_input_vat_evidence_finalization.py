"""Complete pending input VAT evidence while preserving original reversal receipts."""

from alembic import op

revision = "0333"
down_revision = "0332"
branch_labels = None
depends_on = None

SCHEMA_CHANGES = """
ALTER TABLE accounting.input_vat_register_entry
    ADD COLUMN finalizes_id integer,
    ADD CONSTRAINT fk_input_vat_register_finalizes FOREIGN KEY (finalizes_id)
        REFERENCES accounting.input_vat_register_entry(id),
    ADD CONSTRAINT uq_input_vat_register_finalization UNIQUE (finalizes_id),
    DROP CONSTRAINT uq_input_vat_register_line;
CREATE UNIQUE INDEX uq_input_vat_register_initial
    ON accounting.input_vat_register_entry(organization_id, entry_id, line_id)
    WHERE finalizes_id IS NULL;
"""

FINALIZATION_GUARD = """
CREATE FUNCTION accounting.guard_input_vat_finalization() RETURNS trigger
LANGUAGE plpgsql AS $finalization$
DECLARE
    prior accounting.input_vat_register_entry;
    deduction_pending boolean;
    eschf_pending boolean;
BEGIN
    IF NEW.finalizes_id IS NULL THEN
        IF NEW.command::jsonb ? 'finalizes_id' THEN
            RAISE EXCEPTION 'Input VAT command does not match its finalization reference';
        END IF;
        RETURN NEW;
    END IF;

    PERFORM 1 FROM accounting.organization WHERE id = NEW.organization_id FOR NO KEY UPDATE;
    SELECT * INTO prior FROM accounting.input_vat_register_entry WHERE id = NEW.finalizes_id;
    IF NOT FOUND OR prior.finalizes_id IS NOT NULL
       OR (NEW.organization_id, NEW.entry_id, NEW.line_id, NEW.tax_period, NEW.invoice_reference)
          IS DISTINCT FROM (prior.organization_id, prior.entry_id, prior.line_id, prior.tax_period, prior.invoice_reference)
       OR NEW.command->>'finalizes_id' IS DISTINCT FROM prior.id::text
       OR coalesce(length(btrim(NEW.evidence)), 0) < 10 THEN
        RAISE EXCEPTION 'Input VAT finalization requires the same pending source and explicit evidence';
    END IF;
    deduction_pending := prior.deduction_status IN ('not_assessed', 'pending');
    eschf_pending := prior.eschf_status IN ('not_provided', 'pending');
    IF NOT (deduction_pending OR eschf_pending)
       OR NEW.deduction_status IN ('not_assessed', 'pending')
       OR NEW.eschf_status IN ('not_provided', 'pending')
       OR (NOT deduction_pending AND (NEW.deduction_status, NEW.right_basis)
                    IS DISTINCT FROM (prior.deduction_status, prior.right_basis))
       OR (NOT eschf_pending AND (NEW.eschf_status, NEW.eschf_identifier)
                    IS DISTINCT FROM (prior.eschf_status, prior.eschf_identifier)) THEN
        RAISE EXCEPTION 'Input VAT finalization must resolve outstanding evidence and preserve accepted decisions';
    END IF;
    IF EXISTS (
        SELECT 1 FROM accounting.period
         WHERE organization_id = NEW.organization_id AND closed
           AND month IN (prior.tax_period, to_char(prior.posting_date, 'YYYY-MM'))
    ) THEN
        RAISE EXCEPTION 'Input VAT finalization requires open tax and posting periods';
    END IF;
    RETURN NEW;
END;
$finalization$;

CREATE TRIGGER guard_input_vat_finalization
    BEFORE INSERT ON accounting.input_vat_register_entry
    FOR EACH ROW EXECUTE FUNCTION accounting.guard_input_vat_finalization();
"""

# Reversal receipts bind to the immutable registrations present at posting.
# Current treatment for their signed totals is resolved separately on reads.
REVERSAL_JOINS = {
    "accounting.period_expense_reversal_basis(integer,integer,integer)": (
        ("v.line_id=l.id AND v.entry_id=l.entry_id AND v.organization_id=org", "v"),
    ),
    "accounting.verify_period_expense_reversal(integer)": (
        ("new_v.entry_id=target AND new_v.line_id=reversed.id", "new_v"),
    ),
    "accounting.verify_pool_expense_reversal_structure(integer)": (
        ("v.entry_id=r.original_entry_id AND v.organization_id=r.organization_id", "v"),
        ("new_v.line_id=n.id AND new_v.entry_id=target", "new_v"),
    ),
}


def _patch_reversal_joins(bind, *, reverse=False):
    for function, joins in REVERSAL_JOINS.items():
        definition = bind.exec_driver_sql(f"SELECT pg_get_functiondef('{function}'::regprocedure)").scalar_one()
        for original, alias in joins:
            scoped = f"{original} AND {alias}.finalizes_id IS NULL"
            old, new = (scoped, original) if reverse else (original, scoped)
            if definition.count(old) != 1:
                raise RuntimeError(f"Unexpected VAT reversal register join in {function}: {old}")
            definition = definition.replace(old, new, 1)
        bind.exec_driver_sql(definition, execution_options={"no_parameters": True})


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.exec_driver_sql(SCHEMA_CHANGES, execution_options={"no_parameters": True})
    bind.exec_driver_sql(FINALIZATION_GUARD, execution_options={"no_parameters": True})
    _patch_reversal_joins(bind)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.exec_driver_sql("LOCK TABLE accounting.input_vat_register_entry IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("""
        SELECT EXISTS (SELECT 1 FROM accounting.input_vat_register_entry WHERE finalizes_id IS NOT NULL)
    """).scalar_one():
        raise RuntimeError("Input VAT downgrade would lose immutable finalization records")
    _patch_reversal_joins(bind, reverse=True)
    bind.exec_driver_sql("""
        DROP TRIGGER guard_input_vat_finalization ON accounting.input_vat_register_entry;
        DROP FUNCTION accounting.guard_input_vat_finalization();
        DROP INDEX accounting.uq_input_vat_register_initial;
        ALTER TABLE accounting.input_vat_register_entry
            DROP COLUMN finalizes_id,
            ADD CONSTRAINT uq_input_vat_register_line UNIQUE (organization_id, entry_id, line_id);
    """, execution_options={"no_parameters": True})
