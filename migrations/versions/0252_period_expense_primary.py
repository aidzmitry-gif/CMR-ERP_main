"""Authenticate expenses recognized without inventory and protect posted allocations."""

from alembic import op

revision = "0252"
down_revision = "0251"
branch_labels = None
depends_on = None

OLD_SCOPE = "IF jsonb_array_length(NEW.document::jsonb->'receipt_lines') = 0"
NEW_SCOPE = """IF (NEW.document->>'expense_scope' IS NULL
        AND jsonb_array_length(NEW.document::jsonb->'receipt_lines') = 0)
    OR (NEW.document->>'expense_scope' IS NOT NULL AND (
        NEW.document->>'expense_scope' <> 'period' OR NEW.document->>'currency' IS DISTINCT FROM 'BYN'
        OR jsonb_array_length(NEW.document::jsonb->'receipt_lines') <> 0))"""
OLD_POOL_LINK = "WHERE p.late_entry_id=c.entry_id AND p.organization_id=h.organization_id"
NEW_POOL_LINK = OLD_POOL_LINK + " AND r.document->>'expense_scope' IS DISTINCT FROM 'period'"
OLD_POOL_EVIDENCE = "IF p.preview->'command' IS DISTINCT FROM p.command"
NEW_POOL_EVIDENCE = """IF EXISTS (
        SELECT 1 FROM procurement.additional_expense_document d
        JOIN LATERAL (
          SELECT r.document FROM procurement.additional_expense_revision r
          WHERE r.expense_id=d.id ORDER BY r.version DESC LIMIT 1
        ) latest ON true
        WHERE d.organization_id=p.organization_id
          AND (d.id::text=p.preview->>'expense_id' OR to_jsonb(d.id)=p.preview->'expense_id')
          AND latest.document->>'expense_scope'='period'
      ) THEN
        RAISE EXCEPTION 'Period expense cannot use an inventory pool package';
      END IF;
      """ + OLD_POOL_EVIDENCE

