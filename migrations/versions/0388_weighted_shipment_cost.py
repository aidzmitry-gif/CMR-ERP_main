"""Verify native BYN shipments under moving weighted-average cost."""

from pathlib import Path

from alembic import op

revision = "0388"
down_revision = "0387"
branch_labels = None
depends_on = None

LEGACY_POLICY = """IF policy.id IS NULL OR policy.id<>(r.command->>'policy_id')::integer OR policy.inventory_method NOT IN ('specific','fifo') THEN
    RAISE EXCEPTION 'Shipment requires its applicable specific-lot policy';
  END IF;"""

WEIGHTED_POLICY = """IF policy.id IS NULL OR policy.id<>(r.command->>'policy_id')::integer THEN
    RAISE EXCEPTION 'Shipment requires its applicable policy';
  END IF;
  IF policy.inventory_method='weighted_average' THEN
    PERFORM accounting.validate_weighted_shipment_costs(r.id);
    RETURN;
  ELSIF policy.inventory_method NOT IN ('specific','fifo') THEN
    RAISE EXCEPTION 'Shipment requires its applicable specific-lot policy';
  END IF;"""


def _patch_cost_guard(original, replacement):
    op.execute(f"""
        DO $patch$
        DECLARE definition text := pg_get_functiondef('accounting.validate_shipment_costs(integer)'::regprocedure);
                original text := $original${original}$original$;
        BEGIN
          IF length(definition) - length(replace(definition,original,'')) <> length(original) THEN
            RAISE EXCEPTION '0388 weighted shipment cost guard has an unexpected definition';
          END IF;
          EXECUTE replace(definition,original,$replacement${replacement}$replacement$);
        END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _patch_cost_guard(LEGACY_POLICY, WEIGHTED_POLICY)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("LOCK TABLE accounting.shipment_accounting_receipt IN SHARE MODE")
    op.execute("""
        DO $guard$
        BEGIN
          IF EXISTS (SELECT 1 FROM accounting.shipment_accounting_receipt
                     WHERE jsonb_path_exists(snapshot::jsonb,'$.costs[*] ? (@.method == "weighted_average")')) THEN
            RAISE EXCEPTION 'Cannot downgrade weighted-average shipment history';
          END IF;
        END $guard$;
    """)
    _patch_cost_guard(WEIGHTED_POLICY, LEGACY_POLICY)
    op.execute("DROP FUNCTION accounting.validate_weighted_shipment_costs(integer)")
