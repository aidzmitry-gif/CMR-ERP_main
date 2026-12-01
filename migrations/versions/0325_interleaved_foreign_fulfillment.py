"""Replay the same foreign advance when service acts precede or alternate with WMS issues."""
from importlib import import_module
from pathlib import Path

from alembic import op

revision = "0325"
down_revision = "0324"
branch_labels = None
depends_on = None

SERVICE_HISTORY = ("accounting.foreign_service_history(integer,sales.deal_document,sales.deal_document,"
                   "date,jsonb,integer[],integer,text)")
SERVICE_VALUE = "accounting.verify_first_foreign_service_value_for_post(integer,integer,date,jsonb,jsonb,integer)"
SHIPMENT_HISTORY = "accounting.verify_fx_shipment_history(integer,integer,jsonb,text)"
CLAIMS = "accounting.fx_shipment_advance_claims(jsonb)"
INTERIM = "accounting.fx_shipment_interim_payments(integer,integer,jsonb)"
POSITION = "accounting.fx_return_invoice_position(accounting.entry,text,jsonb,text,boolean)"
SHIPMENT_VALUES = (
    "accounting.verify_fx_shipment_value(integer,integer,jsonb)",
    "accounting.verify_fx_shipment_value_for_write(integer,integer,jsonb,text)",
)
PATCHES = (
    (SERVICE_HISTORY, "IF previous.entry_id<=(shipment->>'last_anchor')::integer OR previous.posting_date>performed",
     "IF previous.posting_date>performed"),
    (SERVICE_HISTORY, "    RETURN jsonb_build_object('goods_gross'",
     """    SELECT coalesce(jsonb_agg(value ORDER BY (value->>'entry_id')::integer),'[]') INTO acts
        FROM jsonb_array_elements(acts);
    RETURN jsonb_build_object('goods_gross'"""),
    (SERVICE_VALUE, """    IF current_entry IS NOT NULL AND (history->>'goods_complete')::boolean IS NOT TRUE THEN
        RAISE check_violation USING MESSAGE = 'Mixed invoice requires completed stock fulfillment before service posting';
    END IF;
    native_in :=""", "    native_in :="),
    (SHIPMENT_HISTORY, "  is_current_write boolean;", "  is_current_write boolean;\n  service_acts jsonb;"),
    (SHIPMENT_HISTORY, "  bank_payments := accounting.fx_shipment_interim_payments",
     """  service_acts := accounting.fx_shipment_prior_services(org,act.id,review);
  IF review->'earlier_services' IS DISTINCT FROM nullif(service_acts,'[]'::jsonb) THEN
    RAISE EXCEPTION 'Foreign shipment preceding service evidence differs';
  END IF;
  IF EXISTS (
      SELECT 1 FROM wms.physical_shipment_act earlier
      JOIN accounting.shipment_accounting_receipt seal ON seal.organization_id=org
        AND seal.source='wms:physical-shipment:'||org||':'||earlier.source_key
      WHERE earlier.organization_id=org AND earlier.document_id=act.document_id AND earlier.id<act.id
        AND seal.snapshot::jsonb->'fx_basis'->'valuation'->'earlier_services' IS DISTINCT FROM (
          SELECT jsonb_agg(p.value ORDER BY p.ord)
          FROM jsonb_array_elements(service_acts) WITH ORDINALITY p(value,ord)
          WHERE (p.value->>'before_shipment_id')::integer<=earlier.id
        )
  ) THEN
    RAISE EXCEPTION 'Foreign shipment historical service evidence differs';
  END IF;
  allowed_entries := allowed_entries||ARRAY(
      SELECT (p->>'entry_id')::integer FROM jsonb_array_elements(service_acts) p);
  bank_payments := accounting.fx_shipment_interim_payments"""),
    (INTERIM, "    PERFORM accounting.verify_foreign_bank_receipt(bank,booked,statement_row);",
     """    IF review ? 'earlier_services' THEN
      -- The original bank receipt already passed its posting guard. Recheck its
      -- original statement and pages here without replaying future fulfillment.
      IF booked.source IS DISTINCT FROM 'finance:bank-transaction:'||statement_row.id
         OR bank.source IS DISTINCT FROM booked.source OR booked.operation<>'bank_settlement'
         OR booked.correction_of IS NOT NULL OR booked.source_version<>1
         OR bank.posting_date IS DISTINCT FROM booked.posting_date
         OR booked.posting_date IS DISTINCT FROM statement_row.occurred_on
         OR bank.digest IS DISTINCT FROM booked.digest
         OR bank.digest IS DISTINCT FROM accounting.financial_sha(bank.posting::jsonb)
         OR accounting.posting_body_projection(accounting.financial_posting_body(booked.id),false)
             IS DISTINCT FROM accounting.posting_body_projection(bank.posting::jsonb,false)
         OR bank.source_digest IS DISTINCT FROM accounting.financial_sha(jsonb_build_object(
            'transaction_id',statement_row.id,'ext_id',statement_row.ext_id,'occurred_on',statement_row.occurred_on,
            'amount',statement_row.amount::text,'currency',statement_row.currency,'payer_unp',statement_row.payer_unp,
            'payer_name',statement_row.payer_name,'purpose',statement_row.purpose,'account_code',statement_row.account_code,
            'match_status',statement_row.match_status,'direction',statement_row.direction,
            'source_provider',statement_row.source_provider,'source_external_id',statement_row.source_external_id,
            'source_kind',statement_row.source_kind,'source_reference',statement_row.source_reference))
         OR bank.command->>'excess_advance_invoice_id' IS NOT NULL
      THEN
        RAISE EXCEPTION 'Foreign shipment needs reconciliation of sealed interim customer payment';
      END IF;
    ELSE
      PERFORM accounting.verify_foreign_bank_receipt(bank,booked,statement_row);
    END IF;"""),
    (POSITION, "          WHEN e.operation='fx_revaluation' THEN NOT EXISTS (",
     """          WHEN exact_account_only AND e.rule_version='customer-service-sale-fx-v1' THEN NOT EXISTS (
            SELECT 1 FROM sales.service_performance a
            WHERE a.entry_id=e.id AND a.organization_id=e.organization_id
              AND invoice_ref='sales:document:'||a.document_id
              AND a.snapshot->'foreign_valuation'->>'currency'=fx_currency
              AND ((l.currency=fx_currency AND l.side='debit') OR
                   accounting.fx_service_carry_currency(e,l)=fx_currency)
          )
          WHEN e.operation='fx_revaluation' THEN NOT EXISTS ("""),
    (CLAIMS, "  last_step integer := jsonb_array_length(review->'earlier_acts');",
     """  common_history jsonb := accounting.fx_fulfillment_claim_history(review);
  last_step integer := jsonb_array_length(common_history);"""),
    (CLAIMS, "review->'earlier_acts'->step_number", "common_history->step_number"),
    *((signature, "  step wms.physical_shipment_act;",
       "  step wms.physical_shipment_act;\n  performed jsonb;") for signature in SHIPMENT_VALUES),
    *((signature, "    applied := least(gross,original);",
       """    FOR performed IN SELECT value FROM jsonb_array_elements(coalesce(review->'earlier_services','[]')) value
         WHERE (value->>'before_shipment_id')::integer=step.id
       LOOP
         original := original-(performed->>'advance_applied')::numeric*100;
         book := book-(performed->>'advance_applied_byn')::numeric*100;
       END LOOP;
       IF original<0 OR book<0 THEN
         RAISE EXCEPTION 'Preceding service exceeds shipment advance remaining';
       END IF;
    applied := least(gross,original);""") for signature in SHIPMENT_VALUES),
)


