"""Allocate expense rows using measured packed volume in immutable receipt lines."""

from alembic import op

revision = "0259"
down_revision = "0258"
branch_labels = None
depends_on = None

VOLUME_FIELD = "measured_packed_unit_volume_mm3"
BASIS_GUARD = "NOT IN ('direct','quantity','received_value','weight','equal','manual')"
VOLUME_GUARD = "NOT IN ('direct','quantity','received_value','weight','volume','equal','manual')"
MASS_WEIGHT = "WHEN 'weight' THEN l.quantity * (source.item #>> '{lot_metadata,measured_packed_unit_mass_g}')::numeric"
MEASURE_WEIGHTS = MASS_WEIGHT + f"\n                WHEN 'volume' THEN l.quantity * (source.item #>> '{{lot_metadata,{VOLUME_FIELD}}}')::numeric"
MISSING_BASIS = "WHEN EXISTS (SELECT 1 FROM evidence WHERE weight IS NULL OR weight<=0)"
MISSING_VOLUME = """WHEN EXISTS (SELECT 1 FROM evidence WHERE basis='volume' AND (weight IS NULL OR weight<=0))
          THEN (SELECT jsonb_build_object('error',format(
              'Measured packed volume is missing from receipt %s, version %s, line %s',receipt_id,version,line_number))
              FROM evidence WHERE basis='volume' AND (weight IS NULL OR weight<=0)
              ORDER BY receipt_id,version,line_number LIMIT 1)
        """ + MISSING_BASIS
PLAN = "accounting.itemized_inventory_plan(integer,integer,integer)"


def _replace(function: str, old: str, new: str) -> None:
    op.execute(f"""
        DO $change$
        DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
        BEGIN
            IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
                RAISE EXCEPTION 'Unexpected expense volume allocation SQL definition';
            END IF;
            EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
        END $change$;
    """)


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(f"""
        CREATE FUNCTION procurement.receipt_volume_measurements_valid(doc json) RETURNS boolean
        LANGUAGE sql IMMUTABLE AS $measurement$
            SELECT NOT EXISTS (
                SELECT 1 FROM json_array_elements(doc->'items') AS s(item)
                CROSS JOIN LATERAL (SELECT s.item #> '{{lot_metadata,{VOLUME_FIELD}}}' AS volume) m
                WHERE m.volume IS NOT NULL AND json_typeof(m.volume)<>'null' AND NOT CASE
                    WHEN json_typeof(m.volume)='number' AND m.volume::text ~ '^[1-9][0-9]{{0,18}}$'
                    THEN m.volume::text::numeric<=9223372036854775807
                    ELSE false
                END
            )
        $measurement$;
        ALTER TABLE procurement.receipt_revision ADD CONSTRAINT valid_packed_unit_volume
          CHECK (procurement.receipt_volume_measurements_valid(document));
    """)
    _replace("procurement.inventory_expense_rows_valid(jsonb)", BASIS_GUARD, VOLUME_GUARD)
    _replace(PLAN, MASS_WEIGHT, MEASURE_WEIGHTS)
    _replace(PLAN, MISSING_BASIS, MISSING_VOLUME)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(f"""
        LOCK TABLE procurement.receipt_revision, procurement.additional_expense_revision IN ACCESS EXCLUSIVE MODE;
        DO $history$ BEGIN
            IF EXISTS (SELECT 1 FROM procurement.receipt_revision
                WHERE jsonb_path_exists(document::jsonb,'$.items[*].lot_metadata.{VOLUME_FIELD}'))
            OR EXISTS (SELECT 1 FROM procurement.additional_expense_revision
                WHERE jsonb_path_exists(document::jsonb,'$.expense_lines[*].inventory_allocation ? (@.basis == "volume")'))
            THEN RAISE EXCEPTION 'Cannot downgrade with expense volume history'; END IF;
        END $history$;
    """)
    _replace(PLAN, MISSING_VOLUME, MISSING_BASIS)
    _replace(PLAN, MEASURE_WEIGHTS, MASS_WEIGHT)
    _replace("procurement.inventory_expense_rows_valid(jsonb)", VOLUME_GUARD, BASIS_GUARD)
    op.execute("""
        ALTER TABLE procurement.receipt_revision DROP CONSTRAINT valid_packed_unit_volume;
        DROP FUNCTION procurement.receipt_volume_measurements_valid(json);
    """)
