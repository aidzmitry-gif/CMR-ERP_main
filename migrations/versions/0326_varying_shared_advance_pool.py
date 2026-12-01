"""Respect each posted receipt cutoff in an interleaved foreign fulfillment."""
from importlib import import_module

from alembic import op

revision = "0326"
down_revision = "0325"
branch_labels = None
depends_on = None

HISTORY = "accounting.verify_fx_shipment_history(integer,integer,jsonb,text)"
INTERIM = "accounting.fx_shipment_interim_payments(integer,integer,jsonb)"
SERVICE_STOCK = ("accounting.foreign_service_shipment_history(integer,sales.deal_document,sales.deal_document,"
                 "date,jsonb,integer)")
STATE = "accounting.foreign_service_advance_state(integer,integer,date,integer)"
VALUES = (
    "accounting.verify_fx_shipment_value(integer,integer,jsonb)",
    "accounting.verify_fx_shipment_value_for_write(integer,integer,jsonb,text)",
)

SOURCE_PREFIX = """
CREATE FUNCTION accounting.fx_advance_sources_before(sources jsonb,on_date date,cutoff integer)
RETURNS jsonb LANGUAGE sql IMMUTABLE AS $$
    SELECT coalesce(jsonb_agg(value ORDER BY ordinality),'[]')
    FROM jsonb_array_elements(sources) WITH ORDINALITY
    WHERE (value->>'date')::date<=on_date
      AND (cutoff IS NULL OR (value->>'entry_id')::integer<cutoff)
$$;
"""

