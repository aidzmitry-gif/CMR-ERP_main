-- Lock before checking receipts so a concurrent closing cannot race the downgrade.
LOCK TABLE accounting.financial_quarter_close_receipt IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
  IF EXISTS(SELECT 1 FROM accounting.financial_quarter_close_receipt) THEN
    RAISE EXCEPTION 'Cannot downgrade after recording financial quarter closing receipts';
  END IF;
END $$;

CREATE OR REPLACE FUNCTION accounting.guard_financial_envelope() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE kind text; month_code text; row_json jsonb;
BEGIN
  row_json:=to_jsonb(NEW);
  PERFORM 1 FROM accounting.organization WHERE id=NEW.organization_id FOR UPDATE;
  IF EXISTS(SELECT 1 FROM accounting.financial_receipt_transaction t
    JOIN accounting.financial_close_receipt c ON t.kind='close' AND t.receipt_id=c.id
    WHERE t.root_transaction=txid_current() AND c.organization_id=NEW.organization_id)
    OR EXISTS(SELECT 1 FROM accounting.financial_receipt_transaction t
    JOIN accounting.financial_reopen_receipt r ON t.kind='reopen' AND t.receipt_id=r.id
    WHERE t.root_transaction=txid_current() AND r.organization_id=NEW.organization_id) THEN
    RAISE EXCEPTION 'Only one financial command per organization and root transaction is allowed';
  END IF;
  kind:=CASE WHEN TG_TABLE_NAME='financial_close_receipt' THEN 'close' ELSE 'reopen' END;
  month_code:=CASE WHEN kind='close' THEN row_json->>'month' ELSE row_json->>'from_month' END;
  IF NEW.request_key IS DISTINCT FROM (NEW.request_key::uuid)::text
     OR month_code !~ '^[0-9]{4}-(0[1-9]|1[0-2])$'
     OR btrim(NEW.actor)='' OR jsonb_typeof(NEW.command::jsonb) IS DISTINCT FROM 'object'
     OR jsonb_typeof(NEW.snapshot::jsonb) IS DISTINCT FROM 'object'
     OR NEW.command::jsonb->>'request_key' IS DISTINCT FROM NEW.request_key
     OR NEW.command::jsonb->>(CASE WHEN kind='close' THEN 'month' ELSE 'from_month' END) IS DISTINCT FROM month_code
     OR NEW.command_digest IS DISTINCT FROM accounting.financial_sha(NEW.command::jsonb)
     OR NEW.digest IS DISTINCT FROM accounting.financial_sha(jsonb_build_object(
         'organization_id',NEW.organization_id,'request_key',NEW.request_key,'kind',kind,
         'command',NEW.command,'command_digest',NEW.command_digest,'snapshot',NEW.snapshot,'actor',NEW.actor)) THEN
    RAISE EXCEPTION 'Invalid financial receipt envelope';
  END IF;
  IF kind='close' THEN
    PERFORM accounting.require_financial_entry_root((row_json->>'monthly_entry_id')::integer,NEW.organization_id,NEW.actor,'period_close');
    PERFORM accounting.require_financial_entry_root((row_json->>'annual_entry_id')::integer,NEW.organization_id,NEW.actor,'period_close');
  END IF;
  RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION accounting.validate_close_periods() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE org_key integer; r accounting.financial_close_receipt; b accounting.period_root_basis;
  original jsonb; target_before jsonb; p accounting.period; k bigint; initial_generation bigint;
  new_target integer; final_org bigint;
