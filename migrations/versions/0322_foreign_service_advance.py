"""Verify additional advances against the remaining service-only obligation."""
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0322"
down_revision = "0321"
branch_labels = None
depends_on = None

VALUE = "accounting.verify_first_foreign_service_value_for_post(integer,integer,date,jsonb,jsonb,integer)"
HISTORY = ("accounting.foreign_service_history(integer,sales.deal_document,sales.deal_document,"
           "date,jsonb,integer[],integer,text)")
ADVANCE = ("accounting.verify_foreign_customer_advance(accounting.bank_import_receipt,accounting.entry,"
           "finance.bank_transaction,accounting.line,accounting.line,integer,jsonb,jsonb)")
CLAIMS = "accounting.fx_shipment_advance_claims(jsonb)"
OLD_SOURCES = """    FOR bank IN SELECT b.* FROM accounting.bank_import_receipt b JOIN accounting.entry e ON e.id=b.entry_id
        WHERE b.organization_id=org AND e.organization_id=org AND e.rule_version='bank-fx-v1'
            AND b.command->>'advance_invoice_id'=invoice_key::text ORDER BY b.posting_date,b.entry_id
    LOOP
        proof := bank.snapshot::jsonb->'foreign_settlement';
        IF bank.posting_date>performed_on OR bank.settlement_account IS DISTINCT FROM fx->>'customer_advance_account'
           OR proof->'source'->>'currency' IS DISTINCT FROM currency_code
           OR proof->'customer_advance'->>'invoice_version' IS DISTINCT FROM inv.version::text
           OR proof->'customer_advance'->>'invoice_sha256' IS DISTINCT FROM inv.content_sha256
           OR proof->'customer_advance'->>'package_id' IS DISTINCT FROM package.id::text
           OR proof->'customer_advance'->>'package_sha256' IS DISTINCT FROM package.content_sha256
           OR proof->'customer_advance'->>'contract_id' IS DISTINCT FROM contract.id::text
           OR proof->'customer_advance'->>'contract_version' IS DISTINCT FROM contract.version::text THEN
            RAISE check_violation USING MESSAGE = 'Foreign service advance does not match its bank receipt';
        END IF;
        native_in := native_in + bank.amount*100;
        book_in := book_in + (proof->>'allocated_book_amount')::numeric*100;
        bank_ids := array_append(bank_ids,bank.entry_id);
        sources := sources || jsonb_build_array(jsonb_build_object(
            'entry_id',bank.entry_id,'digest',bank.digest,'date',bank.posting_date,
            'amount',round(bank.amount,2)::text,'book_byn',round((proof->>'allocated_book_amount')::numeric,2)::text,
            'rate',bank.command::jsonb->'rate'));
    END LOOP;"""
EXISTING_ACTIVITY = """         OR EXISTS (SELECT 1 FROM sales.service_performance
             WHERE organization_id=r.organization_id AND document_id=invoice.id
               AND snapshot->'result'->>'currency'=s.currency)
         OR EXISTS (SELECT 1 FROM wms.physical_shipment_act WHERE organization_id=r.organization_id
                    AND document_id=invoice.id)
         OR EXISTS (SELECT 1 FROM accounting.line l JOIN accounting.entry h ON h.id=l.entry_id
                    WHERE h.organization_id=r.organization_id
                      AND l.dimensions->>'settlement_document'='sales:document:'||invoice.id)"""

