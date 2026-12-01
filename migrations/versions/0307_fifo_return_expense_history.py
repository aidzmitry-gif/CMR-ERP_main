"""Verify a FIFO return on its original date and derive one expense's return shares."""

from pathlib import Path

from alembic import op

revision = "0307"
down_revision = "0306"
branch_labels = None
depends_on = None

GROUPS = "accounting.shipment_return_split_groups(integer,integer,text,text,jsonb,date,integer)"
COUNTERFACTUAL = "accounting.shipment_return_split_groups(integer,integer,text,text,jsonb,date,integer,integer)"

UNBOUNDED = """    IF EXISTS (SELECT 1 FROM accounting.pool_expense_reversal rev
               WHERE rev.organization_id=org AND rev.original_entry_id=package_row.late_entry_id) THEN"""
DATED = """    IF EXISTS (SELECT 1 FROM accounting.pool_expense_reversal rev
               JOIN accounting.entry correction ON correction.id=rev.entry_id AND correction.organization_id=org
               WHERE rev.organization_id=org AND rev.original_entry_id=package_row.late_entry_id
                 AND correction.posting_date<=cutoff AND correction.id<before_entry) THEN"""
PACKAGE_CUTOFF = "p.organization_id=org AND e.posting_date<=cutoff AND e.id<before_entry"
OTHER_PACKAGES = PACKAGE_CUTOFF + "\n      AND p.id IS DISTINCT FROM omitted_package"
PARAMETER = "cutoff date, before_entry integer)"


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(f"""
        DO $patch$
        DECLARE body text := pg_get_functiondef('{GROUPS}'::regprocedure);
        BEGIN
          IF cardinality(string_to_array(body,$old${UNBOUNDED}$old$))<>2
             OR cardinality(string_to_array(body,$old${PACKAGE_CUTOFF}$old$))<>4
             OR cardinality(string_to_array(body,$old${PARAMETER}$old$))<>2 THEN
            RAISE EXCEPTION 'Unexpected historical split-return verifier';
          END IF;
          body := replace(body,$old${UNBOUNDED}$old$,$new${DATED}$new$);
          EXECUTE body;
          body := replace(body,$old${PARAMETER}$old$,'cutoff date, before_entry integer, omitted_package integer)');
          EXECUTE replace(body,$old${PACKAGE_CUTOFF}$old$,$new${OTHER_PACKAGES}$new$);
        END
        $patch$;
    """)
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(f"""
        DO $isolation$
        BEGIN
          IF current_setting('transaction_isolation')<>'read committed' THEN
            RAISE EXCEPTION 'Historical return downgrade requires read committed isolation';
          END IF;
        END
        $isolation$;
        LOCK TABLE accounting.pool_expense_reversal,accounting.shipment_return_accounting_receipt
          IN ACCESS EXCLUSIVE MODE;
        DO $patch$
        DECLARE body text := pg_get_functiondef('{GROUPS}'::regprocedure);
        BEGIN
          IF EXISTS (SELECT 1 FROM accounting.pool_expense_reversal rev
            JOIN accounting.late_pool_package p
              ON p.organization_id=rev.organization_id AND p.late_entry_id=rev.original_entry_id
            CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'pools') pool
            CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') movement
            JOIN accounting.shipment_return_accounting_receipt r ON r.organization_id=p.organization_id
              AND r.shipment_receipt_id=(movement->>'receipt_id')::integer
            WHERE movement->>'kind'='shipment_split' AND r.snapshot::jsonb ? 'split_cogs') THEN
            RAISE EXCEPTION 'Cannot downgrade after a split-return expense has been reversed';
          END IF;
          IF cardinality(string_to_array(body,$old${DATED}$old$))<>2 THEN
            RAISE EXCEPTION 'Unexpected dated split-return verifier';
          END IF;
          EXECUTE replace(body,$old${DATED}$old$,$new${UNBOUNDED}$new$);
        END
        $patch$;
        DROP FUNCTION accounting.split_return_expense_share(integer,integer,integer,integer);
        DROP FUNCTION {COUNTERFACTUAL};
    """)
