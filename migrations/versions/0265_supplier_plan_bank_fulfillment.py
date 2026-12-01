"""Post an approved supplier installment once from its exact owned statement."""

from alembic import op

revision = "0265"
down_revision = "0264"
branch_labels = None
depends_on = None

GUARD = "accounting.guard_supplier_expense_payment_plan()"
OLD_HEAD = "IF NEW.revision<>coalesce(previous.revision,0)+1"
NEW_HEAD = """IF EXISTS (SELECT 1 FROM accounting.supplier_plan_fulfillment f
          WHERE f.organization_id=NEW.organization_id AND f.plan_id=NEW.plan_id)
        THEN RAISE EXCEPTION 'A fulfilled supplier payment plan is immutable'; END IF;
        """ + OLD_HEAD
OLD_RESERVATIONS = "AND p.plan_id<>NEW.plan_id"
NEW_RESERVATIONS = """AND NOT EXISTS (SELECT 1 FROM accounting.supplier_plan_fulfillment f
                      WHERE f.organization_id=p.organization_id AND f.plan_id=p.plan_id)
                """ + OLD_RESERVATIONS


OLD_PROJECTED = "accounting.supplier_expense_plan_open(NEW.organization_id,origin,horizon)"
NEW_PROJECTED = """accounting.supplier_expense_plan_open(NEW.organization_id,origin,
          greatest(horizon,accounting.supplier_plan_booked_through(NEW.organization_id,NEW.expense_entry_id)))"""


FX_GUARD = "accounting.verify_foreign_bank_receipt(accounting.bank_import_receipt,accounting.entry,finance.bank_transaction)"
OLD_FX_BASIS = (
    "'command',cmd,'posting',posting,'foreign_settlement',proof) "
    "|| CASE WHEN (r.snapshot::jsonb->'return_payout') IS NULL THEN '{}'::jsonb "
    "ELSE jsonb_build_object('return_payout',r.snapshot::jsonb->'return_payout') END)"
)
NEW_FX_BASIS = OLD_FX_BASIS[:-1] + """
            ||CASE WHEN r.snapshot::jsonb ? 'supplier_payment_plan'
                   THEN jsonb_build_object('supplier_payment_plan',r.snapshot::jsonb->'supplier_payment_plan')
                   ELSE '{}'::jsonb END)"""