def execute(connection, definition):
    import_module("migrations.versions.0323_foreign_service_revaluation").execute(connection, definition)


def rewrite(connection, *, restore=False):
    for signature in dict.fromkeys(signature for signature, _, _ in PATCHES):
        definition = connection.exec_driver_sql(f"SELECT pg_get_functiondef('{signature}'::regprocedure)").scalar_one()
        for target, first, second in reversed(PATCHES) if restore else PATCHES:
            if target != signature:
                continue
            old, new = (second, first) if restore else (first, second)
            expected = 3 if target == CLAIMS and first.startswith("review->") else 1
            if definition.count(old) != expected:
                raise RuntimeError(f"Unexpected definition of {signature}: {old}")
            definition = definition.replace(old, new)
        execute(connection, definition)


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        execute(connection, Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        rewrite(connection)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Interleaved fulfillment downgrade requires READ COMMITTED")
    op.execute("LOCK TABLE sales.service_performance, accounting.shipment_accounting_receipt IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1 FROM accounting.shipment_accounting_receipt
        WHERE snapshot::jsonb #> '{fx_basis,valuation,earlier_services}' IS NOT NULL
        UNION ALL
        SELECT 1 FROM sales.service_performance a JOIN sales.deal_document invoice ON invoice.id=a.document_id
        WHERE a.snapshot::jsonb ? 'foreign_valuation'
          AND EXISTS (SELECT 1 FROM jsonb_array_elements(invoice.snapshot_json::jsonb->'lines') l
            WHERE nullif(l->>'sku_code','') IS NOT NULL
              AND (l->>'qty')::numeric IS DISTINCT FROM (
                SELECT sum(p.qty) FROM wms.physical_shipment_line p
                JOIN wms.physical_shipment_act w ON w.id=p.act_id AND w.organization_id=a.organization_id
                JOIN accounting.shipment_accounting_receipt s ON s.organization_id=a.organization_id
                   AND s.source='wms:physical-shipment:'||w.organization_id||':'||w.source_key
                WHERE w.document_id=invoice.id AND p.line_no=(l->>'line_no')::integer
                  AND p.sku_code=l->>'sku_code' AND s.anchor_entry_id<a.entry_id))
        LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade with foreign mixed fulfillment")
    rewrite(connection, restore=True)
    op.execute("DROP FUNCTION accounting.fx_shipment_prior_services(integer,integer,jsonb);"
               "DROP FUNCTION accounting.fx_fulfillment_claim_history(jsonb)")
