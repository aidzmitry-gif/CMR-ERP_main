"""Validate statement-backed historical FX advances in the shared ledger."""
from alembic import op

revision = "0241"
down_revision = "0240"
branch_labels = None
depends_on = None

RECEIPT_SIG = "accounting.verify_foreign_bank_receipt(accounting.bank_import_receipt,accounting.entry,finance.bank_transaction)"
ADVANCE_SIG = (
    "accounting.verify_foreign_customer_advance(accounting.bank_import_receipt,accounting.entry,"
    "finance.bank_transaction,accounting.line,accounting.line,integer,jsonb,jsonb)"
)
CHANGES = (
    (
        "DECLARE posting jsonb := r.posting;",
        "DECLARE advance jsonb := proof->'customer_advance';\n    DECLARE posting jsonb := r.posting;",
    ),
    (
        "OR fx_policy->>'settlement_allocation' IS DISTINCT FROM 'proportional_carrying'\n"
        "         OR NOT (fx_policy->'monetary_accounts' ? r.settlement_account)",
        "OR (advance IS NULL AND (fx_policy->>'settlement_allocation' IS DISTINCT FROM 'proportional_carrying'\n"
        "         OR NOT (fx_policy->'monetary_accounts' ? r.settlement_account)))",
    ),
    (
        "settlement_line.dimensions::jsonb IS DISTINCT FROM cmd->'settlement_dimensions'",
        "settlement_line.dimensions::jsonb IS DISTINCT FROM "
        "(CASE WHEN advance IS NULL THEN cmd->'settlement_dimensions' ELSE advance->'dimensions' END)",
    ),
    (
        "settlement_line.category <> (CASE WHEN s.direction='receipt' THEN 'asset' ELSE 'liability' END)",
        "settlement_line.category <> (CASE WHEN s.direction='receipt' AND advance IS NULL "
        "THEN 'asset' ELSE 'liability' END)",
    ),
    (
        "      difference := cash_line.amount - (proof->>'allocated_book_amount')::numeric;",
        """      IF advance IS NOT NULL THEN
        PERFORM accounting.verify_foreign_customer_advance(
          r, e, s, cash_line, settlement_line, cardinality(booked), fx_policy, proof);
        RETURN;
      END IF;
      IF cmd ? 'advance_invoice_id' THEN
        RAISE EXCEPTION 'Foreign customer advance is missing reviewed invoice evidence';
      END IF;
      difference := cash_line.amount - (proof->>'allocated_book_amount')::numeric;""",
    ),
)


def _update_shared_guard(changes):
    for before, after in changes:
        op.execute(f"""
          DO $install$
          DECLARE body text := pg_get_functiondef('{RECEIPT_SIG}'::regprocedure);
          BEGIN
            IF strpos(body, $needle${before}$needle$)=0 THEN
              RAISE EXCEPTION 'Existing foreign bank guard differs from the expected baseline';
            END IF;
            EXECUTE replace(body, $needle${before}$needle$, $needle${after}$needle$);
          END $install$;
        """)


