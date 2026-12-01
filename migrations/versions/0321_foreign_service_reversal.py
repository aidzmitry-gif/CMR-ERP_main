"""Reverse a foreign service act against its original journal and settlement history."""
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0321"
down_revision = "0320"
branch_labels = None
depends_on = None

REVERSAL = "sales.check_service_performance_reversal()"
RECEIPT = "sales.require_service_performance_reversal()"
VALUE = "accounting.verify_first_foreign_service_value_for_post(integer,integer,date,jsonb,jsonb,integer)"
HISTORY = ("accounting.foreign_service_history(integer,sales.deal_document,sales.deal_document,"
           "date,jsonb,integer[],integer,text)")
CARRY = "accounting.fx_service_carry_currency(accounting.entry,accounting.line)"
ADVANCE = "accounting.require_foreign_customer_advance_receipt()"
TRIGGER = """CREATE CONSTRAINT TRIGGER require_service_performance_reversal AFTER INSERT ON accounting.entry
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
WHEN (NEW.operation='customer_service_reversal' OR NEW.rule_version {rules}
      OR lower(btrim(NEW.source)) LIKE 'sales:service-performance-reversal:%' OR NEW.correction_of IS NOT NULL)
EXECUTE FUNCTION sales.require_service_performance_reversal()"""
POSTED = "IN ('customer-service-reversal-v1','customer-service-reversal-fx-v1')"

PATCHES = (
    (REVERSAL, "    expected_lines jsonb;", """    expected_lines jsonb;
    foreign_act boolean;
    expected_body jsonb;"""),
    (REVERSAL, """    IF act.snapshot->'result'->>'currency' IS DISTINCT FROM 'BYN' THEN
        RAISE check_violation USING MESSAGE = 'Foreign service act requires its dedicated reversal';
    END IF;""", """    foreign_act := act.snapshot->'result'->>'currency' IN ('USD','EUR');"""),
    (REVERSAL, "OR posting.rule_version <> 'customer-service-reversal-v1'", """OR posting.rule_version IS DISTINCT FROM
           (CASE WHEN foreign_act THEN 'customer-service-reversal-fx-v1' ELSE 'customer-service-reversal-v1' END)"""),
    (REVERSAL, """    IF posting.digest IS DISTINCT FROM accounting.financial_sha(accounting.financial_posting_body(posting.id)) THEN""",
     """    IF foreign_act THEN
        IF NOT EXISTS (SELECT 1 FROM accounting.entry_transaction t WHERE t.entry_id=posting.id
                       AND t.root_transaction=txid_current()) THEN
            RAISE check_violation USING MESSAGE = 'Foreign service reversal requires the same journal transaction';
        END IF;
        PERFORM accounting.verify_foreign_service_reversal_history(NEW.organization_id,act.document_id,
            act.entry_id,NEW.reversed_on,posting.id);
        expected_body := accounting.foreign_service_reversal_body(act,posting);
        IF accounting.posting_body_projection(expected_body,false) IS DISTINCT FROM
               accounting.posting_body_projection(accounting.financial_posting_body(posting.id),false) THEN
            RAISE check_violation USING MESSAGE = 'Foreign service reversal journal differs from its original';
        END IF;
    ELSE
        expected_body := accounting.financial_posting_body(posting.id);
    END IF;
    IF posting.digest IS DISTINCT FROM accounting.financial_sha(expected_body) THEN"""),
    (RECEIPT, "NEW.rule_version='customer-service-reversal-v1'", f"NEW.rule_version {POSTED}"),
    (HISTORY, "    payments jsonb := '[]';", "    payments jsonb := '[]';\n    reversals jsonb := '[]';"),
    (HISTORY, """            r.performance_id AS reversed
        FROM sales.service_performance a JOIN accounting.entry e ON a.entry_id=e.id
        LEFT JOIN sales.service_performance_reversal r ON r.performance_id=a.id""",
     """            reversal.id AS reverse_id,reversal.posting_date AS reverse_date,
            reversal.rule_version AS reverse_rule,reversal.digest AS reverse_digest
        FROM sales.service_performance a JOIN accounting.entry e ON a.entry_id=e.id
        LEFT JOIN sales.service_performance_reversal r ON r.performance_id=a.id
        LEFT JOIN accounting.entry reversal ON reversal.id=r.entry_id"""),
    (HISTORY, "IF previous.posting_date>performed OR previous.reversed IS NOT NULL",
     "IF previous.posting_date>performed OR previous.reverse_date>performed"),
    (HISTORY, "        acts := acts ||", """        IF previous.reverse_id IS NOT NULL THEN
            IF previous.reverse_rule IS DISTINCT FROM 'customer-service-reversal-fx-v1' THEN
                RAISE check_violation USING MESSAGE = 'Foreign service history has an incompatible reversal';
            END IF;
            admitted := array_append(array_append(admitted,previous.entry_id),previous.reverse_id);
            reversals := reversals || jsonb_build_array(jsonb_build_object('act_id',previous.id,
                'entry_id',previous.reverse_id,'digest',previous.reverse_digest,'date',previous.reverse_date));
            CONTINUE;
        END IF;
        acts := acts ||"""),
    (HISTORY, "'acts',acts,'payments',payments,", "'acts',acts,'payments',payments,'reversals',reversals,"),
    (VALUE, "    IF review IS DISTINCT FROM expected THEN", """    IF jsonb_array_length(history->'reversals')>0 THEN
        expected := expected || jsonb_build_object('prior_reversals',history->'reversals');
    END IF;
    IF review IS DISTINCT FROM expected THEN"""),
    (CARRY, """    WHERE e.rule_version='customer-service-sale-fx-v1' AND a.entry_id=e.id
      AND a.organization_id=e.organization_id""", """    LEFT JOIN sales.service_performance_reversal r ON r.performance_id=a.id
    WHERE ((e.rule_version='customer-service-sale-fx-v1' AND a.entry_id=e.id)
        OR (e.rule_version='customer-service-reversal-fx-v1' AND r.entry_id=e.id AND e.correction_of=a.entry_id))
      AND a.organization_id=e.organization_id"""),
    (ADVANCE, "          WHERE a.entry_id=NEW.entry_id AND e.rule_version='customer-service-sale-fx-v1')",
     """          WHERE a.entry_id=NEW.entry_id AND e.rule_version='customer-service-sale-fx-v1')
      AND NOT EXISTS (SELECT 1 FROM sales.service_performance_reversal r
          JOIN accounting.entry e ON e.id=r.entry_id
          WHERE r.entry_id=NEW.entry_id AND e.rule_version='customer-service-reversal-fx-v1')"""),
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
    op.execute("DROP TRIGGER require_service_performance_reversal ON accounting.entry")
    execute(connection, TRIGGER.format(rules="='customer-service-reversal-v1'" if restore else POSTED))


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
        raise RuntimeError("Foreign service reversal downgrade requires READ COMMITTED")
    op.execute("LOCK TABLE sales.service_performance_reversal, accounting.entry, accounting.line IN ACCESS EXCLUSIVE MODE")
    if connection.exec_driver_sql("""
        SELECT 1 FROM accounting.entry WHERE rule_version='customer-service-reversal-fx-v1' LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade with recorded foreign service reversals")
    rewrite(connection, restore=True)
    op.execute("DROP FUNCTION accounting.foreign_service_reversal_body(sales.service_performance,accounting.entry)")
    op.execute("DROP FUNCTION accounting.verify_foreign_service_reversal_history(integer,integer,integer,date,integer)")
