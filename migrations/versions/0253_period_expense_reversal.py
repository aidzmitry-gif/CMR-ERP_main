"""Atomic reversal of a fully unpaid BYN period expense."""

from alembic import op

revision = "0253"
down_revision = "0252"
branch_labels = None
depends_on = None

PLAIN = "IF NEW.correction_of IS NOT NULL AND EXISTS ("
WITH_REVERSAL = """IF NEW.correction_of IS NOT NULL AND EXISTS (
    SELECT 1 FROM accounting.entry WHERE id=NEW.correction_of AND operation='period_expense_reversal'
  ) THEN
    RAISE EXCEPTION 'An expense reversal cannot be changed by a generic correction';
  END IF;
  IF NEW.correction_of IS NOT NULL AND NEW.operation <> 'period_expense_reversal' AND EXISTS ("""

SCHEMA = """
CREATE TABLE accounting.period_expense_reversal (
    entry_id integer PRIMARY KEY REFERENCES accounting.entry(id),
    original_entry_id integer NOT NULL UNIQUE REFERENCES accounting.late_cost_receipt(entry_id),
    organization_id integer NOT NULL REFERENCES accounting.organization(id),
    request_key varchar(36) NOT NULL,
    command jsonb NOT NULL,
    basis jsonb NOT NULL,
    basis_digest varchar(64) NOT NULL CHECK (basis_digest ~ '^[a-f0-9]{64}$'),
    vat_links jsonb NOT NULL CHECK (jsonb_typeof(vat_links)='array'),
    UNIQUE (organization_id,request_key)
);

CREATE FUNCTION accounting.period_expense_reference(candidate jsonb, payable jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $sql$
  SELECT (nullif(btrim(candidate->>'counterparty'),'') IS NULL
          OR btrim(candidate->>'counterparty')=payable->>'counterparty')
     AND (nullif(btrim(candidate->>'contract'),'') IS NULL
          OR btrim(candidate->>'contract')=payable->>'contract')
     AND (btrim(candidate->>'settlement_document')=payable->>'settlement_document'
          OR btrim(candidate->>'settlement_document_number')=payable->>'settlement_document'
          OR (nullif(btrim(candidate->>'settlement_document'),'') IS NULL
              AND nullif(btrim(candidate->>'settlement_document_number'),'') IS NULL
              AND btrim(candidate->>'counterparty')=payable->>'counterparty'))
$sql$;

CREATE FUNCTION accounting.period_expense_reversal_basis(org integer, expense integer, cutoff_entry integer)
RETURNS jsonb LANGUAGE plpgsql STABLE AS $basis$
DECLARE receipt accounting.late_cost_receipt; original accounting.entry;
        payable accounting.line; vat jsonb; vat_count integer; document jsonb;
BEGIN
  SELECT * INTO receipt FROM accounting.late_cost_receipt
    WHERE organization_id=org AND expense_id=expense;
  SELECT * INTO original FROM accounting.entry WHERE id=receipt.entry_id AND organization_id=org;
  SELECT r.document::jsonb INTO document FROM procurement.additional_expense_revision r
    JOIN procurement.additional_expense_document d ON d.id=r.expense_id AND d.organization_id=org
    WHERE r.expense_id=expense AND r.version=receipt.source_version;
  IF original.id IS NULL OR original.operation<>'inventory_late_cost'
     OR original.rule_version<>'late-cost-byn-v1'
     OR original.source IS DISTINCT FROM ('procurement:additional-expense:' || expense)
     OR document->>'expense_scope' IS DISTINCT FROM 'period' THEN
    RETURN jsonb_build_object('error','There is no posted BYN period expense for this document');
  END IF;
  IF cutoff_entry IS NULL AND EXISTS (SELECT 1 FROM accounting.period_expense_reversal
                                      WHERE original_entry_id=original.id) THEN
    RETURN jsonb_build_object('error','This period expense is already reversed');
  END IF;
  SELECT * INTO payable FROM accounting.line
    WHERE entry_id=original.id AND side='credit' AND account_code ~ '^60([.]|$)';
  IF payable.id IS NULL OR EXISTS (SELECT 1 FROM accounting.line
      WHERE entry_id=original.id AND (currency<>'BYN' OR quantity IS NOT NULL OR cash)) THEN
    RETURN jsonb_build_object('error','Period expense has no authenticated supplier liability');
  END IF;
  IF EXISTS (
    SELECT 1 FROM accounting.entry e JOIN accounting.line l ON l.entry_id=e.id
    WHERE e.organization_id=org AND e.id<>original.id AND (cutoff_entry IS NULL OR e.id<cutoff_entry)
      AND l.account_code ~ '^60([.]|$)'
      AND accounting.period_expense_reference(l.dimensions::jsonb,payable.dimensions::jsonb)
  ) THEN
    RETURN jsonb_build_object('error','Supplier expense has settlements or ambiguous ledger movements');
  END IF;
  SELECT count(*), coalesce(jsonb_agg(jsonb_build_object('original_line_id',l.id,
      'original_register_id',v.id) ORDER BY l.id),'[]'::jsonb) INTO vat_count, vat
    FROM accounting.line l JOIN accounting.input_vat_register_entry v
      ON v.line_id=l.id AND v.entry_id=l.entry_id AND v.organization_id=org
    WHERE l.entry_id=original.id AND l.account_code ~ '^18([.]|$)';
  IF vat_count<>(SELECT count(*) FROM accounting.line
                     WHERE entry_id=original.id AND account_code ~ '^18([.]|$)') THEN
    RETURN jsonb_build_object('error','Classify the original input VAT lines before reversing this expense');
  END IF;
  RETURN jsonb_build_object('expense_id',expense,'entry_id',original.id,'source_version',receipt.source_version,
      'entry_digest',original.digest,'invoice_reference',document->>'invoice_reference',
      'payable_line_id',payable.id,'payable_byn',payable.amount::text,'vat',vat);
END $basis$;

CREATE FUNCTION accounting.verify_period_expense_reversal(target integer) RETURNS void LANGUAGE plpgsql AS $check$
DECLARE r accounting.period_expense_reversal; e accounting.entry; b jsonb;
        expected jsonb; actual jsonb; vat jsonb;
BEGIN
  SELECT * INTO r FROM accounting.period_expense_reversal WHERE entry_id=target;
  SELECT * INTO e FROM accounting.entry WHERE id=target;
  IF r.entry_id IS NULL OR e.organization_id IS DISTINCT FROM r.organization_id
     OR e.operation IS DISTINCT FROM 'period_expense_reversal' OR e.rule_version IS DISTINCT FROM 'period-expense-reversal-v1'
     OR e.correction_of IS DISTINCT FROM r.original_entry_id OR e.opening OR e.source_version<>1
     OR e.source IS DISTINCT FROM ('period-expense-reversal:' || r.original_entry_id)
     OR e.posting_date IS DISTINCT FROM (r.command->>'posting_date')::date
     OR e.operation_date IS DISTINCT FROM e.posting_date OR e.document_date IS DISTINCT FROM e.posting_date
     OR e.policy_id IS DISTINCT FROM (r.command->>'policy_id')::integer
     OR e.explanation IS DISTINCT FROM r.command->>'reason'
     OR nullif(btrim(r.command->>'document_reference'),'') IS NULL THEN
    RAISE EXCEPTION 'Period expense reversal requires its exact reviewed receipt';
  END IF;
  b := accounting.period_expense_reversal_basis(r.organization_id,(r.basis->>'expense_id')::integer,target);
  IF b ? 'error' OR b IS DISTINCT FROM r.basis OR (b->>'entry_id')::integer IS DISTINCT FROM r.original_entry_id
     OR r.command->>'document_reference'=b->>'invoice_reference' THEN
    RAISE EXCEPTION 'Period expense reversal requires the original fully unpaid supplier liability';
  END IF;
  IF EXISTS (
    SELECT 1 FROM accounting.entry later JOIN accounting.line l ON l.entry_id=later.id
    JOIN accounting.line payable ON payable.id=(b->>'payable_line_id')::integer
    WHERE later.organization_id=r.organization_id AND later.id>target AND l.account_code ~ '^60([.]|$)'
      AND accounting.period_expense_reference(l.dimensions::jsonb,payable.dimensions::jsonb)
  ) THEN
    RAISE EXCEPTION 'The supplier expense reference is already reversed or the new settlement reference is incomplete';
  END IF;
  SELECT jsonb_agg(jsonb_build_array(account_code, category, cash, currency, amount, quantity, dimensions::jsonb,
    CASE side WHEN 'debit' THEN 'credit' ELSE 'debit' END) ORDER BY id) INTO expected
    FROM accounting.line WHERE entry_id=r.original_entry_id;
  SELECT jsonb_agg(jsonb_build_array(account_code, category, cash, currency, amount, quantity, dimensions::jsonb,
    side) ORDER BY id) INTO actual FROM accounting.line WHERE entry_id=target;
  IF actual IS DISTINCT FROM expected THEN
    RAISE EXCEPTION 'Period expense reversal must mirror its original accounting lines';
  END IF;
  IF e.digest IS DISTINCT FROM accounting.financial_sha(accounting.financial_posting_body(target))
     OR r.basis_digest IS DISTINCT FROM accounting.financial_sha(jsonb_build_object(
        'command',r.command,'basis',r.basis,'posting',e.digest)) THEN
    RAISE EXCEPTION 'Period expense reversal receipt and ledger digest disagree';
  END IF;
  IF (jsonb_array_length(b->'vat')=0 AND r.command->'vat' IS DISTINCT FROM 'null'::jsonb)
     OR (jsonb_array_length(b->'vat')>0 AND (
         coalesce(r.command #>> '{vat,eschf_status}','') NOT IN ('provided','not_required')
         OR ((r.command #>> '{vat,eschf_status}'='provided')
             IS DISTINCT FROM (nullif(btrim(r.command #>> '{vat,eschf_identifier}'),'') IS NOT NULL)))) THEN
    RAISE EXCEPTION 'Expense reversal requires reviewed correction evidence for the original VAT lines';
  END IF;
  WITH original AS (
    SELECT id,row_number() OVER (ORDER BY id) AS ordinal FROM accounting.line WHERE entry_id=r.original_entry_id
  ), reversed AS (
    SELECT id,row_number() OVER (ORDER BY id) AS ordinal FROM accounting.line WHERE entry_id=target
  )
  SELECT coalesce(jsonb_agg(jsonb_build_object('original_register_id', old_v.id,
      'reversal_register_id', new_v.id) ORDER BY original.id),'[]'::jsonb) INTO vat
    FROM jsonb_to_recordset(b->'vat') AS v(original_line_id integer, original_register_id integer)
    JOIN original ON original.id=v.original_line_id JOIN reversed USING (ordinal)
    JOIN accounting.input_vat_register_entry old_v ON old_v.id=v.original_register_id
    JOIN accounting.input_vat_register_entry new_v ON new_v.entry_id=target AND new_v.line_id=reversed.id
      AND new_v.organization_id=r.organization_id AND new_v.side='credit'
      AND new_v.invoice_reference=r.command->>'document_reference'
      AND new_v.tax_period=to_char(e.posting_date,'YYYY-MM')
      AND new_v.actor=e.actor AND new_v.deduction_status='not_eligible'
      AND new_v.eschf_status=r.command #>> '{vat,eschf_status}'
      AND new_v.eschf_identifier IS NOT DISTINCT FROM (r.command #>> '{vat,eschf_identifier}')
      AND new_v.right_basis=r.command #>> '{vat,right_basis}'
      AND new_v.evidence=r.command #>> '{vat,evidence}';
  IF vat IS DISTINCT FROM r.vat_links OR jsonb_array_length(vat)<>jsonb_array_length(b->'vat') THEN
    RAISE EXCEPTION 'Period expense reversal requires linked input VAT adjustments';
  END IF;
END $check$;

CREATE FUNCTION accounting.check_period_expense_reversal() RETURNS trigger LANGUAGE plpgsql AS $trigger$
BEGIN
  IF TG_TABLE_NAME='entry' THEN
    IF NOT EXISTS (SELECT 1 FROM accounting.access_grant g
                   WHERE g.organization_id=NEW.organization_id AND g.subject=NEW.actor
                     AND g.role='chief') THEN
      RAISE EXCEPTION 'Expense reversal requires accounting write access';
    END IF;
    IF NEW.policy_id IS DISTINCT FROM (SELECT id FROM accounting.policy
         WHERE organization_id=NEW.organization_id AND effective_from<=NEW.posting_date
         ORDER BY effective_from DESC LIMIT 1) THEN
      RAISE EXCEPTION 'Expense reversal requires the policy effective on its date';
    END IF;
    PERFORM accounting.verify_period_expense_reversal(NEW.id);
  ELSE PERFORM accounting.verify_period_expense_reversal(NEW.entry_id); END IF;
  RETURN NULL;
END $trigger$;

CREATE CONSTRAINT TRIGGER complete_period_expense_reversal_entry AFTER INSERT ON accounting.entry
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
  WHEN (NEW.operation='period_expense_reversal' OR NEW.source LIKE 'period-expense-reversal:%'
        OR NEW.rule_version='period-expense-reversal-v1')
  EXECUTE FUNCTION accounting.check_period_expense_reversal();
CREATE CONSTRAINT TRIGGER complete_period_expense_reversal_receipt AFTER INSERT ON accounting.period_expense_reversal
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION accounting.check_period_expense_reversal();

CREATE FUNCTION accounting.reject_period_expense_reversal_mutation() RETURNS trigger LANGUAGE plpgsql AS $trigger$
BEGIN
  RAISE EXCEPTION 'Period expense reversal receipt is immutable';
END $trigger$;
CREATE TRIGGER immutable_period_expense_reversal BEFORE UPDATE OR DELETE OR TRUNCATE
  ON accounting.period_expense_reversal FOR EACH STATEMENT
  EXECUTE FUNCTION accounting.reject_period_expense_reversal_mutation();

CREATE FUNCTION accounting.reject_settlement_after_period_expense_reversal() RETURNS trigger LANGUAGE plpgsql AS $trigger$
BEGIN
  IF EXISTS (
    SELECT 1 FROM accounting.entry e JOIN accounting.period_expense_reversal r
      ON r.organization_id=e.organization_id AND r.entry_id<>NEW.entry_id
    JOIN accounting.line payable ON payable.id=(r.basis->>'payable_line_id')::integer
    WHERE e.id=NEW.entry_id AND accounting.period_expense_reference(NEW.dimensions::jsonb,payable.dimensions::jsonb)
  ) THEN
    RAISE EXCEPTION 'The supplier expense reference is already reversed or the new settlement reference is incomplete';
  END IF;
  RETURN NEW;
END $trigger$;
CREATE TRIGGER protect_reversed_period_expense_settlement BEFORE INSERT ON accounting.line
  FOR EACH ROW WHEN (NEW.account_code ~ '^60([.]|$)')
  EXECUTE FUNCTION accounting.reject_settlement_after_period_expense_reversal();
"""


