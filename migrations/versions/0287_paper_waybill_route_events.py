"""Store signed route evidence against a completed paper TTN-1 issue."""

import sqlalchemy as sa
from alembic import op

revision = "0287"
down_revision = "0286"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "paper_waybill_route_event",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("act_id", sa.Integer(), sa.ForeignKey("wms.physical_shipment_act.id"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("occurred_on", sa.Date(), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("actor", sa.String(200), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.UniqueConstraint("act_id", "request_key", name="paper_route_event_request"),
        sa.CheckConstraint("kind IN ('redirect', 'transshipment')", name="paper_route_event_kind"),
        schema="wms",
    )
    op.execute("""
        CREATE FUNCTION wms.guard_paper_waybill_route_event() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'Paper waybill route evidence is immutable';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM wms.physical_shipment_act a
                JOIN wms.paper_waybill_registration r ON r.id = a.paper_waybill_id
                WHERE a.id = NEW.act_id AND a.organization_id = r.organization_id AND r.kind = 'ttn'
                  AND a.operation_date <= NEW.occurred_on
                  AND r.digest = NEW.snapshot->>'registration_digest'
                  AND NOT EXISTS (
                      SELECT 1 FROM wms.paper_waybill_cancellation c WHERE c.registration_id = r.id
                  )
            ) THEN
                RAISE EXCEPTION 'Route evidence requires the exact issued paper TTN-1';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER guard_paper_waybill_route_event BEFORE INSERT OR UPDATE OR DELETE
        ON wms.paper_waybill_route_event FOR EACH ROW EXECUTE FUNCTION wms.guard_paper_waybill_route_event();
        CREATE TRIGGER no_truncate_paper_waybill_route_event BEFORE TRUNCATE
        ON wms.paper_waybill_route_event FOR EACH STATEMENT EXECUTE FUNCTION wms.guard_paper_waybill_route_event();
    """)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE wms.paper_waybill_route_event IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM wms.paper_waybill_route_event) THEN
                RAISE EXCEPTION 'Cannot downgrade with recorded waybill route evidence';
            END IF;
        END $$;
    """)
    op.drop_table("paper_waybill_route_event", schema="wms")
    op.execute("DROP FUNCTION wms.guard_paper_waybill_route_event()")
