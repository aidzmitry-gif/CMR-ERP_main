"""Store atomic BYN FIFO expense reversals with exact accounting line sources."""

from alembic import op

revision = "0301"
down_revision = "0300"
branch_labels = None
depends_on = None

DDL = """
CREATE TABLE accounting.pool_expense_reversal (
  entry_id integer PRIMARY KEY REFERENCES accounting.entry(id),
  original_entry_id integer NOT NULL UNIQUE REFERENCES accounting.entry(id),
  organization_id integer NOT NULL REFERENCES accounting.organization(id),
  request_key uuid NOT NULL,
  command jsonb NOT NULL,
  basis jsonb NOT NULL,
  basis_digest varchar(64) NOT NULL CHECK (basis_digest ~ '^[a-f0-9]{64}$'),
  vat_links jsonb NOT NULL,
  UNIQUE (organization_id,request_key)
);

CREATE FUNCTION accounting.verify_pool_expense_reversal(target integer) RETURNS void LANGUAGE plpgsql AS $verify$
DECLARE r accounting.pool_expense_reversal; e accounting.entry; p accounting.late_pool_package;
        payable accounting.line; expected jsonb; actual jsonb; vat jsonb; original_date date;
BEGIN
  SELECT * INTO r FROM accounting.pool_expense_reversal WHERE entry_id=target;
  SELECT * INTO e FROM accounting.entry WHERE id=target;
  SELECT * INTO p FROM accounting.late_pool_package
    WHERE organization_id=r.organization_id AND late_entry_id=r.original_entry_id;
  SELECT posting_date INTO original_date FROM accounting.entry WHERE id=r.original_entry_id;
  IF p.id IS NULL OR e.organization_id IS DISTINCT FROM r.organization_id
     OR e.source IS DISTINCT FROM ('pool-expense-reversal:' || r.original_entry_id)
     OR e.operation IS DISTINCT FROM 'pool_expense_reversal'
     OR e.rule_version IS DISTINCT FROM 'pool-expense-reversal-v1'
     OR e.correction_of IS DISTINCT FROM r.original_entry_id OR e.opening OR e.source_version<>1
     OR p.calculation #>> '{document,expense_scope}' IS DISTINCT FROM 'itemized_inventory'
     OR p.calculation #>> '{document,currency}' IS DISTINCT FROM 'BYN'
     OR p.calculation->>'inventory_method' IS DISTINCT FROM 'fifo'
     OR e.posting_date IS DISTINCT FROM (r.command->>'posting_date')::date OR e.posting_date<original_date
     OR e.document_date IS DISTINCT FROM e.posting_date OR e.operation_date IS DISTINCT FROM e.posting_date
     OR e.policy_id IS DISTINCT FROM (r.command->>'policy_id')::integer
     OR e.explanation IS DISTINCT FROM r.command->>'reason'
     OR nullif(btrim(r.command->>'document_reference'),'') IS NULL
     OR r.command->>'document_reference'=p.calculation #>> '{document,invoice_reference}'
     OR r.command->'supplier_claim_account' IS DISTINCT FROM 'null'::jsonb
          AND r.command ? 'supplier_claim_account'
     OR (r.basis->>'expense_entry_id')::integer IS DISTINCT FROM r.original_entry_id
     OR (r.basis->>'as_of')::date IS DISTINCT FROM e.posting_date THEN
    RAISE EXCEPTION 'Pool expense reversal requires its exact source and command';
  END IF;
  PERFORM accounting.verify_late_pool_package(p.id);
  SELECT * INTO payable FROM accounting.line WHERE id=(r.basis->>'supplier_line_id')::integer
     AND entry_id=r.original_entry_id AND side='credit' AND account_code ~ '^60([.]|$)';
  IF payable.id IS NULL OR payable.amount IS DISTINCT FROM (r.basis->>'original_supplier_byn')::numeric
     OR EXISTS (
         SELECT 1 FROM accounting.entry prior JOIN accounting.line l ON l.entry_id=prior.id
         WHERE prior.organization_id=r.organization_id AND prior.id NOT IN (target,r.original_entry_id)
           AND l.account_code ~ '^60([.]|$)'
           AND accounting.period_expense_reference(l.dimensions::jsonb,payable.dimensions::jsonb)
     ) THEN
    RAISE EXCEPTION 'Pool expense reversal requires its fully unpaid supplier amount';
  END IF;
  IF EXISTS (
    WITH planned AS (
      SELECT (l->>'acquisition_entry_id')::integer AS entry_id, (l->>'acquisition_line_id')::integer AS line_id,
             sum((l->>'credit_byn')::numeric) AS amount
        FROM jsonb_array_elements(r.basis->'lines') l WHERE l->>'kind' IN ('inventory','sold') GROUP BY 1,2
    ), origins AS (
      SELECT (l->>'source_entry_id')::integer AS entry_id, (l->>'source_line_id')::integer AS line_id,
             sum((l->>'amount_byn')::numeric) AS amount
        FROM jsonb_array_elements(p.calculation::jsonb->'source_apportionment') l GROUP BY 1,2
    )
    SELECT 1 FROM planned FULL JOIN origins USING (entry_id,line_id)
    WHERE coalesce(planned.amount,0)<>coalesce(origins.amount,0)
  ) THEN
    RAISE EXCEPTION 'Pool expense reversal must conserve each source acquisition share';
  END IF;
  SELECT jsonb_agg(jsonb_build_array(src.account_code,src.dimensions::jsonb,
          (j.item->>'credit_byn')::numeric,'credit') ORDER BY j.ordinal)
    INTO expected
    FROM jsonb_array_elements(r.basis->'lines') WITH ORDINALITY j(item,ordinal)
    JOIN accounting.line src ON src.id=(j.item->>'source_line_id')::integer AND src.side='debit'
       AND src.entry_id=(j.item->>'source_entry_id')::integer AND src.account_code=j.item->>'account'
       AND src.dimensions::jsonb=j.item->'dimensions' AND src.currency='BYN' AND NOT src.cash
    JOIN accounting.entry original ON original.id=src.entry_id AND original.organization_id=r.organization_id
       AND original.posting_date<=e.posting_date AND original.id<target
    WHERE CASE j.item->>'kind'
      WHEN 'inventory' THEN src.account_code ~ '^(10|41)([.]|$)' AND src.quantity>0 AND src.category='asset'
        AND (original.operation='inventory_purchase'
             AND src.id=(j.item->>'acquisition_line_id')::integer
             AND src.entry_id=(j.item->>'acquisition_entry_id')::integer
          OR original.operation='customer_return' AND EXISTS (
            SELECT 1 FROM accounting.shipment_return_accounting_line returned
            JOIN accounting.line purchased ON purchased.id=(j.item->>'acquisition_line_id')::integer
                 AND purchased.entry_id=(j.item->>'acquisition_entry_id')::integer
            WHERE returned.accounting_line_id=src.id AND returned.accounting_entry_id=original.id
              AND returned.sku_code=purchased.dimensions->>'sku' AND returned.warehouse=purchased.dimensions->>'warehouse'
              AND returned.original_lot=purchased.dimensions->>'lot' AND src.account_code=purchased.account_code
              AND src.amount>=(j.item->>'credit_byn')::numeric))
      WHEN 'sold' THEN src.category='expense' AND original.operation='inventory_sale' AND (
        j.item->>'shipment_credit_line_id' IS NOT NULL AND EXISTS (
          SELECT 1 FROM accounting.physical_fifo_origins(r.organization_id,ARRAY[src.entry_id]) origin
          WHERE origin.credit_line=(j.item->>'shipment_credit_line_id')::integer
            AND origin.origin_entry=(j.item->>'acquisition_entry_id')::integer
            AND origin.origin_line=(j.item->>'acquisition_line_id')::integer
            AND src.id=(SELECT max(id) FROM accounting.line WHERE entry_id=src.entry_id AND id<origin.credit_line))
        OR j.item->>'shipment_credit_line_id' IS NULL AND EXISTS (
          SELECT 1 FROM accounting.inventory_sale_receipt sale
          CROSS JOIN LATERAL jsonb_array_elements(sale.cost::jsonb->'inventory_layers') layer
          WHERE sale.entry_id=src.entry_id AND sale.organization_id=r.organization_id
            AND sale.command->>'expense_account'=src.account_code
            AND sale.command::jsonb->'expense_dimensions'=src.dimensions::jsonb
            AND (layer->>'source_entry_id')::integer=(j.item->>'acquisition_entry_id')::integer
            AND (layer->>'source_line_id')::integer=(j.item->>'acquisition_line_id')::integer))
      WHEN 'vat' THEN src.entry_id=r.original_entry_id AND src.account_code ~ '^18([.]|$)'
                     AND src.amount=(j.item->>'credit_byn')::numeric
      WHEN 'period' THEN src.entry_id=r.original_entry_id AND src.category='expense'
                        AND src.amount=(j.item->>'credit_byn')::numeric
      ELSE FALSE END;
  IF jsonb_array_length(expected) IS DISTINCT FROM jsonb_array_length(r.basis->'lines') THEN
    RAISE EXCEPTION 'Pool expense reversal has an invalid source line';
  END IF;
  IF EXISTS (
    WITH planned AS (
      SELECT l->>'account' AS account, l->'dimensions' AS dims, sum((l->>'credit_byn')::numeric) AS amount
      FROM jsonb_array_elements(r.basis->'lines') l WHERE l->>'kind'='inventory' GROUP BY 1,2
    )
    SELECT 1 FROM planned adjustment LEFT JOIN LATERAL (
      SELECT sum(l.quantity*CASE l.side WHEN 'debit' THEN 1 ELSE -1 END) AS quantity,
             sum(l.amount*CASE l.side WHEN 'debit' THEN 1 ELSE -1 END) AS amount
      FROM accounting.line l JOIN accounting.entry stock ON stock.id=l.entry_id
      WHERE stock.organization_id=r.organization_id AND stock.id<target AND stock.posting_date<=e.posting_date
        AND l.account_code=adjustment.account AND l.dimensions::jsonb=adjustment.dims AND l.currency='BYN'
    ) lot_balance ON true WHERE coalesce(lot_balance.quantity,0)<=0 OR lot_balance.amount<adjustment.amount
  ) THEN
    RAISE EXCEPTION 'Pool expense reversal exceeds the open inventory value';
  END IF;
  expected := expected || jsonb_build_array(jsonb_build_array(payable.account_code,
                 payable.dimensions::jsonb,payable.amount,'debit'));
  SELECT jsonb_agg(jsonb_build_array(account_code,dimensions::jsonb,amount,side) ORDER BY id)
    INTO actual FROM accounting.line WHERE entry_id=target AND currency='BYN' AND quantity IS NULL
      AND NOT cash AND amount>0;
  IF actual IS DISTINCT FROM expected
     OR jsonb_array_length(actual)<>(SELECT count(*) FROM accounting.line WHERE entry_id=target)
     OR e.digest IS DISTINCT FROM accounting.financial_sha(accounting.financial_posting_body(target))
     OR r.basis_digest IS DISTINCT FROM accounting.financial_sha(jsonb_build_object(
          'command',r.command,'basis',r.basis,'posting',e.digest)) THEN
    RAISE EXCEPTION 'Pool expense reversal lines differ from their confirmed basis';
  END IF;
  WITH numbered AS (
    SELECT id,row_number() OVER (ORDER BY id) AS ordinal FROM accounting.line WHERE entry_id=target
  )
  SELECT coalesce(jsonb_agg(jsonb_build_object('original_register_id',v.id,'reversal_register_id',new_v.id)
      ORDER BY j.ordinal),'[]'::jsonb) INTO vat
    FROM jsonb_array_elements(r.basis->'lines') WITH ORDINALITY j(item,ordinal)
    JOIN numbered n USING (ordinal)
    JOIN accounting.input_vat_register_entry v ON v.line_id=(j.item->>'source_line_id')::integer
      AND v.entry_id=r.original_entry_id AND v.organization_id=r.organization_id
    JOIN accounting.input_vat_register_entry new_v ON new_v.line_id=n.id AND new_v.entry_id=target
      AND new_v.organization_id=r.organization_id AND new_v.deduction_status='not_eligible'
      AND new_v.tax_period=to_char(e.posting_date,'YYYY-MM') AND new_v.actor=e.actor
      AND new_v.invoice_reference=r.command->>'document_reference'
      AND new_v.eschf_status=r.command #>> '{vat,eschf_status}'
      AND new_v.eschf_identifier IS NOT DISTINCT FROM (r.command #>> '{vat,eschf_identifier}')
      AND new_v.right_basis=r.command #>> '{vat,right_basis}'
      AND new_v.evidence=r.command #>> '{vat,evidence}'
    WHERE j.item->>'kind'='vat';
  IF vat IS DISTINCT FROM r.vat_links OR jsonb_array_length(vat) <> (
      SELECT count(*) FROM accounting.line WHERE entry_id=r.original_entry_id AND account_code ~ '^18([.]|$)'
  ) THEN
    RAISE EXCEPTION 'Pool expense reversal requires linked input VAT adjustments';
  END IF;
END $verify$;

CREATE FUNCTION accounting.pool_expense_reversal_origins(org integer, entries integer[])
RETURNS TABLE(reversal_entry integer,reversal_line integer,source_entry integer,source_line integer)
LANGUAGE plpgsql AS $fn$
DECLARE item accounting.pool_expense_reversal;
BEGIN
  FOR item IN SELECT * FROM accounting.pool_expense_reversal WHERE organization_id=org AND entry_id=ANY(entries)
  LOOP
    PERFORM accounting.verify_pool_expense_reversal(item.entry_id);
    RETURN QUERY
    WITH numbered AS (
      SELECT id,row_number() OVER (ORDER BY id) AS ordinal FROM accounting.line WHERE entry_id=item.entry_id
    )
    SELECT item.entry_id,n.id,(j.row->>'source_entry_id')::integer,(j.row->>'source_line_id')::integer
    FROM jsonb_array_elements(item.basis->'lines') WITH ORDINALITY j(row,ordinal)
    JOIN numbered n USING (ordinal) WHERE j.row->>'kind'='inventory';
  END LOOP;
END $fn$;

CREATE FUNCTION accounting.check_pool_expense_reversal() RETURNS trigger LANGUAGE plpgsql AS $guard$
BEGIN
  IF TG_TABLE_NAME='entry' THEN
    IF NOT EXISTS (SELECT 1 FROM accounting.access_grant g WHERE g.organization_id=NEW.organization_id
                   AND g.subject=NEW.actor AND g.role='chief') THEN
      RAISE EXCEPTION 'Pool expense reversal requires accounting write access';
    END IF;
    PERFORM accounting.verify_pool_expense_reversal(NEW.id);
  ELSE PERFORM accounting.verify_pool_expense_reversal(NEW.entry_id); END IF;
  RETURN NULL;
END $guard$;
CREATE CONSTRAINT TRIGGER complete_pool_expense_reversal_entry AFTER INSERT ON accounting.entry
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
  WHEN (NEW.operation='pool_expense_reversal' OR NEW.source LIKE 'pool-expense-reversal:%'
        OR NEW.rule_version='pool-expense-reversal-v1')
  EXECUTE FUNCTION accounting.check_pool_expense_reversal();
CREATE CONSTRAINT TRIGGER complete_pool_expense_reversal_receipt AFTER INSERT ON accounting.pool_expense_reversal
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION accounting.check_pool_expense_reversal();
CREATE TRIGGER immutable_pool_expense_reversal BEFORE UPDATE OR DELETE OR TRUNCATE
  ON accounting.pool_expense_reversal FOR EACH STATEMENT EXECUTE FUNCTION accounting.reject_period_expense_reversal_mutation();

CREATE FUNCTION accounting.protect_pool_expense_reversal() RETURNS trigger LANGUAGE plpgsql AS $guard$
BEGIN
  IF EXISTS (
    SELECT 1 FROM accounting.pool_expense_reversal r
    JOIN accounting.entry e ON e.id=NEW.entry_id AND e.organization_id=r.organization_id
    JOIN accounting.line payable ON payable.id=(r.basis->>'supplier_line_id')::integer
    WHERE r.entry_id<>NEW.entry_id AND
          accounting.period_expense_reference(NEW.dimensions::jsonb,payable.dimensions::jsonb)
  ) THEN
    RAISE EXCEPTION 'This supplier expense has already been reversed';
  END IF;
  RETURN NEW;
END $guard$;
CREATE TRIGGER protect_pool_expense_reversal_settlement BEFORE INSERT ON accounting.line
  FOR EACH ROW WHEN (NEW.account_code ~ '^60([.]|$)') EXECUTE FUNCTION accounting.protect_pool_expense_reversal();
"""