PATCHES = (
    (VALUE, OLD_SOURCES, """    sources := accounting.foreign_service_advance_sources(org,inv,contract,package,
        performed_on,fx->>'customer_advance_account',current_entry);
    SELECT ARRAY(SELECT (j->>'entry_id')::integer FROM jsonb_array_elements(sources) j),
        coalesce(sum((row->>'amount')::numeric),0)*100,coalesce(sum((row->>'book_byn')::numeric),0)*100
        INTO bank_ids,native_in,book_in FROM jsonb_array_elements(sources) row;"""),
    (HISTORY, "OR historic->'advance_sources' IS DISTINCT FROM sources", """OR historic->'advance_sources' IS DISTINCT FROM (
             SELECT coalesce(jsonb_agg(value ORDER BY ordinality),'[]') FROM jsonb_array_elements(sources) WITH ORDINALITY
             WHERE (value->>'entry_id')::integer<previous.entry_id
               AND (value->>'date')::date<=previous.posting_date
           )"""),
    (CLAIMS, "  volume numeric;", """  volume numeric;
  source_dates date[] := ARRAY[]::date[];
  act_entry integer;
  act_date date;"""),
    (CLAIMS, "    ids := array_append(ids,(source->>'entry_id')::int);", """    ids := array_append(ids,(source->>'entry_id')::int);
    source_dates := array_append(source_dates,(source->>'date')::date);"""),
    (CLAIMS, "    SELECT coalesce(sum(x),0) INTO total_pending FROM unnest(original) a(x);", """    act_entry := (review->'earlier_acts'->step_number->>'entry_id')::integer;
    act_date := (review->'earlier_acts'->step_number->>'date')::date;
    SELECT coalesce(sum(original[slot]),0) INTO total_pending
    FROM generate_subscripts(original,1) AS source_index(slot)
    WHERE act_entry IS NULL OR (ids[slot]<act_entry AND source_dates[slot]<=act_date);"""),
    (CLAIMS, """    FOR i IN 1..cardinality(ids) LOOP
      prefix := prefix+original[i];""", """    FOR i IN 1..cardinality(ids) LOOP
      IF act_entry IS NOT NULL AND (ids[i]>=act_entry OR source_dates[i]>act_date) THEN
        CONTINUE;
      END IF;
      prefix := prefix+original[i];"""),
    (ADVANCE, "    DECLARE prior numeric;", """    DECLARE prior numeric;
    DECLARE service_state jsonb;
    DECLARE available numeric;"""),
    (ADVANCE, "      dimensions := jsonb_build_object(", """      service_state := accounting.foreign_service_advance_state(
          r.organization_id,invoice.id,e.posting_date,e.id);
      dimensions := jsonb_build_object("""),
    (ADVANCE, EXISTING_ACTIVITY, """         OR (service_state IS NULL AND (""" + EXISTING_ACTIVITY.removeprefix(
         "         OR ") + """))"""),
    (ADVANCE, "      IF excess IS NOT NULL THEN RETURN; END IF;", """      IF advance->'service_advance_state' IS DISTINCT FROM service_state
         OR (service_state IS NOT NULL AND (
             (excess IS NULL AND (service_state->>'debt')::numeric<>0)
             OR (excess IS NOT NULL AND (service_state->>'debt')::numeric
                    IS DISTINCT FROM (excess->>'debt_original')::numeric)
             OR coalesce((excess->>'advance_original')::numeric,s.amount)>(service_state->>'remaining')::numeric
         )) THEN
        RAISE EXCEPTION 'Additional advance exceeds service capacity or requires debt settlement';
      END IF;
      IF excess IS NOT NULL THEN RETURN; END IF;"""),
    (ADVANCE, "      SELECT * INTO cash_before FROM accounting.foreign_bank_position_at_entry", """      IF service_state IS NULL THEN
        available := invoice.amount-prior;
      ELSE
        prior := (service_state->>'unapplied_advance')::numeric;
        available := (service_state->>'remaining')::numeric;
      END IF;
      SELECT * INTO cash_before FROM accounting.foreign_bank_position_at_entry"""),
    (ADVANCE, "IF invoice.amount < prior+s.amount", "IF available<s.amount"),
    (ADVANCE, "OR invoice.amount-prior-s.amount IS DISTINCT FROM", "OR available-s.amount IS DISTINCT FROM"),
)


def execute(connection, definition):
    connection.execute(sa.text(definition.replace(":", r"\:")))


def rewrite(connection, *, restore=False):
    for signature, first, second in reversed(PATCHES) if restore else PATCHES:
        definition = connection.exec_driver_sql(f"SELECT pg_get_functiondef('{signature}'::regprocedure)").scalar_one()
        old, new = (second, first) if restore else (first, second)
        if definition.count(old) != 1:
            raise RuntimeError(f"Unexpected definition of {signature}")
        execute(connection, definition.replace(old, new))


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
        raise RuntimeError("Additional service advance downgrade requires READ COMMITTED")
    op.execute("LOCK TABLE accounting.bank_import_receipt, sales.service_performance IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1 FROM accounting.bank_import_receipt
        WHERE snapshot::jsonb #> '{foreign_settlement,customer_advance,service_advance_state}' IS NOT NULL
           OR snapshot::jsonb #> '{foreign_settlement,excess_advance,service_advance_state}' IS NOT NULL LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade with recorded additional service advances")
    rewrite(connection, restore=True)
    op.execute("DROP FUNCTION accounting.foreign_service_advance_state(integer,integer,date,integer)")
    op.execute("DROP FUNCTION accounting.foreign_service_advance_sources(integer,sales.deal_document,"
               "sales.deal_document,sales.document_package,date,text,integer)")
