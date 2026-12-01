"""Keep supplier expense payment plans and decisions in an immutable journal."""

from alembic import op

revision = "0264"
down_revision = "0263"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      CREATE TABLE accounting.supplier_expense_payment_plan (
        organization_id integer NOT NULL REFERENCES accounting.organization(id),
        expense_entry_id integer NOT NULL REFERENCES accounting.entry(id),
        plan_id uuid NOT NULL,
        revision integer NOT NULL CHECK (revision>0),
        request_key uuid NOT NULL,
        state varchar(12) NOT NULL CHECK (state IN ('planned','approved','cancelled')),
        planned_on date NOT NULL,
        currency varchar(3) NOT NULL CHECK (currency IN ('BYN','USD','EUR')),
        amount numeric(20,2) NOT NULL CHECK (amount>0 AND amount<>'NaN'::numeric),
        bank_mapping_id integer NOT NULL REFERENCES accounting.bank_account_mapping(id),
        rate numeric(24,12),
        rate_scale integer,
        rate_date date,
        rate_source varchar(200),
        estimate_byn numeric(20,2) NOT NULL CHECK (estimate_byn>0 AND estimate_byn<>'NaN'::numeric),
        limit_byn numeric(20,2),
        reason varchar(1000),
        actor varchar(200) NOT NULL,
        recorded_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (organization_id,plan_id,revision),
        UNIQUE (organization_id,request_key),
        CHECK ((state='approved')=(limit_byn IS NOT NULL)
               AND (limit_byn IS NULL OR (limit_byn>=estimate_byn AND limit_byn<>'NaN'::numeric))),
        CHECK ((currency='BYN' AND rate IS NULL AND rate_scale IS NULL AND rate_date IS NULL
                 AND rate_source IS NULL AND estimate_byn=amount)
            OR (currency<>'BYN' AND rate IS NOT NULL AND rate>'0'::numeric AND rate<>'NaN'::numeric
                 AND rate_scale IS NOT NULL AND rate_scale>0 AND rate_date IS NOT NULL
                 AND length(btrim(coalesce(rate_source,'')))>=10
                 AND (estimate_byn-0.005)*rate_scale<=amount*rate
                 AND amount*rate<(estimate_byn+0.005)*rate_scale))
      );

      CREATE INDEX ix_supplier_expense_payment_plans_by_expense
        ON accounting.supplier_expense_payment_plan(organization_id,expense_entry_id,plan_id,revision DESC);

      -- Reuse the paid-expense proof, including claim carry-forward and old bank aliases,
      -- with a calendar cutoff independent of when a movement was inserted.
      DO $calendar$
      DECLARE definition text := pg_get_functiondef(
        'accounting.period_expense_payments(integer,integer,integer,integer)'::regprocedure);
      DECLARE bank text := pg_get_functiondef('accounting.period_expense_bank_ground(integer,integer,text)'::regprocedure);
      DECLARE anchor text := 'WHERE e.organization_id=org AND e.id<>original AND (cutoff_entry IS NULL OR e.id<cutoff_entry)';
      BEGIN
        IF cardinality(string_to_array(definition,anchor))<>2
           OR position('cutoff_entry integer)' IN definition)=0
           OR position('c.correction_of=fact.entry_id' IN definition)=0
           OR position('accounting.period_expense_bank_ground(org, bank, ''payment'')' IN definition)=0
           OR position('expected_direction text)' IN bank)=0 OR position('c.correction_of=e.id' IN bank)=0
        THEN RAISE EXCEPTION 'Unexpected supplier payment proof definition'; END IF;
        bank := replace(bank,'accounting.period_expense_bank_ground(','accounting.supplier_expense_plan_bank_ground(');
        bank := replace(bank,'expected_direction text)','expected_direction text, as_of date)');
        EXECUTE replace(bank,'c.correction_of=e.id','c.correction_of=e.id AND c.posting_date<=as_of');
        definition := replace(definition,'accounting.period_expense_payments(',
          'accounting.supplier_expense_plan_byn_payments(');
        definition := replace(definition,'cutoff_entry integer)','cutoff_entry integer, as_of date)');
        definition := replace(definition,'c.correction_of=fact.entry_id',
          'c.correction_of=fact.entry_id AND c.posting_date<=as_of');
        definition := replace(definition,'accounting.period_expense_bank_ground(org, bank, ''payment'')',
          'accounting.supplier_expense_plan_bank_ground(org, bank, ''payment'', as_of)');
        EXECUTE replace(definition,anchor,anchor||' AND e.posting_date<=as_of');
      END $calendar$;

      CREATE FUNCTION accounting.supplier_expense_plan_open(org integer, origin accounting.line, as_of date)
      RETURNS numeric LANGUAGE plpgsql STABLE AS $balance$
      DECLARE paid jsonb;
      DECLARE outstanding numeric;
      BEGIN
        IF EXISTS (SELECT 1 FROM accounting.period_expense_reversal r JOIN accounting.entry e ON e.id=r.entry_id
                   WHERE r.original_entry_id=origin.entry_id AND e.posting_date<=as_of) THEN RETURN NULL; END IF;
        IF origin.currency='BYN' THEN
          paid := accounting.supplier_expense_plan_byn_payments(org,origin.entry_id,origin.id,NULL,as_of);
          IF paid ? 'error' THEN RETURN NULL; END IF;
          RETURN coalesce((paid->>'open_byn')::numeric,origin.amount);
        END IF;
        SELECT coalesce(sum(CASE l.side WHEN 'credit' THEN l.original_amount ELSE -l.original_amount END),0)
          INTO outstanding
        FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
        WHERE e.organization_id=org AND e.posting_date<=as_of
              AND l.account_code=origin.account_code AND l.dimensions::jsonb=origin.dimensions::jsonb
              AND l.currency=origin.currency;
        RETURN outstanding;
      END $balance$;
      CREATE FUNCTION accounting.is_supplier_payment_plan_director(actor text)
      RETURNS boolean LANGUAGE sql STABLE AS $director$
        SELECT count(*)=1 AND bool_and(u.status='active' AND u.role='director')
        FROM public.app_user u
        WHERE u.keycloak_user_id=actor OR (u.keycloak_user_id IS NULL AND u.username=actor)
      $director$;

      CREATE FUNCTION accounting.guard_supplier_expense_payment_plan() RETURNS trigger
      LANGUAGE plpgsql AS $guard$
      DECLARE previous accounting.supplier_expense_payment_plan%ROWTYPE;
      DECLARE origin accounting.line%ROWTYPE;
      DECLARE today date := (statement_timestamp() AT TIME ZONE 'Europe/Minsk')::date;
      DECLARE planned numeric;
      DECLARE outstanding numeric;
      DECLARE projected numeric;
      DECLARE horizon date;
      BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Supplier payment plan changes require READ COMMITTED';
        END IF;
        PERFORM 1 FROM accounting.organization WHERE id=NEW.organization_id FOR UPDATE;
        SELECT * INTO previous FROM accounting.supplier_expense_payment_plan
          WHERE organization_id=NEW.organization_id AND plan_id=NEW.plan_id ORDER BY revision DESC LIMIT 1;
        IF NEW.revision<>coalesce(previous.revision,0)+1
           OR previous.state='cancelled'
           OR (previous.revision IS NULL AND (NEW.plan_id<>NEW.request_key OR NEW.state<>'planned'))
           OR (previous.revision IS NOT NULL AND NEW.expense_entry_id<>previous.expense_entry_id)
           OR NOT EXISTS (SELECT 1 FROM accounting.access_grant a WHERE a.organization_id=NEW.organization_id
             AND a.subject=NEW.actor AND (a.role='chief' OR (a.role='accountant' AND NEW.state<>'approved')))
        THEN RAISE EXCEPTION 'Invalid supplier expense plan transition or accounting access'; END IF;

        IF (NEW.state='cancelled' OR NEW.planned_on<>previous.planned_on)
           AND btrim(coalesce(NEW.reason,''))=''
        THEN RAISE EXCEPTION 'A reason is required for a payment plan decision or date change'; END IF;

        IF NEW.state IN ('approved','cancelled') AND
           (previous.revision IS NULL OR
             ROW(NEW.planned_on,NEW.currency,NEW.amount,NEW.bank_mapping_id,NEW.rate,NEW.rate_scale,
                 NEW.rate_date,NEW.rate_source,NEW.estimate_byn)
             IS DISTINCT FROM
             ROW(previous.planned_on,previous.currency,previous.amount,previous.bank_mapping_id,previous.rate,
                 previous.rate_scale,previous.rate_date,previous.rate_source,previous.estimate_byn))
        THEN RAISE EXCEPTION 'A decision requires the exact current supplier payment plan'; END IF;
        IF NEW.state='approved' AND (previous.state<>'planned' OR NEW.actor=previous.actor
              OR NOT accounting.is_supplier_payment_plan_director(NEW.actor))
        THEN RAISE EXCEPTION 'Supplier payment plan approval requires independent review'; END IF;

        NEW.recorded_at := statement_timestamp();
        IF NEW.state='cancelled' THEN RETURN NEW; END IF;

        IF NOT accounting.supplier_expense_calendar_origin(NEW.organization_id,NEW.expense_entry_id)
           OR NOT EXISTS (SELECT 1 FROM accounting.entry e WHERE e.id=NEW.expense_entry_id AND e.posting_date<=today)
           OR EXISTS (SELECT 1 FROM accounting.period_expense_reversal r JOIN accounting.entry e ON e.id=r.entry_id
              WHERE r.original_entry_id=NEW.expense_entry_id AND e.posting_date<=today)
           OR NEW.planned_on<today OR NEW.rate_date>today
           OR NOT EXISTS (SELECT 1 FROM accounting.bank_account_mapping m JOIN accounting.account a
                 ON a.id=m.ledger_account_id AND a.organization_id=m.organization_id
               WHERE m.id=NEW.bank_mapping_id AND m.organization_id=NEW.organization_id AND a.cash
                 AND m.currency IN ('BYN',NEW.currency)
                 AND m.valid_from<=NEW.planned_on AND (m.valid_to IS NULL OR NEW.planned_on<m.valid_to)
                 AND a.valid_from<=NEW.planned_on
                 AND NOT EXISTS (SELECT 1 FROM accounting.account later WHERE later.organization_id=a.organization_id
                     AND later.code=a.code AND later.valid_from>a.valid_from AND later.valid_from<=NEW.planned_on))
        THEN RAISE EXCEPTION 'Payment plan needs an active exact expense and bank account'; END IF;

        SELECT * INTO STRICT origin FROM accounting.line
          WHERE entry_id=NEW.expense_entry_id AND side='credit' AND account_code ~ '^60([.]|$)'
                AND category='liability' AND NOT cash;
        IF origin.currency<>NEW.currency THEN RAISE EXCEPTION 'Payment plan needs the expense currency'; END IF;

        SELECT coalesce(sum(latest.amount),0),greatest(NEW.planned_on,max(latest.planned_on))
          INTO planned,horizon FROM (
          SELECT DISTINCT ON (p.plan_id) p.state,p.amount,p.planned_on
          FROM accounting.supplier_expense_payment_plan p
          WHERE p.organization_id=NEW.organization_id AND p.expense_entry_id=NEW.expense_entry_id
                AND p.plan_id<>NEW.plan_id
          ORDER BY p.plan_id,p.revision DESC
        ) latest WHERE latest.state IN ('planned','approved');
        outstanding := accounting.supplier_expense_plan_open(NEW.organization_id,origin,today);
        projected := accounting.supplier_expense_plan_open(NEW.organization_id,origin,horizon);
        IF outstanding IS NULL OR projected IS NULL
        THEN RAISE EXCEPTION 'Supplier expense payments require reconciliation'; END IF;
        IF planned+NEW.amount>least(outstanding,projected)
        THEN RAISE EXCEPTION 'Supplier expense plans exceed the open payable'; END IF;
        RETURN NEW;
      END $guard$;

      CREATE TRIGGER exact_supplier_expense_payment_plan BEFORE INSERT ON accounting.supplier_expense_payment_plan
      FOR EACH ROW EXECUTE FUNCTION accounting.guard_supplier_expense_payment_plan();

      CREATE FUNCTION accounting.reject_supplier_expense_plan_mutation() RETURNS trigger
      LANGUAGE plpgsql AS $immutable$
      BEGIN
        RAISE EXCEPTION 'Supplier expense payment plan history is immutable';
      END $immutable$;
      CREATE TRIGGER immutable_supplier_expense_payment_plan
      BEFORE UPDATE OR DELETE OR TRUNCATE ON accounting.supplier_expense_payment_plan
      FOR EACH STATEMENT EXECUTE FUNCTION accounting.reject_supplier_expense_plan_mutation();
    """)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.supplier_expense_payment_plan IN ACCESS EXCLUSIVE MODE;
      DO $history$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.supplier_expense_payment_plan) THEN
          RAISE EXCEPTION 'Cannot downgrade with supplier expense payment plan history';
        END IF;
      END $history$;
      DROP TABLE accounting.supplier_expense_payment_plan;
      DROP FUNCTION accounting.guard_supplier_expense_payment_plan();
      DROP FUNCTION accounting.is_supplier_payment_plan_director(text);
      DROP FUNCTION accounting.supplier_expense_plan_open(integer,accounting.line,date);
      DROP FUNCTION accounting.supplier_expense_plan_byn_payments(integer,integer,integer,integer,date);
      DROP FUNCTION accounting.supplier_expense_plan_bank_ground(integer,integer,text,date);
      DROP FUNCTION accounting.reject_supplier_expense_plan_mutation();
    """)