SHIPMENT_ORIGINAL = "IF value_only AND policy.inventory_method='fifo'"
SHIPMENT_REVERSAL = """IF value_only AND movement.operation='pool_expense_reversal' THEN
        IF policy.inventory_method<>'fifo' OR movement.side<>'credit' OR movement.amount<=0 OR qty<=0
           OR NOT EXISTS (SELECT 1 FROM accounting.pool_expense_reversal_origins(
                 r.organization_id,ARRAY[movement.entry_id]) origins
             WHERE origins.reversal_line=movement.id
               AND origins.source_entry=(cost#>>'{inventory_layers,0,source_entry_id}')::integer
               AND origins.source_line=(cost#>>'{inventory_layers,0,source_line_id}')::integer)
        THEN RAISE EXCEPTION 'FIFO expense reversal lacks its verified inventory origin'; END IF;
      ELSIF value_only AND policy.inventory_method='fifo'"""


EXPENSE_MARKER = """    ) THEN
        RAISE EXCEPTION 'Expense source lines require their confirmed supplier primary document';"""
REVERSAL_MARKER = """    ) AND NOT EXISTS (
        SELECT 1 FROM accounting.pool_expense_reversal r JOIN accounting.entry e ON e.id=r.entry_id
        WHERE r.entry_id=NEW.entry_id AND e.operation='pool_expense_reversal'
          AND e.organization_id=r.organization_id
""" + EXPENSE_MARKER


