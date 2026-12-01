"""Check a planned bank payment against the immutable supplier registration."""

from alembic import op

revision = "0346"
down_revision = "0345"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      CREATE FUNCTION accounting.supplier_plan_registered_tax_id(org integer, expense_entry integer)
      RETURNS text LANGUAGE sql STABLE AS $registration$
        -- NULL is a legacy document with no registration. An empty value
        -- marks incomplete registration and must not accept any bank row.
        SELECT CASE
          WHEN coalesce(jsonb_typeof(r.document::jsonb->'registration'),'null')='null' THEN NULL
          WHEN jsonb_typeof(r.document::jsonb #> '{registration,supplier_unp}')='string'
            THEN btrim(r.document #>> '{registration,supplier_unp}')
          ELSE ''
        END
        FROM accounting.entry e
        JOIN procurement.additional_expense_document d ON d.organization_id=e.organization_id
          AND e.source='procurement:additional-expense:'||d.id
        JOIN procurement.additional_expense_revision r ON r.expense_id=d.id AND r.version=e.source_version
        WHERE e.organization_id=org AND e.id=expense_entry AND e.operation='inventory_late_cost'
      $registration$;

      CREATE FUNCTION accounting.guard_supplier_plan_registered_tax_id() RETURNS trigger
      LANGUAGE plpgsql AS $confirmation$
      DECLARE expected_tax_id text;
      DECLARE bank_tax_id text;
      BEGIN
        -- The preceding supplier_plan_bank_guard authenticates the plan and statement.
        expected_tax_id := accounting.supplier_plan_registered_tax_id(
          NEW.organization_id,(NEW.snapshot #>> '{supplier_payment_plan,expense_entry_id}')::integer);
        IF expected_tax_id IS NULL THEN RETURN NULL; END IF;
        SELECT nullif(btrim(payer_unp),'') INTO STRICT bank_tax_id
        FROM finance.bank_transaction WHERE id=NEW.source_transaction_id;
        IF bank_tax_id IS DISTINCT FROM expected_tax_id THEN
          RAISE EXCEPTION 'Statement counterparty identifier does not match the registered supplier';
        END IF;
        RETURN NULL;
      END $confirmation$;

      CREATE TRIGGER supplier_plan_registered_tax_id_guard AFTER INSERT ON accounting.bank_import_receipt
      FOR EACH ROW WHEN (NEW.snapshot::jsonb ? 'supplier_payment_plan')
      EXECUTE FUNCTION accounting.guard_supplier_plan_registered_tax_id();
    """)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DROP TRIGGER supplier_plan_registered_tax_id_guard ON accounting.bank_import_receipt;
      DROP FUNCTION accounting.guard_supplier_plan_registered_tax_id();
      DROP FUNCTION accounting.supplier_plan_registered_tax_id(integer,integer);
    """)
