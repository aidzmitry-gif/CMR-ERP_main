"""Allow an exact foreign invoice return to reduce two verified debt accounts."""

from pathlib import Path

from alembic import op

revision = "0296"
down_revision = "0295"
branch_labels = None
depends_on = None

_VALIDATOR = "accounting.validate_fx_return_package(integer,boolean)"
_COMMERCIAL = "accounting.validate_fx_return_commercial(accounting.shipment_return_accounting_receipt,accounting.shipment_accounting_receipt,accounting.policy,text,text)"
_CARRY = "accounting.fx_return_carry_currency(accounting.entry,accounting.line)"


def _patches():
    account = "accounting.fx_return_debt_account(settlement, l.account_code)"
    allocate = "accounting.fx_shipment_share(\n          invoice_position.book*100,nominal_to_debt,invoice_position.original)/100"
    lookup = "  SELECT * INTO STRICT invoice_position FROM accounting.fx_return_invoice_position(e,buyer_code,debt_dimensions,currency_code);"
    yield _VALIDATOR, "  nominal_to_debt numeric;", "  nominal_to_debt numeric;\n  expected_debt_book numeric;"
    yield _VALIDATOR, lookup, (
        "  IF settlement ? 'debt_positions' THEN\n"
        "    SELECT * INTO STRICT invoice_position FROM accounting.verify_fx_return_debt_positions(\n"
        "      r,e,policy,buyer_code,refund_code,debt_dimensions,currency_code);\n"
        "    expected_debt_book := invoice_position.reduction_book;\n"
        "  ELSE\n"
        f"  {lookup}\n"
        "    nominal_to_debt := least(invoice_position.original,debt_nominal+refund_nominal);\n"
        f"    expected_debt_book := {allocate.replace(chr(10), ' ')};\n"
        "  END IF;"
    )
    yield _VALIDATOR, f"OR debt_book IS DISTINCT FROM {allocate}", (
        "OR debt_book IS DISTINCT FROM expected_debt_book"
    )
    yield _VALIDATOR, "l.account_code=buyer_code AND (l.dimensions", f"{account} AND (l.dimensions"
    yield _VALIDATOR, "(l.account_code=buyer_code OR l.account_code=refund_code)", f"({account} OR l.account_code=refund_code)"
    yield _VALIDATOR, "WHERE l.account_code=buyer_code AND l.currency=currency_code", f"WHERE {account} AND l.currency=currency_code"
    yield _VALIDATOR, "FILTER (WHERE l.account_code=buyer_code),0) AS debt_book", f"FILTER (WHERE {account}),0) AS debt_book"
    yield _COMMERCIAL, "l.account_code IS DISTINCT FROM buyer_code AND", (
        "NOT accounting.fx_return_debt_account(basis->'settlement', l.account_code) AND"
    )
    yield _CARRY, "l.account_code=b.value->'settlement'->>'account' AND", (
        "accounting.fx_return_debt_account(b.value->'settlement', l.account_code) AND"
    )


def _replace(function, old, new):
    op.execute(f"""
    DO $patch$
    DECLARE definition text := pg_get_functiondef('{function}'::regprocedure);
    BEGIN
      IF cardinality(string_to_array(definition,$before${old}$before$)) <> 2 THEN
        RAISE EXCEPTION 'Unexpected FX return SQL definition for %','{function}';
      END IF;
      EXECUTE replace(definition,$before${old}$before$,$after${new}$after$);
    END
    $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8-sig"))
    for function, old, new in _patches():
        _replace(function, old, new)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
    LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
    DO $downgrade$
    BEGIN
      IF EXISTS (
        SELECT 1 FROM accounting.shipment_return_accounting_receipt
        WHERE (snapshot::jsonb #> '{fx_return_basis,settlement}') ? 'debt_positions'
      ) THEN
        RAISE EXCEPTION 'Cannot downgrade with foreign returns offset against two debt accounts';
      END IF;
    END
    $downgrade$;
    """)
    for function, old, new in reversed(list(_patches())):
        _replace(function, new, old)
    op.execute("""
    DROP FUNCTION accounting.verify_fx_return_debt_positions(
      accounting.shipment_return_accounting_receipt,accounting.entry,accounting.policy,text,text,jsonb,text);
    DROP FUNCTION accounting.fx_return_debt_account(jsonb,text);
    """)