PATCHES = (
    (STATE, "'remaining',CASE WHEN (history->>'goods_complete')::boolean THEN round(capacity,2)::text ELSE '0.00' END,",
     "'remaining',round(capacity,2)::text,"),
    (SERVICE_STOCK, "    first_day date;\n    anchor integer := 0;", "    anchor integer := 0;"),
    (SERVICE_STOCK, "        first_day := coalesce(first_day,step.operation_date);\n        source_ref :=",
     "        source_ref :="),
    (SERVICE_STOCK, "(row->>'date')::date<=first_day;", "(row->>'date')::date<=step.operation_date;"),
    (HISTORY, "       OR checked->'valuation'->'advance_sources' IS DISTINCT FROM review->'advance_sources'",
     """       OR checked->'valuation'->'advance_sources' IS DISTINCT FROM (
           CASE WHEN review->'shared_advance_pool'='true'::jsonb
                THEN accounting.fx_advance_sources_before(review->'advance_sources',step.operation_date,saved.anchor_entry_id)
                ELSE review->'advance_sources' END)"""),
    (HISTORY, "      IF previous_fact IS DISTINCT FROM review->'earlier_acts'",
     """      IF review->'shared_advance_pool'='true'::jsonb THEN
        previous_fact := previous_fact||jsonb_build_object('entry_id',saved.anchor_entry_id);
      END IF;
      IF previous_fact IS DISTINCT FROM review->'earlier_acts'"""),
    (HISTORY, "         OR checked->'valuation'->'earlier_acts' IS DISTINCT FROM reviewed_prefix THEN",
     """         OR checked->'valuation'->'earlier_acts' IS DISTINCT FROM (
            CASE WHEN checked->'valuation'->'shared_advance_pool'='true'::jsonb THEN reviewed_prefix ELSE (
                SELECT coalesce(jsonb_agg(value-'entry_id' ORDER BY ordinality),'[]')
                  FROM jsonb_array_elements(reviewed_prefix) WITH ORDINALITY
            ) END) THEN"""),
    (INTERIM, "  settlement jsonb;", "  settlement jsonb;\n  split jsonb;\n  paid_debt numeric;"),
    (INTERIM, "    settlement := bank.posting::jsonb->'lines'->1;",
     """    settlement := bank.posting::jsonb->'lines'->1;
    split := bank.snapshot::jsonb #> '{foreign_settlement,excess_advance}';
    paid_debt := coalesce((split->>'debt_original')::numeric,statement_row.amount);"""),
    (INTERIM, "       OR (settlement->>'original_amount')::numeric IS DISTINCT FROM statement_row.amount",
     """       OR (settlement->>'original_amount')::numeric IS DISTINCT FROM paid_debt
       OR (split IS NULL) IS DISTINCT FROM (bank.command->>'excess_advance_invoice_id' IS NULL)
       OR (split IS NOT NULL AND (
          review->'shared_advance_pool' IS DISTINCT FROM 'true'::jsonb
          OR bank.command->>'excess_advance_invoice_id' IS DISTINCT FROM act.document_id::text
          OR split->>'invoice_id' IS DISTINCT FROM act.document_id::text
          OR split->>'source_original' IS DISTINCT FROM round(statement_row.amount,2)::text
          OR (statement_row.amount=paid_debt+(split->>'advance_original')::numeric
              AND paid_debt>0 AND paid_debt<statement_row.amount) IS NOT TRUE
          OR (split->>'debt_byn')::numeric IS DISTINCT FROM (settlement->>'amount')::numeric
          OR (split->>'advance_byn')::numeric IS DISTINCT FROM
               (bank.posting::jsonb->'lines'->0->>'amount')::numeric-(settlement->>'amount')::numeric
          OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(review->'advance_sources') a
              WHERE a->>'entry_id'=booked.id::text AND a->>'digest'=bank.digest
                AND a->>'amount'=split->>'advance_original' AND a->>'book_byn'=split->>'advance_byn')
       ))"""),
    (INTERIM, "    IF review ? 'earlier_services' THEN",
     "    IF review ? 'earlier_services' OR review->'shared_advance_pool'='true'::jsonb THEN"),
    (INTERIM, "         OR bank.command->>'excess_advance_invoice_id' IS NOT NULL\n      THEN",
     "      THEN"),
    (INTERIM, "    IF (statement_row.amount>0 AND statement_row.amount<=outstanding) IS NOT TRUE THEN",
     """    IF (paid_debt>0 AND paid_debt<=outstanding
              AND (split IS NULL OR paid_debt=outstanding)) IS NOT TRUE THEN"""),
    (INTERIM, "'amount',round(statement_row.amount,2)::text,",
     "'amount',round(paid_debt,2)::text,"),
    *((signature, "  performed jsonb;",
       """  performed jsonb;
  shared boolean := coalesce(review->'shared_advance_pool'='true'::jsonb,false);
  shared_sources jsonb;
  available_sources jsonb;
  step_anchor integer;
  used_original numeric := 0;
  used_book numeric := 0;""") for signature in VALUES),
    *((signature, "  FOR source IN SELECT b.* FROM accounting.bank_import_receipt b",
       """  IF review ? 'shared_advance_pool' AND (NOT shared OR NOT EXISTS (
      SELECT 1 FROM jsonb_array_elements(invoice.snapshot_json::jsonb->'lines') l WHERE l->>'line_kind'='service'
  )) THEN
    RAISE EXCEPTION 'Shared foreign advance requires a mixed issued invoice';
  END IF;
  IF shared THEN
    shared_sources := accounting.foreign_service_advance_sources(org,invoice,contract,package,
        act.operation_date,fx->>'customer_advance_account',NULL);
    IF review->'advance_sources' IS DISTINCT FROM shared_sources
       OR (SELECT coalesce(sum((value->>'amount')::numeric),0)
           FROM jsonb_array_elements(shared_sources))>invoice.amount THEN
      RAISE EXCEPTION 'Foreign shipment advance differs from verified shared bank receipts';
    END IF;
  ELSE
  FOR source IN SELECT b.* FROM accounting.bank_import_receipt b""") for signature in VALUES),
    *((signature, "    RAISE EXCEPTION 'Foreign shipment advance coverage differs';\n  END IF;",
       "    RAISE EXCEPTION 'Foreign shipment advance coverage differs';\n  END IF;\n  END IF;") for signature in VALUES),
    *((signature, "    FOR performed IN SELECT value",
       """    IF shared THEN
      SELECT r.anchor_entry_id INTO step_anchor FROM accounting.shipment_accounting_receipt r
       WHERE r.organization_id=org AND r.source='wms:physical-shipment:'||org||':'||step.source_key;
      IF step.id<>act.id AND step_anchor IS NULL THEN
        RAISE EXCEPTION 'Shared foreign advance requires a posted preceding shipment';
      END IF;
      available_sources := accounting.fx_advance_sources_before(shared_sources,step.operation_date,step_anchor);
      SELECT coalesce(sum((value->>'amount')::numeric),0)*100-used_original,
             coalesce(sum((value->>'book_byn')::numeric),0)*100-used_book
        INTO original,book FROM jsonb_array_elements(available_sources);
    END IF;
    FOR performed IN SELECT value""") for signature in VALUES),
    *((signature, "         original := original-(performed->>'advance_applied')::numeric*100;",
       """         used_original := used_original+(performed->>'advance_applied')::numeric*100;
         used_book := used_book+(performed->>'advance_applied_byn')::numeric*100;
         original := original-(performed->>'advance_applied')::numeric*100;""") for signature in VALUES),
    *((signature, "    original := original-applied;",
       """    used_original := used_original+applied;
    used_book := used_book+carried;
    original := original-applied;""") for signature in VALUES),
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
            if definition.count(old) != 1:
                raise RuntimeError(f"Unexpected definition of {signature}: {old}")
            definition = definition.replace(old, new)
        execute(connection, definition)


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        execute(connection, SOURCE_PREFIX)
        rewrite(connection)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Shared advance pool downgrade requires READ COMMITTED")
    op.execute("LOCK TABLE accounting.bank_import_receipt, accounting.shipment_accounting_receipt IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1 FROM accounting.shipment_accounting_receipt
        WHERE snapshot::jsonb #> '{fx_basis,valuation,shared_advance_pool}'='true'::jsonb
        UNION ALL
        SELECT 1 FROM accounting.bank_import_receipt b
        JOIN sales.deal_document d ON d.id::text=coalesce(b.command->>'advance_invoice_id',b.command->>'excess_advance_invoice_id')
        WHERE (b.snapshot::jsonb #> '{foreign_settlement,customer_advance,service_advance_state}' IS NOT NULL
           OR b.snapshot::jsonb #> '{foreign_settlement,excess_advance,service_advance_state}' IS NOT NULL)
          AND EXISTS (
            SELECT 1 FROM jsonb_array_elements(d.snapshot_json::jsonb->'lines') l
            WHERE nullif(l->>'sku_code','') IS NOT NULL AND (l->>'qty')::numeric IS DISTINCT FROM (
                SELECT sum(p.qty) FROM wms.physical_shipment_line p
                JOIN wms.physical_shipment_act w ON w.id=p.act_id AND w.organization_id=b.organization_id
                JOIN accounting.shipment_accounting_receipt r ON r.organization_id=w.organization_id
                  AND r.source='wms:physical-shipment:'||w.organization_id||':'||w.source_key
                WHERE w.document_id=d.id AND p.line_no=(l->>'line_no')::integer
                  AND p.sku_code=l->>'sku_code' AND r.anchor_entry_id<b.entry_id))
        LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade with recorded shared foreign advances")
    rewrite(connection, restore=True)
    op.execute("DROP FUNCTION accounting.fx_advance_sources_before(jsonb,date,integer)")
