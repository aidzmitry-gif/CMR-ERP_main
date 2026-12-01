"""Include direct bank statements in the supplier payment cap."""

from alembic import op

revision = "0345"
down_revision = "0344"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      CREATE OR REPLACE FUNCTION accounting.supplier_plan_booked_through(org integer, expense integer)
      RETURNS date LANGUAGE sql STABLE AS $horizon$
        SELECT greatest(
          (SELECT max(posting_date) FROM accounting.supplier_plan_fulfillment
           WHERE organization_id=org AND expense_entry_id=expense),
          (SELECT max(bank.posting_date)
           FROM accounting.entry origin
           JOIN accounting.line payable ON payable.entry_id=origin.id
           JOIN accounting.bank_import_receipt receipt
             ON receipt.organization_id=org AND receipt.posting_date>=origin.posting_date
           JOIN accounting.entry bank ON bank.id=receipt.entry_id AND bank.organization_id=org
           JOIN accounting.line settlement ON settlement.entry_id=bank.id
             AND settlement.account_code=receipt.settlement_account AND settlement.currency=payable.currency
           JOIN finance.bank_transaction source ON source.id=receipt.source_transaction_id
           JOIN accounting.source_binding binding ON binding.source_id=source.id
             AND binding.organization_id=org AND binding.source_type='finance_bank_transaction'
             AND binding.ownership='own'
           WHERE origin.id=expense AND origin.organization_id=org
             AND payable.account_code ~ '^60([.]|$)' AND payable.side='credit'
             AND payable.category='liability' AND NOT payable.cash
             AND settlement.side='debit' AND settlement.category='liability' AND NOT settlement.cash
             AND bank.operation='bank_settlement' AND bank.correction_of IS NULL AND NOT bank.opening
             AND source.direction='payment' AND NOT (receipt.command::jsonb ? 'supplier_payment_plan')
             AND ((payable.currency='BYN' AND settlement.account_code ~ '^60([.]|$)'
                   AND accounting.period_expense_reference(settlement.dimensions::jsonb,payable.dimensions::jsonb))
                 OR (settlement.account_code=payable.account_code
                     AND settlement.dimensions::jsonb=payable.dimensions::jsonb)))
        )
      $horizon$;
    """)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      CREATE OR REPLACE FUNCTION accounting.supplier_plan_booked_through(org integer, expense integer)
      RETURNS date LANGUAGE sql STABLE AS $horizon$
        SELECT max(posting_date) FROM accounting.supplier_plan_fulfillment
        WHERE organization_id=org AND expense_entry_id=expense
      $horizon$;
    """)
