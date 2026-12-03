"""Verify native BYN shipments and resold returns under moving weighted-average cost."""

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
COST_GUARD = "accounting.validate_shipment_costs(integer)"
RESALE_BASIS = "accounting.monetary_resale_return_basis(integer,integer,text,integer,integer)"
LEGACY_RESALE = "      AND c->>'method'='fifo' AND c->>'account'=origin->>'account_code'"
WEIGHTED_RESALE = """      AND (
        c->>'method'='fifo'
        OR (
          c->>'method'='weighted_average'
          AND s.command->>'cost_allocation'='cumulative_floor_last'
          AND c->>'policy_id'=anchor.policy_id::text
          AND s.command->>'policy_id'=anchor.policy_id::text
          AND c#>>'{acquisition,kind}'='customer_return'
          AND c#>'{acquisition,admission_id}'=origin->'admission_id'
          AND c#>'{acquisition,admission_line_id}'=origin->'admission_line_id'
          AND c#>'{acquisition,quality_line_id}'=origin->'quality_line_id'
          AND c#>'{acquisition,accounting_receipt_id}'=origin->'accounting_receipt_id'
          AND c#>'{acquisition,accounting_line_id}'=origin->'line_id'
          AND EXISTS (
            SELECT 1 FROM accounting.policy p
            WHERE p.id=anchor.policy_id AND p.organization_id=org AND p.inventory_method='weighted_average'
          )
          AND EXISTS (
            SELECT 1 FROM accounting.source_control control
            WHERE control.organization_id=org AND control.source=s.source
              AND control.version=1 AND control.entry_id=anchor.id
          )
        )
      ) AND c->>'account'=origin->>'account_code'"""


def _patch_guard(signature, original, replacement):
    op.execute(f"""
        DO $patch$
        DECLARE definition text := pg_get_functiondef('{signature}'::regprocedure);
                original text := $original${original}$original$;
        BEGIN
          IF length(definition) - length(replace(definition,original,'')) <> length(original) THEN
            RAISE EXCEPTION '0388 weighted cost guard has an unexpected definition: {signature}';
          END IF;
          EXECUTE replace(definition,original,$replacement${replacement}$replacement$);
        END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _patch_guard(COST_GUARD, LEGACY_POLICY, WEIGHTED_POLICY)
    _patch_guard(RESALE_BASIS, LEGACY_RESALE, WEIGHTED_RESALE)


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
    _patch_guard(RESALE_BASIS, WEIGHTED_RESALE, LEGACY_RESALE)
    _patch_guard(COST_GUARD, WEIGHTED_POLICY, LEGACY_POLICY)
    op.execute("DROP FUNCTION accounting.validate_weighted_shipment_costs(integer)")