def _replace(function, old, new):
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$before${old}$before$))<>2 THEN
          RAISE EXCEPTION 'Unexpected FIFO expense validation definition';
        END IF;
        EXECUTE replace(body,$before${old}$before$,$after${new}$after$);
      END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(DDL)
        _replace("accounting.validate_shipment_costs(integer)", SHIPMENT_ORIGINAL, SHIPMENT_REVERSAL)
        _replace("accounting.require_itemized_expense_source()", EXPENSE_MARKER, REVERSAL_MARKER)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
        DO $isolation$ BEGIN
          IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'Pool expense reversal downgrade requires read committed isolation';
          END IF;
        END $isolation$;
        LOCK TABLE accounting.pool_expense_reversal IN ACCESS EXCLUSIVE MODE;
        DO $check$ BEGIN
          IF EXISTS (SELECT 1 FROM accounting.pool_expense_reversal) THEN
            RAISE EXCEPTION 'Cannot downgrade with posted pool expense reversals';
          END IF;
        END $check$;
    """)
    _replace("accounting.require_itemized_expense_source()", REVERSAL_MARKER, EXPENSE_MARKER)
    _replace("accounting.validate_shipment_costs(integer)", SHIPMENT_REVERSAL, SHIPMENT_ORIGINAL)
    op.execute("""
        DROP TRIGGER protect_pool_expense_reversal_settlement ON accounting.line;
        DROP TRIGGER complete_pool_expense_reversal_entry ON accounting.entry;
        DROP TABLE accounting.pool_expense_reversal;
        DROP FUNCTION accounting.protect_pool_expense_reversal();
        DROP FUNCTION accounting.check_pool_expense_reversal();
        DROP FUNCTION accounting.pool_expense_reversal_origins(integer,integer[]);
        DROP FUNCTION accounting.verify_pool_expense_reversal(integer);
    """)
