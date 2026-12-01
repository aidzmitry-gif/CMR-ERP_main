"""Bind a verified reservation to an approved supplier payment plan."""

from alembic import op

revision = "0342"
down_revision = "0341"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
      CREATE TABLE accounting.procurement_limit_handoff (
        organization_id integer NOT NULL REFERENCES accounting.organization(id),
        plan_id uuid NOT NULL,
        plan_revision integer NOT NULL,
        reservation_id integer NOT NULL REFERENCES accounting.procurement_limit_reservation(id),
        order_link_id integer NOT NULL REFERENCES procurement.order_request_link(id),
        amount numeric(14,2) NOT NULL CHECK (amount > 0 AND amount <> 'NaN'::numeric),
        command jsonb NOT NULL,
        receipt jsonb NOT NULL,
        PRIMARY KEY (organization_id, plan_id),
        FOREIGN KEY (organization_id,plan_id,plan_revision)
          REFERENCES accounting.supplier_expense_payment_plan(organization_id,plan_id,revision)
      );
      CREATE INDEX procurement_limit_handoff_reservation ON accounting.procurement_limit_handoff(reservation_id);
      CREATE FUNCTION accounting.guard_procurement_limit_handoff() RETURNS trigger
      LANGUAGE plpgsql AS $$
      DECLARE held_amount numeric;
      BEGIN
        PERFORM id FROM accounting.organization WHERE id=NEW.organization_id FOR UPDATE;
        SELECT r.amount INTO held_amount
          FROM accounting.procurement_limit_reservation r
          JOIN procurement.order_request_link l ON l.id=NEW.order_link_id
            AND l.request_ownership_id=r.ownership_id AND l.organization_id=r.organization_id
          JOIN procurement.purchase_ownership o ON o.id=l.order_ownership_id
            AND o.organization_id=r.organization_id AND o.kind='order'
          JOIN accounting.supplier_expense_payment_plan p ON p.organization_id=r.organization_id
            AND p.plan_id=NEW.plan_id AND p.revision=NEW.plan_revision
          WHERE r.id=NEW.reservation_id AND r.organization_id=NEW.organization_id AND r.state='held'
            AND p.state='approved' AND p.currency='BYN' AND p.planned_on=r.cash_on AND p.amount=NEW.amount
            AND NOT EXISTS (SELECT FROM accounting.procurement_limit_reservation n
              WHERE n.ownership_id=r.ownership_id AND n.revision>r.revision);
        IF held_amount IS NULL OR NEW.amount + COALESCE((
            SELECT sum(h.amount) FROM accounting.procurement_limit_handoff h
            WHERE h.reservation_id=NEW.reservation_id
              AND (SELECT p.state FROM accounting.supplier_expense_payment_plan p
                   WHERE p.organization_id=h.organization_id AND p.plan_id=h.plan_id
                   ORDER BY p.revision DESC LIMIT 1)='approved'
        ),0)>held_amount THEN
          RAISE EXCEPTION 'Payment plan does not match the live procurement reserve';
        END IF;
        RETURN NEW;
      END $$;
      CREATE TRIGGER guard_procurement_limit_handoff BEFORE INSERT ON accounting.procurement_limit_handoff
        FOR EACH ROW EXECUTE FUNCTION accounting.guard_procurement_limit_handoff();
      CREATE TRIGGER immutable_procurement_limit_handoff BEFORE UPDATE OR DELETE ON accounting.procurement_limit_handoff
        FOR EACH ROW EXECUTE FUNCTION accounting.reject_history_mutation();
      CREATE TRIGGER no_truncate_procurement_limit_handoff BEFORE TRUNCATE ON accounting.procurement_limit_handoff
        FOR EACH STATEMENT EXECUTE FUNCTION accounting.reject_history_mutation();
      CREATE FUNCTION accounting.keep_procurement_handoff_terms() RETURNS trigger
      LANGUAGE plpgsql AS $$
      BEGIN
        IF NEW.state<>'cancelled' AND EXISTS (
          SELECT FROM accounting.procurement_limit_handoff
          WHERE organization_id=NEW.organization_id AND plan_id=NEW.plan_id
        ) THEN
          RAISE EXCEPTION 'Cancel the linked payment plan before changing its terms';
        END IF;
        RETURN NEW;
      END $$;
      CREATE TRIGGER keep_procurement_handoff_terms BEFORE INSERT ON accounting.supplier_expense_payment_plan
        FOR EACH ROW EXECUTE FUNCTION accounting.keep_procurement_handoff_terms();
    """)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    bind.exec_driver_sql("LOCK TABLE accounting.procurement_limit_handoff IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM accounting.procurement_limit_handoff)").scalar_one():
        raise RuntimeError("Cannot remove recorded procurement limit handoffs")
    op.execute("DROP TRIGGER keep_procurement_handoff_terms ON accounting.supplier_expense_payment_plan")
    op.execute("DROP FUNCTION accounting.keep_procurement_handoff_terms()")
    op.execute("DROP TABLE accounting.procurement_limit_handoff")
    op.execute("DROP FUNCTION accounting.guard_procurement_limit_handoff()")
