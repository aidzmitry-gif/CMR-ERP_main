"""Allow signed carrier sections in the paper TTN-1 evidence history."""

from alembic import op

revision = "0288"
down_revision = "0287"
branch_labels = None
depends_on = None

_TABLE = "paper_waybill_route_event"
_SCHEMA = "wms"


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.drop_constraint("paper_route_event_kind", _TABLE, schema=_SCHEMA, type_="check")
    op.create_check_constraint(
        "paper_route_event_kind_v2", _TABLE, "kind IN ('redirect', 'transshipment', 'carrier_report')", schema=_SCHEMA,
    )


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE wms.paper_waybill_route_event IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM wms.paper_waybill_route_event WHERE kind = 'carrier_report') THEN
                RAISE EXCEPTION 'Cannot downgrade with signed carrier reports';
            END IF;
        END $$;
    """)
    op.drop_constraint("paper_route_event_kind_v2", _TABLE, schema=_SCHEMA, type_="check")
    op.create_check_constraint(
        "paper_route_event_kind", _TABLE, "kind IN ('redirect', 'transshipment')", schema=_SCHEMA,
    )
