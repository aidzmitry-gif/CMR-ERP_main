"""Keep the saved service snapshot when an expense allocation is corrected."""

from alembic import op

revision = "0381"
down_revision = "0380"
branch_labels = None
depends_on = None


def _replace_guard(retain_previous: bool) -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    load_previous = """
        SELECT r.document::jsonb INTO previous
        FROM procurement.additional_expense_revision r
        WHERE r.expense_id = NEW.expense_id AND r.version = NEW.version - 1;

        IF previous - ARRAY['expense_lines','receipt_lines','registration']
                = doc - ARRAY['expense_lines','receipt_lines','registration']
            AND (previous->'registration') - allocation_keys = (doc->'registration') - allocation_keys
            AND previous->'registration'->>'supplier_id' = NEW.document->'registration'->>'supplier_id'
            AND previous->'registration'->>'contract_id' = NEW.document->'registration'->>'contract_id'
            AND jsonb_typeof(previous->'expense_lines') = 'array' THEN
            previous_lines := previous->'expense_lines';
        END IF;
    """ if retain_previous else ""
    check_id = "OR input_line->>'supplier_service_id' !~ '^[1-9][0-9]*$'" if retain_previous else ""
    check_previous = """
            SELECT item INTO previous_line FROM jsonb_array_elements(previous_lines) AS line(item)
            WHERE item - ARRAY['supplier_service','inventory_allocation']
                    = service_line - ARRAY['supplier_service','inventory_allocation']
                AND item->'supplier_service'->'id' = service_line->'supplier_service_id';
            IF FOUND THEN
                IF service_line->'supplier_service' IS DISTINCT FROM previous_line->'supplier_service'
                    OR EXISTS (
                        SELECT 1 FROM unnest(ARRAY['id','version','unit_id']) AS field(key)
                        WHERE input_line->'supplier_service'->>field.key
                            IS DISTINCT FROM previous_line->'supplier_service'->>field.key
                    ) THEN
                    RAISE EXCEPTION 'Primary expense service snapshot must match the previous revision';
                END IF;
                CONTINUE;
            END IF;
    """ if retain_previous else ""
    op.execute(f"""
        CREATE OR REPLACE FUNCTION procurement.guard_expense_service_snapshot() RETURNS trigger
        LANGUAGE plpgsql AS $guard$
        DECLARE
            input_line json;
            service_line jsonb;
            doc jsonb := NEW.document::jsonb;
            previous jsonb;
            previous_line jsonb;
            previous_lines jsonb := '[]'::jsonb;
            allocation_keys text[] := ARRAY['expense_article_id','expense_articles_by_line','period_allocations_by_line'];
        BEGIN
            IF jsonb_typeof(doc->'expense_lines') IS DISTINCT FROM 'array' THEN RETURN NEW; END IF;
            {load_previous}
            FOR input_line IN SELECT item FROM json_array_elements(NEW.document->'expense_lines') AS line(item)
                              WHERE item::jsonb ?| ARRAY['supplier_service_id','supplier_service']
            LOOP
                service_line := input_line::jsonb;
                IF jsonb_typeof(service_line->'supplier_service_id') IS DISTINCT FROM 'number' {check_id} THEN
                    RAISE EXCEPTION 'Primary expense service snapshot requires a service ID';
                END IF;
                {check_previous}
                PERFORM 1 FROM procurement.additional_expense_document d
                JOIN procurement.supplier_service s ON s.organization_id=d.organization_id
                JOIN public.ref_unit u ON u.id=s.unit_id
                WHERE d.id=NEW.expense_id AND s.id::text=service_line->>'supplier_service_id'
                  AND s.supplier_id::text=doc->'registration'->>'supplier_id'
                  AND s.is_active AND u.is_active
                  AND service_line->'supplier_service'=jsonb_build_object(
                      'id',s.id,'code',s.code,'title',s.title,'version',s.version,
                      'unit_id',u.id,'unit_code',u.code,'unit_title',u.title)
                FOR SHARE OF s,u;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Primary expense service snapshot does not match the supplier directory';
                END IF;
            END LOOP;
            RETURN NEW;
        END $guard$;
    """)


def upgrade() -> None:
    _replace_guard(retain_previous=True)


def downgrade() -> None:
    _replace_guard(retain_previous=False)
