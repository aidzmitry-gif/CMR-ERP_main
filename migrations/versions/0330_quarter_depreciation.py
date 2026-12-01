"""Verify depreciation posted in the same transaction as a quarter close."""

from pathlib import Path

from alembic import op

revision = "0330"
down_revision = "0329"
branch_labels = None
depends_on = None

FUNCTION = "accounting.validate_quarter_posting_packet(integer)"
PATCHES = (
    ("  posted_ids integer[]:='{}';", "  month_depreciation integer[];\n  posted_ids integer[]:='{}';"),
    (
        "    prior_entries:=CASE WHEN original IS NULL THEN 0 ELSE cardinality(posted_ids) END;",
        """    month_depreciation:=accounting.verify_quarter_depreciation(q, month_code, reviewed);
    IF cardinality(month_depreciation)>0 AND reviewed->'policy_id'
       IS DISTINCT FROM member.snapshot::jsonb #> '{preview,policy_id}' THEN
      RAISE EXCEPTION 'Quarter depreciation policy differs from the verified closing policy';
    END IF;
    prior_entries:=CASE WHEN original IS NULL THEN 0 ELSE cardinality(posted_ids) END
                   +cardinality(month_depreciation);""",
    ),
    (
        "    posted_ids:=posted_ids||array_remove",
        "    posted_ids:=posted_ids||month_depreciation||array_remove",
    ),
    (
        "  IF cardinality(new_receipts)=0",
        """  IF EXISTS(SELECT 1 FROM jsonb_array_elements(coalesce(q.snapshot::jsonb->'depreciation_postings','[]')) item
      WHERE (item->>'month'=ANY(closed_now)) IS NOT TRUE) THEN
    RAISE EXCEPTION 'Quarter depreciation belongs to an open reviewed month';
  END IF;
  IF cardinality(new_receipts)=0""",
    ),
)


def rewrite(connection, *, restore=False):
    definition = connection.exec_driver_sql(f"SELECT pg_get_functiondef('{FUNCTION}'::regprocedure)").scalar_one()
    for first, second in reversed(PATCHES) if restore else PATCHES:
        old, new = (second, first) if restore else (first, second)
        if definition.count(old) != 1:
            raise RuntimeError(f"Unexpected definition of {FUNCTION}: {old}")
        definition = definition.replace(old, new)
    connection.exec_driver_sql(definition, execution_options={"no_parameters": True})


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    bind.exec_driver_sql(sql, execution_options={"no_parameters": True})
    rewrite(bind)


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if bind.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Quarter depreciation downgrade requires READ COMMITTED")
    bind.exec_driver_sql("LOCK TABLE accounting.financial_quarter_close_receipt IN ACCESS EXCLUSIVE MODE")
    if bind.exec_driver_sql("""
        SELECT 1 FROM accounting.financial_quarter_close_receipt
        WHERE snapshot::jsonb ? 'depreciation_postings' LIMIT 1
    """).first():
        raise RuntimeError("Cannot downgrade after recording quarterly depreciation")
    rewrite(bind, restore=True)
    bind.exec_driver_sql(
        "DROP FUNCTION accounting.verify_quarter_depreciation(accounting.financial_quarter_close_receipt,text,jsonb)"
    )
