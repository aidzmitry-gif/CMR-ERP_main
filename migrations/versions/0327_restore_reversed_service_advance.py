"""Replay a posted service and its verified inverse before subsequent WMS issues."""
from importlib import import_module

from alembic import op

revision = "0327"
down_revision = "0326"
branch_labels = None
depends_on = None

SERVICES = "accounting.fx_shipment_prior_services(integer,integer,jsonb)"
CLAIMS = "accounting.fx_shipment_advance_claims(jsonb)"
RETURN_POSITION = "accounting.fx_return_invoice_position(accounting.entry,text,jsonb,text,boolean)"
INTERIM_POSITION = "accounting.fx_interim_invoice_position(accounting.entry,text,jsonb,text,boolean)"
INTERIM = "accounting.fx_shipment_interim_payments(integer,integer,jsonb)"
VALUES = (
    "accounting.verify_fx_shipment_value(integer,integer,jsonb)",
    "accounting.verify_fx_shipment_value_for_write(integer,integer,jsonb,text)",
)
PATCHES = (
    (SERVICES, "    value jsonb;", """    value jsonb;
    fact jsonb;
    original sales.service_performance;
    inverse accounting.entry;
    inverse_body jsonb;"""),
    (SERVICES, "e.posting_date,e.correction_of,r.entry_id AS reversal",
     "e.posting_date,e.correction_of,r.entry_id AS reversal,r.reversed_on"),
    (SERVICES, "OR performed.correction_of IS NOT NULL OR performed.reversal IS NOT NULL",
     "OR performed.correction_of IS NOT NULL"),
    (SERVICES, """        result := result||jsonb_build_array(jsonb_build_object('act_id',performed.id,
            'entry_id',performed.entry_id,'digest',performed.digest,'date',performed.posting_date,
            'before_shipment_id',coalesce(following,act.id),
            'advance_applied',value->'totals'->'advance_applied',
            'advance_applied_byn',value->'totals'->'advance_applied_byn'));""",
     """        fact := jsonb_build_object('act_id',performed.id,
            'entry_id',performed.entry_id,'digest',performed.digest,'date',performed.posting_date,
            'before_shipment_id',coalesce(following,act.id),
            'advance_applied',value->'totals'->'advance_applied',
            'advance_applied_byn',value->'totals'->'advance_applied_byn');
        result := result||jsonb_build_array(fact);
        IF performed.reversal IS NOT NULL THEN
            SELECT * INTO STRICT inverse FROM accounting.entry WHERE id=performed.reversal;
            SELECT * INTO STRICT original FROM sales.service_performance WHERE id=performed.id;
            SELECT w.id,w.operation_date INTO following,following_date
            FROM wms.physical_shipment_act w JOIN accounting.shipment_accounting_receipt s
                ON s.organization_id=org AND s.source='wms:physical-shipment:'||org||':'||w.source_key
            WHERE w.organization_id=org AND w.document_id=act.document_id AND w.id<act.id
                AND s.anchor_entry_id>inverse.id ORDER BY w.id LIMIT 1;
            inverse_body := accounting.foreign_service_reversal_body(original,inverse);
            IF inverse.organization_id<>org OR inverse.id<=performed.entry_id
               OR (anchor IS NOT NULL AND inverse.id>=anchor)
               OR inverse.correction_of IS DISTINCT FROM performed.entry_id
               OR inverse.rule_version IS DISTINCT FROM 'customer-service-reversal-fx-v1'
               OR inverse.operation IS DISTINCT FROM 'customer_service_reversal'
               OR inverse.source IS DISTINCT FROM 'sales:service-performance-reversal:'||performed.id
               OR inverse.source_version<>1 OR inverse.opening
               OR inverse.posting_date IS DISTINCT FROM performed.reversed_on
               OR inverse.document_date IS DISTINCT FROM performed.reversed_on
               OR inverse.operation_date IS DISTINCT FROM performed.reversed_on
               OR inverse.posting_date<performed.posting_date
               OR inverse.posting_date>coalesce(following_date,act.operation_date)
               OR inverse.digest IS DISTINCT FROM accounting.financial_sha(inverse_body)
               OR accounting.posting_body_projection(inverse_body,false)
                 IS DISTINCT FROM accounting.posting_body_projection(accounting.financial_posting_body(inverse.id),false)
            THEN
                RAISE EXCEPTION 'Foreign shipment requires the sealed inverse service journal';
            END IF;
            result := result||jsonb_build_array(fact||jsonb_build_object('kind','service_reversal',
                'entry_id',inverse.id,'digest',inverse.digest,'date',inverse.posting_date,
                'before_shipment_id',coalesce(following,act.id)));
        END IF;"""),
    (SERVICES, "    RETURN result;", """    RETURN (SELECT coalesce(jsonb_agg(events.value ORDER BY (events.value->>'entry_id')::integer),'[]')
        FROM jsonb_array_elements(result) AS events(value));"""),
    (CLAIMS, "  common_history jsonb :=", """  service_claims jsonb := '{}';
  step_claims jsonb;
  service_event jsonb;
  restored jsonb;
  claim jsonb;
  common_history jsonb :="""),
    (CLAIMS, "  FOR step_number IN 0..last_step LOOP",
     """  FOR step_number IN 0..last_step LOOP
    service_event := common_history->step_number;
    IF service_event->>'kind'='service_reversal' THEN
      restored := service_claims->(service_event->>'act_id');
      IF restored IS NULL THEN
        RAISE EXCEPTION 'Service reversal has no preceding advance claims';
      END IF;
      FOR i IN 1..cardinality(ids) LOOP
        claim := restored->(ids[i]::text);
        original[i] := original[i]+coalesce((claim->>0)::numeric,0);
        carrying[i] := carrying[i]+coalesce((claim->>1)::numeric,0);
      END LOOP;
      service_claims := service_claims-(service_event->>'act_id');
      CONTINUE;
    END IF;
    step_claims := '{}';"""),
    (CLAIMS, "      lower_bound := upper_bound;",
     """      IF service_event ? 'before_shipment_id' THEN
        step_claims := step_claims||jsonb_build_object(ids[i]::text,jsonb_build_array(nominal,book));
      END IF;
      lower_bound := upper_bound;"""),
    (CLAIMS, """      IF step_number=last_step THEN
        RETURN NEXT;
      END IF;
    END LOOP;
  END LOOP;""",
     """      IF step_number=last_step THEN
        RETURN NEXT;
      END IF;
    END LOOP;
    IF service_event ? 'before_shipment_id' THEN
      service_claims := service_claims||jsonb_build_object(service_event->>'act_id',step_claims);
    END IF;
  END LOOP;"""),
    (INTERIM, "accounting.fx_return_invoice_position(booked,bank.settlement_account,dims,currency_code,true)",
     "accounting.fx_interim_invoice_position(booked,bank.settlement_account,dims,currency_code,true)"),
    (INTERIM_POSITION, "          WHEN e.operation='fx_revaluation' THEN NOT EXISTS (",
     """          WHEN exact_account_only AND e.rule_version='customer-service-reversal-fx-v1' THEN NOT EXISTS (
            SELECT 1 FROM sales.service_performance a JOIN sales.service_performance_reversal r ON r.performance_id=a.id
            WHERE r.entry_id=e.id AND r.organization_id=e.organization_id AND e.correction_of=a.entry_id
              AND a.organization_id=e.organization_id AND invoice_ref='sales:document:'||a.document_id
              AND a.snapshot->'foreign_valuation'->>'currency'=fx_currency
              AND ((l.currency=fx_currency AND l.side='credit') OR
                   accounting.fx_service_carry_currency(e,l)=fx_currency)
          )
          WHEN e.operation='fx_revaluation' THEN NOT EXISTS ("""),
    *((signature, "  used_book numeric := 0;", "  used_book numeric := 0;\n  claim_direction integer;")
      for signature in VALUES),
    *((signature, """         used_original := used_original+(performed->>'advance_applied')::numeric*100;
         used_book := used_book+(performed->>'advance_applied_byn')::numeric*100;
         original := original-(performed->>'advance_applied')::numeric*100;
         book := book-(performed->>'advance_applied_byn')::numeric*100;""",
       """         claim_direction := CASE WHEN performed->>'kind'='service_reversal' THEN -1 ELSE 1 END;
         used_original := used_original+claim_direction*(performed->>'advance_applied')::numeric*100;
         used_book := used_book+claim_direction*(performed->>'advance_applied_byn')::numeric*100;
         original := original-claim_direction*(performed->>'advance_applied')::numeric*100;
         book := book-claim_direction*(performed->>'advance_applied_byn')::numeric*100;""") for signature in VALUES),
)


def rewrite(connection, *, restore=False):
    execute = import_module("migrations.versions.0323_foreign_service_revaluation").execute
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
        position = connection.exec_driver_sql(
            f"SELECT pg_get_functiondef('{RETURN_POSITION}'::regprocedure)"
        ).scalar_one()
        original = "FUNCTION accounting.fx_return_invoice_position("
        if position.count(original) != 1:
            raise RuntimeError("Unexpected position reader for interim payments")
        execute = import_module("migrations.versions.0323_foreign_service_revaluation").execute
        execute(connection, position.replace(original, "FUNCTION accounting.fx_interim_invoice_position("))
        rewrite(connection)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Service advance restoration downgrade requires READ COMMITTED")
    op.execute("LOCK TABLE accounting.shipment_accounting_receipt IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1 FROM accounting.shipment_accounting_receipt
        WHERE jsonb_path_exists(snapshot::jsonb,
            '$.fx_basis.valuation.earlier_services[*] ? (@.kind == "service_reversal")')
        LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade with shipment depending on reversed service advances")
    rewrite(connection, restore=True)
    op.execute(f"DROP FUNCTION {INTERIM_POSITION}")
