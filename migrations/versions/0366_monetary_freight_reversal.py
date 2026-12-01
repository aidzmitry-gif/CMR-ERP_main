"""Verify value-only reversals of the last freight on a monetary return."""

from pathlib import Path

from alembic import op

revision = "0366"
down_revision = "0365"
branch_labels = None
depends_on = None

VERIFY = "accounting.verify_pool_expense_reversal(integer)"
COMPARE = "accounting.compare_fifo_reversal_amounts(integer,integer,date,integer,jsonb)"
REQUIRES = "accounting.requires_signed_fifo_reversal(jsonb)"
BASIS = "accounting.monetary_freight_sale_basis(integer,jsonb,jsonb,date,integer)"
OLD_HOLD = """       WHERE d ? 'return_origin_shipment_id')
    THEN RAISE EXCEPTION 'Return freight requires verified value-only reversal'; END IF;"""
TYPED_HOLD = """       WHERE d ? 'return_origin_shipment_id')
     AND NOT accounting.monetary_freight_reversal_supported(p.calculation)
    THEN RAISE EXCEPTION 'Return freight requires verified value-only reversal'; END IF;"""
COMPARE_ANCHOR = "    IF accounting.requires_signed_fifo_reversal(p.calculation) THEN"
TYPED_COMPARE = """    IF accounting.monetary_freight_reversal_supported(p.calculation) THEN
      IF accounting.monetary_freight_reversal_lines(org,p.id,cutoff,before_entry) IS DISTINCT FROM provided THEN
        RAISE EXCEPTION 'Monetary freight reversal must match the verified value lines';
      END IF;
      RETURN;
    END IF;
""" + COMPARE_ANCHOR
SIGNED_ANCHOR = "  SELECT EXISTS ("
TYPED_SIGNED = "  SELECT accounting.monetary_freight_reversal_supported(calculation) OR EXISTS ("
PRIOR_WHERE = "        WHERE p.organization_id=org AND (before_entry IS NULL OR e.id<before_entry)"
ACTIVE_PRIOR = PRIOR_WHERE + """
          AND NOT EXISTS (
            SELECT 1 FROM accounting.pool_expense_reversal rev
            JOIN accounting.entry reversed ON reversed.id=rev.entry_id AND reversed.organization_id=org
            WHERE rev.original_entry_id=e.id AND rev.organization_id=org AND reversed.posting_date<=cutoff
              AND (before_entry IS NULL OR reversed.id<before_entry)
          )"""


def _patch(*, reverse=False):
    for function, old, new in ((VERIFY, OLD_HOLD, TYPED_HOLD), (COMPARE, COMPARE_ANCHOR, TYPED_COMPARE),
                               (REQUIRES, SIGNED_ANCHOR, TYPED_SIGNED), (BASIS, PRIOR_WHERE, ACTIVE_PRIOR)):
        if reverse:
            old, new = new, old
        op.execute(f"""
          DO $patch$
          DECLARE definition text := pg_get_functiondef('{function}'::regprocedure);
          BEGIN
            IF cardinality(string_to_array(definition,$old${old}$old$))<>2 THEN
              RAISE EXCEPTION 'Unexpected monetary reversal anchor in {function}';
            END IF;
            EXECUTE replace(definition,$old${old}$old$,$new${new}$new$);
          END $patch$;
        """)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        _patch()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $guard$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Monetary freight reversal downgrade requires read committed isolation';
        END IF;
      END $guard$;
      LOCK TABLE accounting.pool_expense_reversal IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.pool_expense_reversal r
          JOIN accounting.late_pool_package p ON p.late_entry_id=r.original_entry_id
            AND p.organization_id=r.organization_id
          WHERE accounting.monetary_freight_reversal_supported(p.calculation)
        ) THEN RAISE EXCEPTION 'Cannot downgrade with verified monetary freight reversals'; END IF;
      END $guard$;
      DROP TRIGGER verify_current_monetary_freight_reversal ON accounting.pool_expense_reversal;
      DROP FUNCTION accounting.verify_current_monetary_freight_reversal();
    """)
    _patch(reverse=True)
    op.execute("DROP FUNCTION accounting.monetary_freight_reversal_lines(integer,integer,date,integer)")
    op.execute("DROP FUNCTION accounting.monetary_freight_reversal_supported(jsonb)")
