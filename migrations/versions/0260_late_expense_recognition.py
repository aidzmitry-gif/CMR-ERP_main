"""Bind late primary expense dates, completeness and the posting to one decision."""

from alembic import op

revision = "0260"
down_revision = "0259"
branch_labels = None
depends_on = None

OLD_DATE = "left(r.document->>'operation_date', 7)"
REVIEWED_DATE = "left(coalesce(r.document #>> '{late_recognition,received_on}',r.document->>'operation_date'), 7)"
SOURCE_CHECK = "procurement.check_additional_expense(integer)"
POOL_CHECK = "accounting.verify_late_pool_package(integer)"
INCOMPLETE = "    RAISE EXCEPTION 'Additional expense completeness registration is missing or inconsistent';\n  END IF;"
REVIEWED_ENTRY = INCOMPLETE + """
  IF r.document::jsonb ? 'late_recognition' AND c.entry_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM accounting.entry e WHERE e.id=c.entry_id AND e.organization_id=h.organization_id
      AND e.source=c.source AND e.source_version=latest AND e.operation='inventory_late_cost'
      AND e.document_date=(r.document->>'document_date')::date
      AND e.operation_date=(r.document->>'operation_date')::date
      AND e.posting_date=(r.document #>> '{late_recognition,recognize_on}')::date
  ) THEN RAISE EXCEPTION 'Late expense entry must use its reviewed recognition and source dates'; END IF;"""
POOL_ENTRY = "SELECT * INTO e FROM accounting.entry WHERE id=p.late_entry_id;"
POOL_SOURCE = POOL_ENTRY + """
      PERFORM accounting.verify_pool_late_expense_recognition(p.id);"""