def _permit_reversal(old, new):
    op.execute(f"""
        DO $replace$
        DECLARE body text := pg_get_functiondef('accounting.reject_direct_late_cost_correction()'::regprocedure);
        BEGIN
          IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
            RAISE EXCEPTION 'Unexpected late-cost correction guard';
          END IF;
          EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
        END $replace$;
    """)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(SCHEMA)
        _permit_reversal(PLAIN, WITH_REVERSAL)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE accounting.period_expense_reversal IN ACCESS EXCLUSIVE MODE;
        DO $history$ BEGIN
          IF EXISTS (SELECT 1 FROM accounting.period_expense_reversal) THEN
            RAISE EXCEPTION 'Cannot downgrade with period expense reversals';
          END IF;
        END $history$;
        DROP TRIGGER protect_reversed_period_expense_settlement ON accounting.line;
        DROP TRIGGER complete_period_expense_reversal_entry ON accounting.entry;
        DROP TABLE accounting.period_expense_reversal;
        DROP FUNCTION accounting.reject_settlement_after_period_expense_reversal();
        DROP FUNCTION accounting.reject_period_expense_reversal_mutation();
        DROP FUNCTION accounting.check_period_expense_reversal();
        DROP FUNCTION accounting.verify_period_expense_reversal(integer);
        DROP FUNCTION accounting.period_expense_reversal_basis(integer,integer,integer);
        DROP FUNCTION accounting.period_expense_reference(jsonb,jsonb);
    """)
    _permit_reversal(WITH_REVERSAL, PLAIN)
