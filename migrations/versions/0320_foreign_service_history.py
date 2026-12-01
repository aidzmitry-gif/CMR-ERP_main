"""Verify successive service acts and include their rounding in bank settlement."""
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0320"
down_revision = "0319"
branch_labels = None
depends_on = None

VALUE = "accounting.verify_first_foreign_service_value_for_post(integer,integer,date,jsonb,jsonb,integer)"
JOURNAL = "sales.expected_first_foreign_service_ledger(jsonb,jsonb,text)"
BANK = "accounting.foreign_bank_position_at_entry(accounting.entry,accounting.line,text)"
PATCHES = (
    (VALUE, "    bank_ids integer[] := '{}';", """    bank_ids integer[] := '{}';
    history jsonb;
    prior_qty numeric;
    prior_gross numeric;
    prior_book numeric;
    prior_day_debt numeric;"""),
    (VALUE, """WHERE organization_id=org AND document_id=invoice_key)
       OR EXISTS (SELECT 1 FROM sales.service_performance WHERE organization_id=org AND document_id=invoice_key) THEN""",
     """WHERE organization_id=org AND document_id=invoice_key) THEN"""),
    (VALUE, """    IF native_in>inv.amount*100 OR EXISTS (
        SELECT 1 FROM accounting.line l JOIN accounting.entry e ON e.id=l.entry_id
        WHERE e.organization_id=org AND l.dimensions->>'settlement_document' IN
            ('sales:document:'||invoice_key,'customer-advance:fx:'||invoice_key)
        AND NOT(e.id=ANY(bank_ids)) AND e.id IS DISTINCT FROM current_entry
    ) THEN
        RAISE check_violation USING MESSAGE = 'Foreign service requires reconciliation of advances and settlements';
    END IF;""", """    IF native_in>inv.amount*100 THEN
        RAISE check_violation USING MESSAGE = 'Foreign service advance exceeds invoice';
    END IF;
    history := accounting.foreign_service_history(org,inv,contract,performed_on,sources,bank_ids,current_entry,
        policy.document_posting->'sales'->>'buyer_account');
    native_in := native_in-(history->>'advance_used')::numeric;
    book_in := book_in-(history->>'advance_book_used')::numeric;
    IF native_in<0 OR book_in<0 THEN
        RAISE check_violation USING MESSAGE = 'Foreign service history exceeds confirmed advances';
    END IF;"""),
    (VALUE, """        IF n<=last_n OR (qty>0 AND qty<=(frozen->>'qty')::numeric*100) IS NOT TRUE""",
     """        prior_qty := coalesce((history->'prior_qty'->>n::text)::numeric,0);
        IF n<=last_n OR (qty>0 AND qty+prior_qty<=(frozen->>'qty')::numeric*100) IS NOT TRUE"""),
    (VALUE, """        gross := accounting.fx_shipment_share((frozen->>'total')::numeric*100,qty,(frozen->>'qty')::numeric*100);
        net := accounting.fx_shipment_share((frozen->>'net')::numeric*100,gross,(frozen->>'total')::numeric*100);""",
     """        prior_gross := accounting.fx_shipment_share((frozen->>'total')::numeric*100,prior_qty,(frozen->>'qty')::numeric*100);
        gross := accounting.fx_shipment_share((frozen->>'total')::numeric*100,prior_qty+qty,(frozen->>'qty')::numeric*100)
            - prior_gross;
        net := accounting.fx_shipment_share((frozen->>'net')::numeric*100,prior_gross+gross,(frozen->>'total')::numeric*100)
            - accounting.fx_shipment_share((frozen->>'net')::numeric*100,prior_gross,(frozen->>'total')::numeric*100);"""),
    (VALUE, """        debt_book := CASE WHEN debt=0 THEN 0 ELSE accounting.fx_shipment_share(rate,debt,scale) END;
        gross_book := carried+debt_book;
        net_book := accounting.fx_shipment_share(100,gross_book,100+(line->>'vat_rate')::numeric);""",
     """        prior_day_debt := coalesce((history->'daily_debt'->>(line->>'line_no'))::numeric,0);
        debt_book := CASE WHEN debt=0 THEN 0 ELSE accounting.fx_shipment_share(rate,prior_day_debt+debt,scale)
             - accounting.fx_shipment_share(rate,prior_day_debt,scale) END;
        gross_book := carried+debt_book;
        prior_book := coalesce((history->'prior_gross'->>(line->>'line_no'))::numeric,0);
        net_book := accounting.fx_shipment_share(100,prior_book+gross_book,100+(line->>'vat_rate')::numeric)
            - accounting.fx_shipment_share(100,prior_book,100+(line->>'vat_rate')::numeric);"""),
    (VALUE, "'advance_sources',sources,'earlier_acts','[]'::jsonb", "'advance_sources',sources,'earlier_acts',history->'acts'"),
    (VALUE, """        'daily_debt_before','0.00','daily_debt_after',round((gross_total-advance_total)/100,2)::text,""",
     """        'daily_debt_before',round((history->>'daily_total')::numeric/100,2)::text,
        'daily_debt_after',round(((history->>'daily_total')::numeric+gross_total-advance_total)/100,2)::text,"""),
    (VALUE, "    IF review IS DISTINCT FROM expected THEN", """    IF jsonb_array_length(history->'payments')>0 THEN
        expected := expected || jsonb_build_object('interim_payments',history->'payments');
    END IF;
    IF review IS DISTINCT FROM expected THEN"""),
    (JOURNAL, """            IF converted>0 THEN
                ledger := ledger || sales.foreign_service_ledger_line(revenue,'credit',converted,detail);
            END IF;""", """            carried := (row->>'debt_byn')::numeric*100;
            delta := carried-converted;
            IF delta<>0 THEN
                ledger := ledger || sales.foreign_service_ledger_line(settings->>'buyer_account',
                    CASE WHEN delta>0 THEN 'debit' ELSE 'credit' END,abs(delta),debt_dims);
            END IF;
            IF carried>0 THEN
                ledger := ledger || sales.foreign_service_ledger_line(revenue,'credit',carried,detail);
            END IF;"""),
    (BANK, "OR accounting.fx_shipment_carry_currency(history,line)=currency_code",
     """OR accounting.fx_shipment_carry_currency(history,line)=currency_code
          OR accounting.fx_service_carry_currency(history,line)=currency_code"""),
)


def execute(connection, definition):
    connection.execute(sa.text(definition.replace(":", r"\:")))


def rewrite(connection, *, restore=False):
    for signature, first, second in reversed(PATCHES) if restore else PATCHES:
        original = connection.exec_driver_sql(f"SELECT pg_get_functiondef('{signature}'::regprocedure)").scalar_one()
        old, new = (second, first) if restore else (first, second)
        if original.count(old) != 1:
            raise RuntimeError(f"Unexpected definition of {signature}")
        execute(connection, original.replace(old, new))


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
        raise RuntimeError("Foreign service history downgrade requires READ COMMITTED")
    op.execute("LOCK TABLE sales.service_performance, accounting.entry, accounting.line IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1 FROM sales.service_performance
        WHERE jsonb_array_length(snapshot::jsonb->'foreign_valuation'->'earlier_acts')>0 LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade with recorded subsequent foreign service acts")
    rewrite(connection, restore=True)
    op.execute("""
        DROP FUNCTION accounting.fx_service_carry_currency(accounting.entry,accounting.line);
        DROP FUNCTION accounting.foreign_service_history(integer,sales.deal_document,sales.deal_document,
            date,jsonb,integer[],integer,text);
    """)
