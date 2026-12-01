"""Record exact dated contractual evidence for supplier expense obligations."""

from alembic import op

revision = "0263"
down_revision = "0262"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      CREATE TABLE accounting.supplier_expense_payment_term (
        id serial PRIMARY KEY,
        organization_id integer NOT NULL REFERENCES accounting.organization(id),
        expense_entry_id integer NOT NULL REFERENCES accounting.entry(id),
        revision integer NOT NULL CHECK (revision>0),
        request_key varchar(36) NOT NULL,
        effective_on date NOT NULL,
        due_on date NOT NULL,
        evidence varchar(700) NOT NULL,
        actor varchar(200) NOT NULL,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT uq_supplier_expense_term_request UNIQUE (organization_id,request_key),
        CONSTRAINT uq_supplier_expense_term_revision UNIQUE (expense_entry_id,revision)
      );

      CREATE FUNCTION accounting.supplier_expense_calendar_origin(org integer, target integer)
      RETURNS boolean LANGUAGE sql STABLE AS $origin$
        SELECT EXISTS (
          SELECT 1 FROM accounting.entry e
          JOIN procurement.additional_expense_document d ON d.organization_id=e.organization_id
            AND e.source='procurement:additional-expense:'||d.id
          JOIN procurement.additional_expense_revision r ON r.expense_id=d.id AND r.version=e.source_version
          WHERE e.id=target AND e.organization_id=org AND e.operation='inventory_late_cost'
            AND 1=(SELECT count(*) FROM accounting.line l
                   WHERE l.entry_id=e.id AND l.side='credit' AND l.account_code ~ '^60([.]|$)'
                     AND l.category='liability' AND NOT l.cash)
        )
      $origin$;

      CREATE FUNCTION accounting.guard_supplier_expense_payment_term() RETURNS trigger
      LANGUAGE plpgsql AS $guard$
      DECLARE previous accounting.supplier_expense_payment_term%ROWTYPE;
      DECLARE booked_on date;
      BEGIN
        PERFORM 1 FROM accounting.organization WHERE id=NEW.organization_id FOR UPDATE;
        SELECT posting_date INTO booked_on FROM accounting.entry WHERE id=NEW.expense_entry_id;
        IF NOT accounting.supplier_expense_calendar_origin(NEW.organization_id,NEW.expense_entry_id)
           OR booked_on>NEW.effective_on
           OR NEW.effective_on>(statement_timestamp() AT TIME ZONE 'Europe/Minsk')::date
           OR btrim(NEW.evidence)='' OR btrim(NEW.actor)=''
           OR NOT EXISTS (SELECT 1 FROM accounting.access_grant a WHERE a.organization_id=NEW.organization_id
                          AND a.subject=NEW.actor AND a.role IN ('accountant','chief'))
           OR NEW.request_key IS DISTINCT FROM (NEW.request_key::uuid)::text THEN
          RAISE EXCEPTION 'Supplier term requires its exact posted expense and documentary evidence';
        END IF;
        IF EXISTS (
            SELECT 1 FROM accounting.period_expense_reversal r JOIN accounting.entry e ON e.id=r.entry_id
            WHERE r.original_entry_id=NEW.expense_entry_id AND e.posting_date<=NEW.effective_on
        ) THEN RAISE EXCEPTION 'Supplier term effective date follows cancellation of the expense'; END IF;
        SELECT * INTO previous FROM accounting.supplier_expense_payment_term
          WHERE expense_entry_id=NEW.expense_entry_id ORDER BY revision DESC LIMIT 1;
        IF NEW.revision<>coalesce(previous.revision,0)+1 OR NEW.effective_on<previous.effective_on THEN
          RAISE EXCEPTION 'Supplier term revision changed or its effective date predates the previous revision';
        END IF;
        NEW.recorded_at := statement_timestamp();
        RETURN NEW;
      END $guard$;

      CREATE TRIGGER exact_supplier_expense_payment_term BEFORE INSERT ON accounting.supplier_expense_payment_term
      FOR EACH ROW EXECUTE FUNCTION accounting.guard_supplier_expense_payment_term();

      CREATE FUNCTION accounting.reject_supplier_expense_term_mutation() RETURNS trigger
      LANGUAGE plpgsql AS $immutable$
      BEGIN
        RAISE EXCEPTION 'Supplier expense payment term history is immutable';
      END $immutable$;
      CREATE TRIGGER immutable_supplier_expense_payment_term
      BEFORE UPDATE OR DELETE OR TRUNCATE ON accounting.supplier_expense_payment_term
      FOR EACH STATEMENT EXECUTE FUNCTION accounting.reject_supplier_expense_term_mutation();
    """)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.supplier_expense_payment_term IN ACCESS EXCLUSIVE MODE;
      DO $history$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.supplier_expense_payment_term) THEN
          RAISE EXCEPTION 'Cannot downgrade with supplier expense payment term history';
        END IF;
      END $history$;
      DROP TABLE accounting.supplier_expense_payment_term;
      DROP FUNCTION accounting.guard_supplier_expense_payment_term();
      DROP FUNCTION accounting.reject_supplier_expense_term_mutation();
      DROP FUNCTION accounting.supplier_expense_calendar_origin(integer,integer);
    """)