GUARDS = """
CREATE FUNCTION accounting.require_period_expense_allocation() RETURNS trigger LANGUAGE plpgsql AS $guard$
DECLARE source_doc jsonb; allocation jsonb; settlement_account text; total numeric;
BEGIN
  SELECT document::jsonb INTO source_doc FROM procurement.additional_expense_revision
    WHERE expense_id=NEW.expense_id AND version=NEW.source_version;
  IF source_doc->>'expense_scope' IS DISTINCT FROM 'period' THEN RETURN NULL; END IF;
  allocation := NEW.command::jsonb->'allocation';
  settlement_account := NEW.command::jsonb #>> '{accounts,settlement_account}';
  total := (source_doc->>'amount')::numeric;
  IF source_doc->>'currency' IS DISTINCT FROM 'BYN' OR total IS NULL OR total <= 0
     OR NEW.command::jsonb ? 'command_version'
     OR allocation->'conversion' IS DISTINCT FROM 'null'::jsonb
     OR (allocation->>'capitalizable_amount_byn')::numeric IS DISTINCT FROM 0
     OR (allocation->>'excluded_amount_byn')::numeric IS DISTINCT FROM total
     OR (NEW.calculation->>'source_amount_byn')::numeric IS DISTINCT FROM total
     OR (NEW.calculation->>'amount_byn')::numeric IS DISTINCT FROM 0
     OR NEW.calculation::jsonb->'shares' IS DISTINCT FROM '[]'::jsonb
     OR NEW.calculation::jsonb #> '{history,document}' IS DISTINCT FROM source_doc
     OR NEW.calculation::jsonb #> '{history,receipt_sources}' IS DISTINCT FROM '[]'::jsonb
     OR coalesce(settlement_account, '') !~ '^60([.]|$)'
     OR NOT EXISTS (SELECT 1 FROM accounting.entry e
                     WHERE e.id=NEW.entry_id AND e.rule_version='late-cost-byn-v1'
                       AND e.document_date=(source_doc->>'document_date')::date
                       AND e.operation_date=(source_doc->>'operation_date')::date
                       AND e.posting_date=(allocation->>'posting_date')::date
                       AND e.policy_id=(allocation->>'policy_id')::integer)
     OR (SELECT count(*) FROM accounting.line l WHERE l.entry_id=NEW.entry_id AND l.side='credit') <> 1
     OR NOT EXISTS (
       SELECT 1 FROM accounting.line l WHERE l.entry_id=NEW.entry_id AND l.side='credit'
           AND l.account_code=settlement_account AND l.category='liability' AND l.amount=total
           AND l.dimensions::jsonb=jsonb_build_object('counterparty',source_doc->'supplier',
                 'contract',source_doc->'contract','settlement_document',source_doc->'invoice_reference')
     ) OR EXISTS (
       WITH booked AS (
         SELECT l.account_code AS account, l.amount, l.dimensions::jsonb AS dimensions
           FROM accounting.line l WHERE l.entry_id=NEW.entry_id AND l.side='debit'
       ), classified AS (
         SELECT x.account, x.amount_byn AS amount, x.dimensions
           FROM jsonb_to_recordset(NEW.command::jsonb #> '{accounts,excluded_costs}')
                AS x(account text, amount_byn numeric, dimensions jsonb)
       )
       (SELECT * FROM booked EXCEPT ALL SELECT * FROM classified)
       UNION ALL
       (SELECT * FROM classified EXCEPT ALL SELECT * FROM booked)
     ) OR EXISTS (
       SELECT 1 FROM accounting.line l WHERE l.entry_id=NEW.entry_id AND l.side='debit'
         AND (l.account_code !~ '^(18|44|90|91)([.]|$)' OR l.amount <= 0
              OR l.category <> CASE WHEN l.account_code ~ '^18([.]|$)' THEN 'asset' ELSE 'expense' END
              OR l.quantity IS NOT NULL OR l.cash)
     ) THEN
    RAISE EXCEPTION 'Period expense must match its fully classified supplier document without inventory';
  END IF;
  RETURN NULL;
END $guard$;

CREATE CONSTRAINT TRIGGER complete_period_expense_allocation AFTER INSERT ON accounting.late_cost_receipt
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION accounting.require_period_expense_allocation();

CREATE FUNCTION accounting.reject_direct_late_cost_correction() RETURNS trigger LANGUAGE plpgsql AS $guard$
BEGIN
  IF NEW.correction_of IS NOT NULL AND EXISTS (
    SELECT 1 FROM accounting.entry e
    JOIN accounting.late_cost_receipt r ON r.entry_id=e.id AND r.organization_id=e.organization_id
    JOIN procurement.additional_expense_revision d ON d.expense_id=r.expense_id AND d.version=r.source_version
    WHERE e.id=NEW.correction_of AND e.operation='inventory_late_cost'
      AND d.document->>'expense_scope'='period'
  ) THEN
    RAISE EXCEPTION 'Period expense requires a dedicated reversal of its documented cost allocations';
  END IF;
  RETURN NEW;
END $guard$;

CREATE TRIGGER reject_direct_late_cost_correction BEFORE INSERT ON accounting.entry
    FOR EACH ROW EXECUTE FUNCTION accounting.reject_direct_late_cost_correction();
CREATE CONSTRAINT TRIGGER reject_deferred_late_cost_correction AFTER INSERT ON accounting.entry
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.correction_of IS NOT NULL)
    EXECUTE FUNCTION accounting.reject_direct_late_cost_correction();
"""


def _replace(function, old, new):
    op.execute(f"""
        DO $change$
        DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
        BEGIN
            IF cardinality(string_to_array(body,$old${old}$old$)) <> 2 THEN
                RAISE EXCEPTION 'Unexpected additional expense source check';
            END IF;
            EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
        END
        $change$;
    """)


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        _replace("procurement.guard_additional_expense_revision()", OLD_SCOPE, NEW_SCOPE)
        _replace("procurement.check_additional_expense(integer)", OLD_POOL_LINK, NEW_POOL_LINK)
        _replace("accounting.verify_late_pool_package(integer)", OLD_POOL_EVIDENCE, NEW_POOL_EVIDENCE)
        op.execute(GUARDS)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        LOCK TABLE procurement.additional_expense_revision IN ACCESS EXCLUSIVE MODE;
        DO $history$
        BEGIN
          IF EXISTS (SELECT 1 FROM procurement.additional_expense_revision WHERE document->>'expense_scope'='period') THEN
            RAISE EXCEPTION 'Cannot downgrade with period expense history';
          END IF;
        END $history$;
        DROP TRIGGER complete_period_expense_allocation ON accounting.late_cost_receipt;
        DROP FUNCTION accounting.require_period_expense_allocation();
        DROP TRIGGER reject_deferred_late_cost_correction ON accounting.entry;
        DROP TRIGGER reject_direct_late_cost_correction ON accounting.entry;
        DROP FUNCTION accounting.reject_direct_late_cost_correction();
    """)
    _replace("accounting.verify_late_pool_package(integer)", NEW_POOL_EVIDENCE, OLD_POOL_EVIDENCE)
    _replace("procurement.check_additional_expense(integer)", NEW_POOL_LINK, OLD_POOL_LINK)
    _replace("procurement.guard_additional_expense_revision()", NEW_SCOPE, OLD_SCOPE)