def _change(before, after, function=GUARD):
    op.execute(f"""
      DO $patch$
      DECLARE definition text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(definition,$old${before}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected supplier payment plan guard';
        END IF;
        EXECUTE replace(definition,$old${before}$old$,$new${after}$new$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      CREATE UNIQUE INDEX uq_supplier_plan_fulfillment
        ON accounting.bank_import_receipt (organization_id, (command #>> '{supplier_payment_plan,plan_id}'))
        WHERE command::jsonb ? 'supplier_payment_plan';

      CREATE VIEW accounting.supplier_plan_fulfillment AS
        SELECT r.organization_id,(r.command #>> '{supplier_payment_plan,plan_id}')::uuid AS plan_id,
               (r.command #>> '{supplier_payment_plan,approval_revision}')::integer AS approval_revision,
               r.entry_id,r.posting_date,r.source_transaction_id,r.operation_date,
               (r.snapshot #>> '{supplier_payment_plan,expense_entry_id}')::integer AS expense_entry_id,
               (r.snapshot #>> '{supplier_payment_plan,actual_byn}')::numeric AS actual_byn
        FROM accounting.bank_import_receipt r WHERE r.command::jsonb ? 'supplier_payment_plan';

      CREATE FUNCTION accounting.supplier_plan_booked_through(org integer, expense integer)
      RETURNS date LANGUAGE sql STABLE AS $horizon$
        SELECT max(posting_date) FROM accounting.supplier_plan_fulfillment
        WHERE organization_id=org AND expense_entry_id=expense
      $horizon$;

      CREATE FUNCTION accounting.supplier_plan_requires_approval(
        org integer, ledger_code text, analytics jsonb, bank_on date
      ) RETURNS boolean LANGUAGE sql STABLE AS $required$
        SELECT EXISTS (
          SELECT 1 FROM accounting.supplier_expense_payment_plan p JOIN accounting.line l ON l.entry_id=p.expense_entry_id
          WHERE p.organization_id=org AND p.revision=1 AND l.side='credit'
            AND l.account_code=ledger_code AND l.account_code ~ '^60([.]|$)' AND l.category='liability' AND NOT l.cash
            AND p.recorded_at AT TIME ZONE 'Europe/Minsk' < (bank_on+1)::timestamp
            AND (l.dimensions::jsonb=analytics OR
                 (l.currency='BYN' AND accounting.period_expense_reference(analytics,l.dimensions::jsonb)))
        )
      $required$;

      CREATE FUNCTION accounting.supplier_plan_cash_available(
        org integer, mapping_id integer, on_date date, current_entry integer
      ) RETURNS numeric LANGUAGE sql STABLE AS $cash$
        SELECT coalesce(sum((CASE l.side WHEN 'debit' THEN 1 ELSE -1 END) *
                      CASE m.currency WHEN 'BYN' THEN l.amount ELSE l.original_amount END),0)
        FROM accounting.bank_account_mapping m JOIN accounting.account a ON a.id=m.ledger_account_id
        JOIN accounting.line l ON l.account_code=a.code AND l.cash AND l.currency=m.currency
        JOIN accounting.entry e ON e.id=l.entry_id AND e.organization_id=m.organization_id
        LEFT JOIN accounting.bank_import_receipt r ON r.entry_id=e.id
        LEFT JOIN finance.bank_transaction s ON s.id=r.source_transaction_id
        WHERE m.id=mapping_id AND m.organization_id=org AND e.id IS DISTINCT FROM current_entry
          AND (e.posting_date<=on_date OR (l.side='credit' AND r.operation_date<=on_date))
          AND ((r.entry_id IS NOT NULL AND s.source_provider=m.provider AND s.account_code=m.external_account
                AND s.currency=m.currency)
            OR (r.entry_id IS NULL AND EXISTS (
                SELECT 1 FROM accounting.bank_account_mapping recognized
                JOIN accounting.account account ON account.id=recognized.ledger_account_id
                WHERE recognized.organization_id=org AND account.code=a.code AND recognized.currency=m.currency
                  AND recognized.dimensions::jsonb=m.dimensions::jsonb AND recognized.provider=m.provider
                  AND recognized.external_account=m.external_account AND recognized.valid_from<=e.posting_date
                  AND (recognized.valid_to IS NULL OR e.posting_date<recognized.valid_to)
            ) AND NOT EXISTS (
                SELECT 1 FROM accounting.bank_account_mapping alternative
                JOIN accounting.account account ON account.id=alternative.ledger_account_id
                WHERE alternative.organization_id=org AND account.code=a.code AND alternative.currency=m.currency
                  AND alternative.dimensions::jsonb=m.dimensions::jsonb
                  AND (alternative.provider,alternative.external_account)<>(m.provider,m.external_account)
                  AND alternative.valid_from<=e.posting_date
                  AND (alternative.valid_to IS NULL OR e.posting_date<alternative.valid_to)
            )))
          AND (CASE WHEN e.rule_version='bank-byn-v1'
                   THEN l.dimensions::jsonb-ARRAY['bank_statement','bank_transaction_id']
                   ELSE l.dimensions::jsonb END)=m.dimensions::jsonb
      $cash$;

      CREATE FUNCTION accounting.supplier_plan_cash_minimum(
        org integer, mapping_id integer, actual_on date, posted_on date, current_entry integer
      ) RETURNS numeric LANGUAGE sql STABLE AS $minimum$
        WITH dates(on_date) AS (
          SELECT actual_on UNION SELECT posted_on
          UNION
          SELECT movement.posting_date
          FROM accounting.bank_account_mapping m JOIN accounting.account a ON a.id=m.ledger_account_id
          JOIN accounting.line cash ON cash.account_code=a.code AND cash.cash AND cash.currency=m.currency
          JOIN accounting.entry movement ON movement.id=cash.entry_id AND movement.organization_id=org
          WHERE m.organization_id=org AND m.id=mapping_id AND movement.posting_date>actual_on
          UNION
          SELECT r.operation_date
          FROM accounting.bank_account_mapping m JOIN accounting.account a ON a.id=m.ledger_account_id
          JOIN accounting.bank_import_receipt r ON r.organization_id=org AND r.bank_account=a.code
          WHERE m.organization_id=org AND m.id=mapping_id AND r.operation_date>actual_on
        )
        SELECT min(accounting.supplier_plan_cash_available(org,mapping_id,on_date,current_entry)) FROM dates
      $minimum$;

      CREATE FUNCTION accounting.supplier_plan_bank_guard() RETURNS trigger
      LANGUAGE plpgsql AS $bank$
      DECLARE proof jsonb := NEW.snapshot::jsonb->'supplier_payment_plan';
      DECLARE reference jsonb := NEW.command::jsonb->'supplier_payment_plan';
      DECLARE s finance.bank_transaction;
      DECLARE e accounting.entry;
      DECLARE approval accounting.supplier_expense_payment_plan;
      DECLARE origin accounting.line;
      DECLARE cash_line accounting.line;
      DECLARE mapping accounting.bank_account_mapping;
      DECLARE cap numeric;
      DECLARE current_cap numeric;
      BEGIN
        SELECT * INTO STRICT s FROM finance.bank_transaction WHERE id=NEW.source_transaction_id;
        IF reference IS NULL AND proof IS NULL AND (s.direction<>'payment' OR NEW.settlement_account !~ '^60([.]|$)')
        THEN RETURN NULL; END IF;
        IF current_setting('transaction_isolation')<>'read committed'
        THEN RAISE EXCEPTION 'Supplier payment confirmation requires READ COMMITTED'; END IF;
        PERFORM 1 FROM accounting.organization WHERE id=NEW.organization_id FOR UPDATE;
        IF reference IS NULL AND proof IS NULL THEN
          IF EXISTS (
              SELECT 1 FROM accounting.line debit WHERE debit.entry_id=NEW.entry_id
                AND debit.side='debit' AND debit.category='liability' AND NOT debit.cash
                AND accounting.supplier_plan_requires_approval(
                    NEW.organization_id,debit.account_code,debit.dimensions::jsonb,s.occurred_on))
          THEN RAISE EXCEPTION 'Select an approved supplier payment plan for this statement'; END IF;
          RETURN NULL;
        END IF;
        IF jsonb_typeof(reference) IS DISTINCT FROM 'object'
           OR reference-ARRAY['plan_id','approval_revision']<>'{}'::jsonb
           OR jsonb_typeof(reference->'approval_revision') IS DISTINCT FROM 'number'
           OR reference->>'plan_id' IS DISTINCT FROM ((reference->>'plan_id')::uuid)::text
        THEN RAISE EXCEPTION 'Supplier payment needs an exact approval reference'; END IF;
        SELECT * INTO approval FROM accounting.supplier_expense_payment_plan
         WHERE organization_id=NEW.organization_id AND plan_id=(reference->>'plan_id')::uuid
         ORDER BY revision DESC LIMIT 1;
        IF approval.state IS DISTINCT FROM 'approved'
          OR approval.revision IS DISTINCT FROM (reference->>'approval_revision')::integer
          OR s.occurred_on < (approval.recorded_at AT TIME ZONE 'Europe/Minsk')::date
        THEN RAISE EXCEPTION 'The supplier payment approval is stale or later than the statement'; END IF;

        SELECT * INTO STRICT e FROM accounting.entry WHERE id=NEW.entry_id AND organization_id=NEW.organization_id;
        SELECT * INTO STRICT origin FROM accounting.line WHERE entry_id=approval.expense_entry_id
          AND side='credit' AND account_code ~ '^60([.]|$)' AND category='liability' AND NOT cash;
        SELECT * INTO STRICT cash_line FROM accounting.line WHERE entry_id=e.id AND cash;
        SELECT * INTO mapping FROM accounting.bank_account_mapping
          WHERE id=approval.bank_mapping_id AND organization_id=NEW.organization_id;
        IF s.direction IS DISTINCT FROM 'payment' OR s.allocation_id IS NOT NULL OR s.payment_id IS NOT NULL
           OR s.occurred_on IS DISTINCT FROM e.operation_date
           OR e.posting_date<s.occurred_on OR NEW.posting_date IS DISTINCT FROM e.posting_date
           OR s.payer_name IS NULL OR lower(btrim(s.payer_name)) IS DISTINCT FROM lower(btrim(origin.dimensions->>'counterparty'))
           OR mapping.id IS NULL OR mapping.currency IS DISTINCT FROM s.currency
           OR ROW(mapping.provider,mapping.external_account) IS DISTINCT FROM ROW(s.source_provider,s.account_code)
           OR s.occurred_on<mapping.valid_from OR s.occurred_on>=mapping.valid_to
           OR NEW.snapshot #>> '{mapping,mapping_id}' IS DISTINCT FROM mapping.id::text
           OR EXISTS (SELECT 1 FROM accounting.bank_account_mapping other
              JOIN accounting.account a ON a.id=other.ledger_account_id
              WHERE other.organization_id=mapping.organization_id AND other.id<>mapping.id
                AND other.currency=mapping.currency AND other.dimensions::jsonb=mapping.dimensions::jsonb
                AND a.code=cash_line.account_code AND other.valid_from<=s.occurred_on
                AND (other.valid_to IS NULL OR s.occurred_on<other.valid_to))
           OR cash_line.account_id<>mapping.ledger_account_id OR cash_line.side<>'credit'
           OR cash_line.currency<>s.currency
           OR coalesce(cash_line.original_amount,cash_line.amount) IS DISTINCT FROM s.amount
           OR (CASE WHEN e.rule_version='bank-byn-v1' THEN cash_line.dimensions::jsonb-ARRAY['bank_statement','bank_transaction_id']
                    ELSE cash_line.dimensions::jsonb END) IS DISTINCT FROM mapping.dimensions::jsonb
           OR NEW.settlement_account IS DISTINCT FROM origin.account_code
           OR NEW.command::jsonb->'settlement_dimensions' IS DISTINCT FROM origin.dimensions::jsonb
           OR NOT EXISTS (SELECT 1 FROM accounting.line d WHERE d.entry_id=e.id AND d.side='debit'
                AND d.account_code=origin.account_code AND d.dimensions::jsonb=origin.dimensions::jsonb
                AND d.currency=approval.currency AND NOT d.cash AND d.category='liability'
                AND coalesce(d.original_amount,d.amount)=approval.amount)
        THEN RAISE EXCEPTION 'Statement must match the approved supplier, payable, nominal amount and bank account'; END IF;

        IF cash_line.amount>approval.limit_byn THEN
          RAISE EXCEPTION 'Statement amount exceeds the approved BYN limit';
        END IF;
        IF s.amount>accounting.supplier_plan_cash_minimum(
            NEW.organization_id,mapping.id,s.occurred_on,e.posting_date,e.id) THEN
          RAISE EXCEPTION 'Insufficient available funds on the approved bank account';
        END IF;
        cap := accounting.supplier_expense_plan_open(NEW.organization_id,origin,e.posting_date);
        current_cap := accounting.supplier_expense_plan_open(NEW.organization_id,origin,
          greatest(e.posting_date,(statement_timestamp() AT TIME ZONE 'Europe/Minsk')::date,
            accounting.supplier_plan_booked_through(NEW.organization_id,approval.expense_entry_id)));
        IF cap IS NULL OR cap<0 OR current_cap IS NULL OR current_cap<0
        THEN RAISE EXCEPTION 'Reconcile the open supplier payable before posting'; END IF;
        IF proof IS DISTINCT FROM jsonb_build_object(
          'plan_id',approval.plan_id,'approval_revision',approval.revision,'expense_entry_id',approval.expense_entry_id,
          'currency',approval.currency,'nominal',approval.amount::text,'actual_byn',cash_line.amount::text,
          'limit_byn',approval.limit_byn::text,'bank_mapping_id',approval.bank_mapping_id,'director',approval.actor)
        THEN RAISE EXCEPTION 'Supplier payment proof differs from the approved facts'; END IF;
        RETURN NULL;
      END $bank$;

      CREATE TRIGGER supplier_plan_bank_guard AFTER INSERT ON accounting.bank_import_receipt
      FOR EACH ROW EXECUTE FUNCTION accounting.supplier_plan_bank_guard();

      CREATE FUNCTION accounting.require_supplier_plan_bank_receipt() RETURNS trigger
      LANGUAGE plpgsql AS $ledger$
      DECLARE e accounting.entry;
      BEGIN
        SELECT * INTO STRICT e FROM accounting.entry WHERE id=NEW.entry_id;
        IF EXISTS (SELECT 1 FROM accounting.line cash WHERE cash.entry_id=e.id AND cash.cash AND cash.side='credit')
          AND accounting.supplier_plan_requires_approval(e.organization_id,NEW.account_code,
                   NEW.dimensions::jsonb,greatest(e.posting_date,(statement_timestamp() AT TIME ZONE 'Europe/Minsk')::date))
          AND NOT EXISTS (SELECT 1 FROM accounting.bank_import_receipt r
                  WHERE r.entry_id=e.id AND r.organization_id=e.organization_id)
        THEN RAISE EXCEPTION 'Supplier payment requires its exact approved bank receipt'; END IF;
        RETURN NULL;
      END $ledger$;
      CREATE CONSTRAINT TRIGGER require_supplier_plan_bank_receipt
      AFTER INSERT ON accounting.line DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
      WHEN (NEW.side='debit' AND NOT NEW.cash AND NEW.category='liability' AND NEW.account_code ~ '^60([.]|$)')
      EXECUTE FUNCTION accounting.require_supplier_plan_bank_receipt();

      CREATE FUNCTION accounting.reject_supplier_plan_bank_correction() RETURNS trigger
      LANGUAGE plpgsql AS $correct$
      BEGIN
        IF EXISTS (SELECT 1 FROM accounting.supplier_plan_fulfillment f WHERE f.entry_id=NEW.correction_of)
        THEN RAISE EXCEPTION 'An executed supplier payment plan needs statement reconciliation before correction'; END IF;
        RETURN NEW;
      END $correct$;
      CREATE TRIGGER reject_supplier_plan_bank_correction BEFORE INSERT ON accounting.entry
      FOR EACH ROW WHEN (NEW.correction_of IS NOT NULL)
      EXECUTE FUNCTION accounting.reject_supplier_plan_bank_correction();
    """)
    _change(OLD_HEAD, NEW_HEAD)
    _change(OLD_RESERVATIONS, NEW_RESERVATIONS)
    _change(OLD_PROJECTED, NEW_PROJECTED)
    _change(OLD_FX_BASIS, NEW_FX_BASIS, FX_GUARD)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.bank_import_receipt IN ACCESS EXCLUSIVE MODE;
      DO $history$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.supplier_plan_fulfillment) THEN
          RAISE EXCEPTION 'Cannot downgrade with fulfilled supplier payment plan history';
        END IF;
      END $history$;
    """)
    _change(NEW_FX_BASIS, OLD_FX_BASIS, FX_GUARD)
    _change(NEW_PROJECTED, OLD_PROJECTED)
    _change(NEW_RESERVATIONS, OLD_RESERVATIONS)
    _change(NEW_HEAD, OLD_HEAD)
    op.execute("""
      DROP TRIGGER require_supplier_plan_bank_receipt ON accounting.line;
      DROP FUNCTION accounting.require_supplier_plan_bank_receipt();
      DROP TRIGGER supplier_plan_bank_guard ON accounting.bank_import_receipt;
      DROP FUNCTION accounting.supplier_plan_bank_guard();
      DROP FUNCTION accounting.supplier_plan_cash_minimum(integer,integer,date,date,integer);
      DROP FUNCTION accounting.supplier_plan_cash_available(integer,integer,date,integer);
      DROP FUNCTION accounting.supplier_plan_requires_approval(integer,text,jsonb,date);
      DROP TRIGGER reject_supplier_plan_bank_correction ON accounting.entry;
      DROP FUNCTION accounting.reject_supplier_plan_bank_correction();
      DROP FUNCTION accounting.supplier_plan_booked_through(integer,integer);
      DROP VIEW accounting.supplier_plan_fulfillment;
      DROP INDEX accounting.uq_supplier_plan_fulfillment;
    """)