def _replace(function: str, old: str, new: str) -> None:
    op.execute(f"""
        DO $change$
        DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
        BEGIN
            IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
                RAISE EXCEPTION 'Unexpected expense recognition SQL definition';
            END IF;
            EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
        END $change$;
    """)


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        CREATE FUNCTION procurement.late_expense_recognition_valid(doc jsonb) RETURNS boolean
        LANGUAGE plpgsql IMMUTABLE AS $recognition$
        DECLARE determination jsonb := doc->'late_recognition';
                received date; recognized date; primary_on date; operation_on date;
        BEGIN
            IF determination IS NULL THEN RETURN true; END IF;
            IF jsonb_typeof(determination) IS DISTINCT FROM 'object'
                OR determination-ARRAY['kind','reason','received_on','recognize_on'] <> '{}'::jsonb
                OR determination->>'kind' IS DISTINCT FROM 'new_information'
                OR jsonb_typeof(determination->'reason') IS DISTINCT FROM 'string'
                OR char_length(regexp_replace(determination->>'reason','^[[:space:]]+|[[:space:]]+$','','g')) NOT BETWEEN 1 AND 700
                OR EXISTS (SELECT 1 FROM unnest(ARRAY[doc->'document_date',doc->'operation_date',
                    determination->'received_on',determination->'recognize_on']) AS d(value)
                    WHERE jsonb_typeof(d.value) IS DISTINCT FROM 'string' OR
                    coalesce(d.value #>> '{}','') !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$')
            THEN RETURN false; END IF;
            primary_on := (doc->>'document_date')::date;
            operation_on := (doc->>'operation_date')::date;
            received := (determination->>'received_on')::date;
            recognized := (determination->>'recognize_on')::date;
            RETURN primary_on<=received AND received<=recognized
                AND date_trunc('month',operation_on::timestamp)<date_trunc('month',received::timestamp)
                AND date_trunc('month',received::timestamp)=date_trunc('month',recognized::timestamp);
        EXCEPTION WHEN invalid_datetime_format OR datetime_field_overflow THEN RETURN false;
        END $recognition$;
        ALTER TABLE procurement.additional_expense_revision ADD CONSTRAINT valid_late_expense_recognition
          CHECK (procurement.late_expense_recognition_valid(document::jsonb));

        CREATE FUNCTION procurement.check_late_expense_receipt_timing() RETURNS trigger LANGUAGE plpgsql AS $timing$
        DECLARE first_known_month text; had_decision boolean;
        BEGIN
            IF (NEW.document #>> '{late_recognition,recognize_on}')::date
                 >(statement_timestamp() AT TIME ZONE 'Europe/Minsk')::date THEN
                RAISE EXCEPTION 'Late expense receipt and recognition must not be in the future';
            END IF;
            IF NEW.version>1 THEN
                SELECT min(left(coalesce(document #>> '{late_recognition,received_on}',document->>'operation_date'),7)),
                    bool_or(document::jsonb ? 'late_recognition')
                    INTO first_known_month,had_decision FROM procurement.additional_expense_revision
                    WHERE expense_id=NEW.expense_id AND version<NEW.version;
                IF (had_decision OR NEW.document::jsonb ? 'late_recognition')
                    AND left(coalesce(NEW.document #>> '{late_recognition,received_on}',NEW.document->>'operation_date'),7)
                        >first_known_month THEN
                    RAISE EXCEPTION 'A known expense cannot move to a later receipt month by editing its draft';
                END IF;
            END IF;
            RETURN NEW;
        END $timing$;
        -- The existing guard_additional_expense_revision serializes this book first.
        CREATE TRIGGER verify_late_expense_receipt_timing BEFORE INSERT ON procurement.additional_expense_revision
          FOR EACH ROW WHEN (NEW.version>1 OR NEW.document::jsonb ? 'late_recognition')
          EXECUTE FUNCTION procurement.check_late_expense_receipt_timing();

        CREATE FUNCTION accounting.verify_pool_late_expense_recognition(target integer) RETURNS void
        LANGUAGE plpgsql AS $pool$
        DECLARE p accounting.late_pool_package; e accounting.entry; matched record;
        BEGIN
            SELECT * INTO STRICT p FROM accounting.late_pool_package WHERE id=target;
            SELECT * INTO STRICT e FROM accounting.entry WHERE id=p.late_entry_id;
            FOR matched IN
                SELECT h.id, r.version, r.document::jsonb AS doc FROM procurement.additional_expense_document h
                JOIN LATERAL (SELECT document,version FROM procurement.additional_expense_revision
                  WHERE expense_id=h.id ORDER BY version DESC LIMIT 1) r ON true
                WHERE h.organization_id=e.organization_id AND r.document::jsonb ? 'late_recognition'
                  AND (e.source=('procurement:additional-expense:'||h.id)
                       OR h.id::text IN (p.preview->>'expense_id',p.calculation->>'expense_id')
                       OR to_jsonb(h.id) IN (p.preview->'expense_id',p.calculation->'expense_id'))
            LOOP
                IF e.source IS DISTINCT FROM ('procurement:additional-expense:'||matched.id)
                    OR e.source_version IS DISTINCT FROM matched.version
                    OR p.preview->>'expense_id' IS DISTINCT FROM matched.id::text
                    OR p.calculation->>'expense_id' IS DISTINCT FROM matched.id::text
                    OR p.calculation->>'source_version' IS DISTINCT FROM matched.version::text
                    OR p.calculation->'document' IS DISTINCT FROM matched.doc
                    OR NOT EXISTS (SELECT 1 FROM accounting.source_control c WHERE c.organization_id=e.organization_id
                      AND c.source=e.source AND c.version=matched.version AND c.entry_id=e.id)
                THEN RAISE EXCEPTION 'Late expense pool must resolve its exact source and recognition'; END IF;
                PERFORM procurement.check_additional_expense(matched.id);
            END LOOP;
        END $pool$;
    """)
    _replace(SOURCE_CHECK, OLD_DATE, REVIEWED_DATE)
    _replace(SOURCE_CHECK, INCOMPLETE, REVIEWED_ENTRY)
    _replace(POOL_CHECK, POOL_ENTRY, POOL_SOURCE)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE procurement.additional_expense_revision IN ACCESS EXCLUSIVE MODE;
        DO $history$ BEGIN
            IF EXISTS (SELECT 1 FROM procurement.additional_expense_revision WHERE document::jsonb ? 'late_recognition')
            THEN RAISE EXCEPTION 'Cannot downgrade with late expense recognition history'; END IF;
        END $history$;
    """)
    _replace(POOL_CHECK, POOL_SOURCE, POOL_ENTRY)
    _replace(SOURCE_CHECK, REVIEWED_ENTRY, INCOMPLETE)
    _replace(SOURCE_CHECK, REVIEWED_DATE, OLD_DATE)
    op.execute("""
        DROP FUNCTION accounting.verify_pool_late_expense_recognition(integer);
        DROP TRIGGER verify_late_expense_receipt_timing ON procurement.additional_expense_revision;
        DROP FUNCTION procurement.check_late_expense_receipt_timing();
        ALTER TABLE procurement.additional_expense_revision DROP CONSTRAINT valid_late_expense_recognition;
        DROP FUNCTION procurement.late_expense_recognition_valid(jsonb);
    """)
