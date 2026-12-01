"""Keep pending output VAT evidence and its finalization as immutable records."""

from alembic import op

revision = "0332"
down_revision = "0331"
branch_labels = None
depends_on = None

SCHEMA_CHANGES = """
ALTER TABLE accounting.output_vat_register_entry
    ADD COLUMN finalizes_id integer,
    ADD CONSTRAINT fk_output_vat_register_finalizes FOREIGN KEY (finalizes_id)
        REFERENCES accounting.output_vat_register_entry(id),
    ADD CONSTRAINT uq_output_vat_register_finalization UNIQUE (finalizes_id),
    DROP CONSTRAINT uq_output_vat_register_line;
CREATE UNIQUE INDEX uq_output_vat_register_initial
    ON accounting.output_vat_register_entry(organization_id, entry_id, line_id)
    WHERE finalizes_id IS NULL;
"""

FINALIZATION_GUARD = """
CREATE FUNCTION accounting.guard_output_vat_finalization() RETURNS trigger
LANGUAGE plpgsql AS $finalization$
DECLARE
    prior accounting.output_vat_register_entry;
    treatment_pending boolean;
    eschf_pending boolean;
BEGIN
    IF NEW.finalizes_id IS NULL THEN
        IF NEW.command::jsonb ? 'finalizes_id' THEN
            RAISE EXCEPTION 'Output VAT command does not match its finalization reference';
        END IF;
        RETURN NEW;
    END IF;

    PERFORM 1 FROM accounting.organization WHERE id = NEW.organization_id FOR NO KEY UPDATE;
    SELECT * INTO prior FROM accounting.output_vat_register_entry WHERE id = NEW.finalizes_id;
    IF NOT FOUND OR prior.finalizes_id IS NOT NULL
       OR (NEW.organization_id, NEW.entry_id, NEW.line_id, NEW.tax_period, NEW.invoice_reference)
          IS DISTINCT FROM (prior.organization_id, prior.entry_id, prior.line_id, prior.tax_period, prior.invoice_reference)
       OR NEW.command->>'finalizes_id' IS DISTINCT FROM prior.id::text
       OR coalesce(length(btrim(NEW.evidence)), 0) < 10 THEN
        RAISE EXCEPTION 'Output VAT finalization requires the same pending source and explicit evidence';
    END IF;
    treatment_pending := prior.tax_treatment IN ('not_assessed', 'pending');
    eschf_pending := prior.eschf_status IN ('not_provided', 'pending');
    IF NOT (treatment_pending OR eschf_pending)
       OR NEW.tax_treatment IN ('not_assessed', 'pending')
       OR NEW.eschf_status IN ('not_provided', 'pending')
       OR (NOT treatment_pending AND (NEW.tax_treatment, NEW.treatment_basis, NEW.export_evidence)
                    IS DISTINCT FROM (prior.tax_treatment, prior.treatment_basis, prior.export_evidence))
       OR (NOT eschf_pending AND (NEW.eschf_status, NEW.eschf_identifier)
                    IS DISTINCT FROM (prior.eschf_status, prior.eschf_identifier)) THEN
        RAISE EXCEPTION 'Output VAT finalization must resolve outstanding evidence and preserve accepted decisions';
    END IF;
    IF EXISTS (
        SELECT 1 FROM accounting.period
         WHERE organization_id = NEW.organization_id AND closed
           AND month IN (prior.tax_period, to_char(prior.posting_date, 'YYYY-MM'))
    ) THEN
        RAISE EXCEPTION 'Output VAT finalization requires open tax and posting periods';
    END IF;
    RETURN NEW;
END;
$finalization$;

CREATE TRIGGER guard_output_vat_finalization
    BEFORE INSERT ON accounting.output_vat_register_entry
    FOR EACH ROW EXECUTE FUNCTION accounting.guard_output_vat_finalization();
"""

SOURCE_CHECK = "accounting.check_output_vat_register_source()"
RETURN_PATCHES = (
    ("IF NEW.command::jsonb IS DISTINCT FROM jsonb_build_object(",
     "IF (NEW.command::jsonb - 'finalizes_id') IS DISTINCT FROM jsonb_build_object("),
    ("AND r.id <> NEW.id AND r.side = 'credit'",
     "AND r.finalizes_id IS NULL AND r.line_id <> NEW.line_id AND r.side = 'credit'"),
)


def _patch_return_source(bind, *, reverse=False):
    definition = bind.exec_driver_sql(f"SELECT pg_get_functiondef('{SOURCE_CHECK}'::regprocedure)").scalar_one()
    for original, replacement in RETURN_PATCHES:
        old, new = (replacement, original) if reverse else (original, replacement)
        if definition.count(old) != 1:
            raise RuntimeError(f"Unexpected output VAT return validation: {old}")
        definition = definition.replace(old, new, 1)
    bind.exec_driver_sql(definition, execution_options={"no_parameters": True})


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.exec_driver_sql(SCHEMA_CHANGES, execution_options={"no_parameters": True})
    bind.exec_driver_sql(FINALIZATION_GUARD, execution_options={"no_parameters": True})
    _patch_return_source(bind)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.exec_driver_sql("LOCK TABLE accounting.output_vat_register_entry IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("""
        SELECT EXISTS (SELECT 1 FROM accounting.output_vat_register_entry WHERE finalizes_id IS NOT NULL)
    """).scalar_one():
        raise RuntimeError("Output VAT downgrade would lose immutable finalization records")
    _patch_return_source(bind, reverse=True)
    bind.exec_driver_sql("""
        DROP TRIGGER guard_output_vat_finalization ON accounting.output_vat_register_entry;
        DROP FUNCTION accounting.guard_output_vat_finalization();
        DROP INDEX accounting.uq_output_vat_register_initial;
        ALTER TABLE accounting.output_vat_register_entry
            DROP COLUMN finalizes_id,
            ADD CONSTRAINT uq_output_vat_register_line UNIQUE (organization_id, entry_id, line_id);
    """, execution_options={"no_parameters": True})