def upgrade():
    op.execute("""
    CREATE FUNCTION accounting.verify_foreign_customer_advance(
        r accounting.bank_import_receipt, e accounting.entry, s finance.bank_transaction,
        cash_line accounting.line, advance_line accounting.line, line_count integer,
        fx_policy jsonb, proof jsonb
    ) RETURNS void LANGUAGE plpgsql AS $$
    DECLARE advance jsonb := proof->'customer_advance';
    DECLARE cmd jsonb := r.command;
    DECLARE invoice sales.deal_document;
    DECLARE contract sales.deal_document;
    DECLARE package sales.document_package;
    DECLARE receipt sales.invoice_issuance_receipt;
    DECLARE cash_before record;
    DECLARE dimensions jsonb;
    DECLARE prior numeric;
    BEGIN
      PERFORM 1 FROM accounting.organization WHERE id=r.organization_id FOR UPDATE;
      IF line_count<>2 OR s.direction<>'receipt' OR cash_line.cash_activity<>'operating'
         OR cash_line.amount IS DISTINCT FROM (proof->>'allocated_book_amount')::numeric
         OR fx_policy->>'customer_advance_account' IS DISTINCT FROM advance_line.account_code
         OR split_part(advance_line.account_code,'.',1)<>'62'
         OR (fx_policy->'monetary_accounts' ? advance_line.account_code)
         OR advance_line.account_code IN (fx_policy->>'gain_account',fx_policy->>'loss_account')
         OR EXISTS (SELECT 1 FROM accounting.policy WHERE organization_id=r.organization_id
                    AND effective_from<=e.posting_date
                    AND (effective_from,id)>(SELECT effective_from,id FROM accounting.policy WHERE id=e.policy_id))
         OR advance_line.account_id IS DISTINCT FROM (
           SELECT a.id FROM accounting.account AS a
           WHERE a.organization_id=r.organization_id AND a.code=advance_line.account_code
             AND a.valid_from<=e.posting_date ORDER BY a.valid_from DESC,a.id DESC LIMIT 1
         ) OR NOT EXISTS (
           SELECT 1 FROM accounting.account AS a WHERE a.id=advance_line.account_id
             AND a.category='liability' AND a.currency_tracking AND NOT a.cash AND NOT a.quantity_tracking
         ) THEN
        RAISE EXCEPTION 'Foreign customer advance requires a historical liability and incoming bank receipt';
      END IF;

      SELECT d.* INTO invoice FROM sales.deal_document AS d
        JOIN sales.deal_ownership AS own ON own.deal_id=d.deal_id AND own.organization_id=r.organization_id
        WHERE d.id=(cmd->>'advance_invoice_id')::int FOR NO KEY UPDATE OF d;
      SELECT * INTO receipt FROM sales.invoice_issuance_receipt WHERE document_id=invoice.id;
      SELECT * INTO package FROM sales.document_package
        WHERE id=(advance->>'package_id')::int AND invoice_id=invoice.id AND deal_id=invoice.deal_id;
      SELECT * INTO contract FROM sales.deal_document WHERE id=package.contract_id AND deal_id=invoice.deal_id;
      IF invoice.id IS NULL OR invoice.kind<>'invoice' OR invoice.status NOT IN ('issued','posted')
         OR invoice.superseded_by_id IS NOT NULL OR invoice.issued_at IS NULL
         OR invoice.id IS DISTINCT FROM (advance->>'invoice_id')::int
         OR invoice.version IS DISTINCT FROM (advance->>'invoice_version')::int
         OR invoice.snapshot_json->>'currency' IS DISTINCT FROM s.currency
         OR invoice.snapshot_json->>'document_date' IS DISTINCT FROM advance->>'invoice_date'
         OR (advance->>'invoice_date')::date > s.occurred_on
         OR invoice.amount IS DISTINCT FROM (advance->>'invoice_amount')::numeric
         OR invoice.amount IS DISTINCT FROM (invoice.snapshot_json->>'amount')::numeric
         OR invoice.content_sha256 IS DISTINCT FROM advance->>'invoice_sha256'
         OR invoice.snapshot_json->>'issuance_mode' IS DISTINCT FROM 'erp_issuance_v1'
         OR invoice.snapshot_json->>'document_id' IS DISTINCT FROM invoice.id::text
         OR invoice.snapshot_json->>'organization_id' IS DISTINCT FROM r.organization_id::text
         OR invoice.snapshot_json->>'version' IS DISTINCT FROM invoice.version::text
         OR receipt.organization_id IS DISTINCT FROM r.organization_id
         OR receipt.deal_id IS DISTINCT FROM invoice.deal_id OR receipt.document_version IS DISTINCT FROM invoice.version
         OR receipt.content_sha256 IS DISTINCT FROM invoice.content_sha256 OR receipt.actor IS DISTINCT FROM invoice.issued_by
         OR encode(sha256(convert_to(invoice.original_html,'UTF8')),'hex') IS DISTINCT FROM receipt.content_sha256
         OR encode(sha256(convert_to(sales.invoice_original_json(invoice.snapshot_json),'UTF8')),'hex')
              IS DISTINCT FROM receipt.snapshot_digest
         OR advance->'issuance_receipt' IS DISTINCT FROM jsonb_build_object(
              'document_id',receipt.document_id,'request_key',receipt.request_key,
              'request_hash',receipt.request_hash,'snapshot_digest',receipt.snapshot_digest)
         OR package.id IS NULL OR package.content_sha256 IS DISTINCT FROM advance->>'package_sha256'
         OR (SELECT count(*) FROM sales.document_package WHERE invoice_id=invoice.id)<>1
         OR contract.id IS NULL OR contract.kind<>'contract' OR contract.status NOT IN ('issued','posted','paid')
         OR contract.superseded_by_id IS NOT NULL OR contract.issued_at IS NULL
         OR contract.id IS DISTINCT FROM (advance->>'contract_id')::int
         OR contract.version IS DISTINCT FROM (advance->>'contract_version')::int
         OR contract.number IS DISTINCT FROM advance->>'contract_number'
         OR contract.content_sha256 IS DISTINCT FROM advance->>'contract_sha256'
         OR (contract.snapshot_json->>'amount')::numeric IS DISTINCT FROM contract.amount
         OR encode(sha256(convert_to(contract.original_html,'UTF8')),'hex') IS DISTINCT FROM contract.content_sha256
         OR package.original_html IS DISTINCT FROM invoice.original_html
              || '<div style="page-break-before:always"></div>' || contract.original_html
         OR encode(sha256(convert_to(package.original_html,'UTF8')),'hex') IS DISTINCT FROM package.content_sha256
         OR invoice.snapshot_json->'seller'->>'unp' IS DISTINCT FROM contract.snapshot_json->'seller'->>'unp'
         OR invoice.snapshot_json->'seller'->>'name' IS DISTINCT FROM contract.snapshot_json->'seller'->>'name'
         OR invoice.snapshot_json->'party'->>'legal_entity_id'
              IS DISTINCT FROM contract.snapshot_json->'party'->>'legal_entity_id'
         OR invoice.snapshot_json->'party'->>'branch_id' IS DISTINCT FROM contract.snapshot_json->'party'->>'branch_id'
         OR nullif(btrim(s.payer_unp),'') IS NULL
         OR s.payer_unp IS DISTINCT FROM invoice.snapshot_json->'buyer'->>'unp'
         OR invoice.snapshot_json->'buyer'->>'counterparty_id'
              IS DISTINCT FROM invoice.snapshot_json->'party'->>'legal_entity_id' THEN
        RAISE EXCEPTION 'Foreign customer advance requires its owned issued invoice, contract and bank payer';
      END IF;
      dimensions := jsonb_build_object(
        'counterparty',invoice.snapshot_json->'buyer'->>'name',
        'counterparty_id',invoice.snapshot_json->'buyer'->>'counterparty_id','counterparty_unp',s.payer_unp,
        'contract',contract.number,'contract_id',contract.id::text,'contract_version',contract.version::text,
        'contract_source','sales','contract_title','Договор продажи','settlement_document','customer-advance:fx:'||invoice.id
      );
      IF nullif(btrim(dimensions->>'counterparty'),'') IS NULL OR dimensions->>'counterparty_id' IS NULL
         OR advance_line.dimensions::jsonb IS DISTINCT FROM dimensions
         OR (cmd->'settlement_dimensions' IS DISTINCT FROM '{}'::jsonb
             AND cmd->'settlement_dimensions' IS DISTINCT FROM dimensions)
         OR EXISTS (SELECT 1 FROM wms.physical_shipment_act WHERE organization_id=r.organization_id
                    AND document_id=invoice.id)
         OR EXISTS (SELECT 1 FROM accounting.line l JOIN accounting.entry h ON h.id=l.entry_id
                    WHERE h.organization_id=r.organization_id
                      AND l.dimensions->>'settlement_document'='sales:document:'||invoice.id) THEN
        RAISE EXCEPTION 'Foreign customer advance has wrong analytics or existing fulfillment';
      END IF;
      SELECT coalesce(sum(amount),0) INTO prior FROM accounting.bank_import_receipt
        WHERE organization_id=r.organization_id AND command->>'advance_invoice_id'=invoice.id::text;
      SELECT * INTO cash_before FROM accounting.foreign_bank_position_at_entry(e, cash_line, s.currency);
      IF invoice.amount < prior+s.amount
         OR prior IS DISTINCT FROM (advance->>'prior_original')::numeric
         OR invoice.amount-prior-s.amount IS DISTINCT FROM (advance->>'remaining_original')::numeric
         OR cash_before.original<0 OR cash_before.book<0
         OR cash_before.original IS DISTINCT FROM (proof->>'cash_original_before')::numeric
         OR cash_before.original+s.amount IS DISTINCT FROM (proof->>'cash_original_after')::numeric
         OR cash_before.book+cash_line.amount IS DISTINCT FROM (proof->>'cash_book_after')::numeric THEN
        RAISE EXCEPTION 'Foreign customer advance exceeds its invoice or differs from the bank history';
      END IF;
    END $$;

    CREATE FUNCTION accounting.require_foreign_customer_advance_receipt() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      IF NOT EXISTS (
        SELECT 1 FROM accounting.bank_import_receipt r JOIN accounting.entry e ON e.id=r.entry_id
        WHERE r.entry_id=NEW.entry_id AND e.rule_version='bank-fx-v1'
          AND r.snapshot::jsonb->'foreign_settlement'->'customer_advance'->'dimensions'=NEW.dimensions::jsonb
      ) THEN
        RAISE EXCEPTION 'Foreign customer advance requires an immutable statement receipt';
      END IF;
      RETURN NEW;
    END $$;
    CREATE CONSTRAINT TRIGGER require_foreign_customer_advance_receipt
      AFTER INSERT ON accounting.line DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
      WHEN (NEW.dimensions->>'settlement_document' LIKE 'customer-advance:fx:%')
      EXECUTE FUNCTION accounting.require_foreign_customer_advance_receipt();
    """)
    _update_shared_guard(CHANGES)


def downgrade():
    op.execute("""
    DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM accounting.bank_import_receipt WHERE command->>'advance_invoice_id' IS NOT NULL) THEN
        RAISE EXCEPTION 'Foreign customer advance history requires its receipt guard';
      END IF;
    END $$;
    DROP TRIGGER require_foreign_customer_advance_receipt ON accounting.line;
    DROP FUNCTION accounting.require_foreign_customer_advance_receipt();
    """)
    _update_shared_guard([(after, before) for before, after in reversed(CHANGES)])
    op.execute(f"DROP FUNCTION {ADVANCE_SIG}")