BEGIN
  IF TG_TABLE_NAME='organization' THEN org_key:=NEW.id;
  ELSE org_key:=NEW.organization_id; END IF;
  -- Completeness applies to every open-to-closed transition, including the
  -- manual path without a financial transfer receipt. Only this root's
  -- transitions are checked: a later delivery remains a durable pending item.
  IF EXISTS (
    SELECT 1 FROM accounting.period_change c
    WHERE c.root_transaction=txid_current() AND c.organization_id=org_key
      AND c.before_row->'closed'='false'::jsonb AND c.after_row->'closed'='true'::jsonb
      AND (EXISTS (SELECT 1 FROM accounting.inbox i WHERE i.organization_id=org_key
                    AND i.month<=c.after_row->>'month' AND i.entry_id IS NULL)
           OR EXISTS (SELECT 1 FROM accounting.source_control s WHERE s.organization_id=org_key
                    AND s.month<=c.after_row->>'month' AND s.entry_id IS NULL))
  ) THEN
    RAISE EXCEPTION 'Unposted documents prevent closing';
  END IF;
  SELECT q.* INTO r FROM accounting.financial_close_receipt q
    JOIN accounting.financial_receipt_transaction t ON t.kind='close' AND t.receipt_id=q.id
    WHERE t.root_transaction=txid_current() AND q.organization_id=org_key;
  IF r.id IS NULL THEN RETURN NULL; END IF;
  SELECT * INTO b FROM accounting.period_root_basis
    WHERE root_transaction=txid_current() AND organization_id=org_key;
  SELECT value INTO target_before FROM jsonb_array_elements(b.periods_before) WHERE value->>'month'=r.month;
  IF b.organization_id IS NULL OR target_before->'closed'='true'::jsonb THEN
    RAISE EXCEPTION 'Closing requires an initially open period';
  END IF;
  initial_generation:=COALESCE((target_before->>'generation')::bigint,0);
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(b.active_closes_before) WHERE value->>'month'=r.month) THEN
    RAISE EXCEPTION 'Period already has an active close';
  END IF;
  IF EXISTS (SELECT 1 FROM jsonb_array_elements(b.periods_before)
      WHERE value->>'month'<r.month AND value->'closed'='false'::jsonb) THEN
    RAISE EXCEPTION 'Close earlier periods first';
  END IF;
  IF EXISTS (SELECT 1 FROM accounting.inbox WHERE organization_id=org_key AND month<=r.month AND entry_id IS NULL)
     OR EXISTS (SELECT 1 FROM accounting.source_control WHERE organization_id=org_key AND month<=r.month AND entry_id IS NULL) THEN
    RAISE EXCEPTION 'Unposted documents prevent closing';
  END IF;
  new_target:=CASE WHEN target_before IS NULL THEN 1 ELSE 0 END;
  IF EXISTS (SELECT 1 FROM accounting.entry e JOIN accounting.entry_transaction t ON t.entry_id=e.id
      WHERE t.root_transaction=txid_current() AND e.organization_id=org_key
        AND e.id IS DISTINCT FROM r.monthly_entry_id AND e.id IS DISTINCT FROM r.annual_entry_id) THEN
    RAISE EXCEPTION 'Closing transaction contains unrelated entries';
  END IF;
  SELECT count(*) INTO k FROM accounting.entry e JOIN accounting.entry_transaction t ON t.entry_id=e.id
    WHERE t.root_transaction=txid_current() AND e.organization_id=org_key;
  SELECT generation INTO final_org FROM accounting.organization WHERE id=org_key;
  IF final_org<>b.organization_generation+k OR r.command::jsonb->'expected_generation' IS DISTINCT FROM to_jsonb(initial_generation) THEN
    RAISE EXCEPTION 'Closing initial or organization generation mismatch';
  END IF;
  IF (SELECT count(*) FROM accounting.period WHERE organization_id=org_key)<>jsonb_array_length(b.periods_before)+new_target THEN
    RAISE EXCEPTION 'Closing changed unrelated period set';
  END IF;
  SELECT * INTO p FROM accounting.period WHERE organization_id=org_key AND month=r.month;
  IF p.id IS NULL OR NOT p.closed OR p.generation<>initial_generation+k
     OR p.evidence::jsonb IS DISTINCT FROM r.command::jsonb->'evidence'
     OR r.snapshot::jsonb->'closed_generation' IS DISTINCT FROM to_jsonb(p.generation) THEN
    RAISE EXCEPTION 'Closing target generation or state mismatch';
  END IF;
  FOR original IN SELECT value FROM jsonb_array_elements(b.periods_before) WHERE value->>'month'<>r.month LOOP
    SELECT * INTO p FROM accounting.period WHERE id=(original->>'id')::integer;
    IF original->>'month'<r.month OR k=0 THEN
      IF to_jsonb(p) IS DISTINCT FROM original THEN RAISE EXCEPTION 'Closing changed an unrelated period'; END IF;
    ELSE
      IF to_jsonb(p.closed) IS DISTINCT FROM original->'closed'
         OR p.generation<>(original->>'generation')::bigint+k OR p.evidence::jsonb<>'{}'::jsonb THEN
        RAISE EXCEPTION 'Closing dependent period generation mismatch';
      END IF;
    END IF;
  END LOOP;
  RETURN NULL;
END $$;

ALTER TABLE accounting.financial_receipt_transaction
  ADD CONSTRAINT financial_receipt_one_command_per_root UNIQUE (organization_id,root_transaction);
DROP INDEX accounting.financial_receipt_root_lookup;
DROP TABLE accounting.financial_quarter_close_receipt;
DROP FUNCTION accounting.validate_quarter_close_receipt();
DROP FUNCTION accounting.validate_quarter_close_packet(integer);
DROP FUNCTION accounting.guard_quarter_close_receipt();
