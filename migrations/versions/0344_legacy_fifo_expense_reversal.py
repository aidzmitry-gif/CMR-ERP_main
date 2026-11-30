"""Use the verified FIFO reversal for legacy BYN inventory expense packages."""

from alembic import op

revision = "0344"
down_revision = "0343"
branch_labels = None
depends_on = None

VERIFIER = "accounting.verify_pool_expense_reversal_structure(integer)"
LEGACY_ALLOWED = "accounting.legacy_fifo_expense_reversal_allowed"
ITEMIZED_ONLY = "p.calculation #>> '{document,expense_scope}' IS DISTINCT FROM 'itemized_inventory'"
ITEMIZED_OR_LEGACY = f"({ITEMIZED_ONLY} AND NOT {LEGACY_ALLOWED}(p.id))"


def _change_scope(before, after):
    op.execute(f"""
      DO $patch$
      DECLARE definition text := pg_get_functiondef('{VERIFIER}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(definition,$old${before}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected FIFO expense reversal scope verification';
        END IF;
        EXECUTE replace(definition,$old${before}$old$,$new${after}$new$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(f"""
      CREATE FUNCTION {LEGACY_ALLOWED}(package_id integer) RETURNS boolean LANGUAGE sql STABLE
      AS $scope$
        SELECT EXISTS (
          SELECT 1 FROM accounting.late_pool_package p
          WHERE p.id=$1 AND p.calculation #>> '{{document,expense_scope}}' IS NULL
            AND p.calculation #>> '{{document,currency}}'='BYN'
            AND p.calculation->>'inventory_method'='fifo'
            AND NOT EXISTS (
              SELECT 1 FROM accounting.late_pool_output_cost_link output
              WHERE output.package_id=p.id
            )
        );
      $scope$;
    """)
    _change_scope(ITEMIZED_ONLY, ITEMIZED_OR_LEGACY)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(f"""
      LOCK TABLE accounting.pool_expense_reversal IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.pool_expense_reversal r
          JOIN accounting.late_pool_package p ON p.late_entry_id=r.original_entry_id
            AND p.organization_id=r.organization_id
          WHERE {LEGACY_ALLOWED}(p.id)
        ) THEN
          RAISE EXCEPTION 'Cannot downgrade with a posted legacy FIFO expense reversal';
        END IF;
      END $guard$;
    """)
    _change_scope(ITEMIZED_OR_LEGACY, ITEMIZED_ONLY)
    op.execute(f"DROP FUNCTION {LEGACY_ALLOWED}(integer)")
