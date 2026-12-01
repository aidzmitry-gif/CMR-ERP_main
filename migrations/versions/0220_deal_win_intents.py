"""Add dormant, durable win intent and per-deal generation storage.

No route uses these tables yet. Receipts without an intent retain 0219 semantics;
the reserved-key branch is usable only by a complete same-root PG terminal package.
"""

import sqlalchemy as sa
from alembic import op

revision = "0220"
down_revision = "0219"
branch_labels = None
depends_on = None


def _require_sqlite_direct_lineage_ddl(bind) -> None:
    """Use only the SQLite direct ADD/DROP form rehearsed with the 0219 FK."""
    raw = bind.exec_driver_sql("SELECT sqlite_version()").scalar_one()
    try:
        version = tuple(int(part) for part in raw.split("."))
    except (AttributeError, TypeError, ValueError) as exc:
        raise RuntimeError("Cannot verify SQLite direct win lineage DDL support") from exc
    if version < (3, 35, 5):
        raise RuntimeError("SQLite 3.35.5 or later is required for win lineage DDL")
    stage = bind.exec_driver_sql("PRAGMA sales.table_info(deal_stage_event)").all()
    identity = [row for row in stage if row[1] == "id"]
    indexes = bind.exec_driver_sql("PRAGMA sales.index_list(deal_stage_event)").all()
    ddl = bind.exec_driver_sql(
        "SELECT sql FROM sales.sqlite_master WHERE type='table' AND name='deal_stage_event'"
    ).scalar_one_or_none()
    if (len(identity) != 1 or identity[0][2].upper() != "INTEGER" or identity[0][5] != 1
            or any(row[3] == "pk" for row in indexes)
            or ddl is None or "WITHOUT ROWID" in ddl.upper()):
        raise RuntimeError("SQLite StageEvent.id must be an INTEGER rowid alias")


def _require_sqlite_outbox_shape(bind, *, with_stamp: bool = False) -> None:
    ddl = bind.exec_driver_sql(
        "SELECT sql FROM main.sqlite_master WHERE type='table' AND name='outbox_event'"
    ).scalar_one_or_none()
    columns = {row[1]: row for row in bind.exec_driver_sql("PRAGMA main.table_info(outbox_event)")}
    required = {"id", "event_type", "version", "payload", "created_at", "processed_at"}
    if with_stamp:
        required.add("born_root_xid")
    indexes = bind.exec_driver_sql("PRAGMA main.index_list(outbox_event)").all()
    if (ddl is None or set(columns) != required or "WITHOUT ROWID" in ddl.upper()
            or columns["id"][2].upper() != "INTEGER" or columns["id"][5] != 1
            or any(row[3] == "pk" for row in indexes)
            or any(row[2] and row[1] != "uq_deal_win_outbox_intent_key" for row in indexes)):
        raise RuntimeError("SQLite outbox identity or unique indexes are incompatible with 0220")


REJECT_SQL = """CREATE FUNCTION sales.reject_deal_win_intent_history() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
  RAISE EXCEPTION 'Win intent history is immutable' USING ERRCODE = '23514';
END $$"""

GENERATION_SQL = """CREATE FUNCTION sales.guard_deal_win_generation() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE old_generation bigint;
BEGIN
  IF TG_OP = 'INSERT' THEN
    IF NEW.win_generation IS NOT NULL THEN
      RAISE EXCEPTION 'Win generation must start NULL' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP = 'DELETE' THEN
    IF OLD.win_generation IS NOT NULL THEN
      RAISE EXCEPTION 'Used win generation cannot be deleted' USING ERRCODE = '23514';
    END IF;
    RETURN OLD;
  END IF;
  IF NEW.win_generation IS NOT DISTINCT FROM OLD.win_generation THEN RETURN NEW; END IF;
  old_generation := COALESCE(OLD.win_generation, 0);
  IF OLD.win_generation = 9223372036854775807 THEN
    RAISE EXCEPTION 'Win generation exhausted' USING ERRCODE = '23514';
  END IF;
  IF NEW.win_generation IS DISTINCT FROM old_generation + 1 OR
     NOT (
       EXISTS (SELECT 1 FROM sales.deal_win_intent i
               WHERE i.deal_id = NEW.id AND i.state = 'pending'
                 AND i.expected_generation = old_generation
                 AND i.reserved_generation = NEW.win_generation)
       OR EXISTS (SELECT 1 FROM sales.deal_win_intent_resolution r
                  JOIN sales.deal_win_intent i ON i.request_key = r.intent_key
                  WHERE i.deal_id = NEW.id AND i.state = 'pending'
                    AND i.reserved_generation = old_generation
                    AND NEW.win_generation = i.reserved_generation + 1)
     ) THEN
    RAISE EXCEPTION 'Win generation requires an inserted intent or resolution'
      USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$"""

ADMISSION_SQL = """CREATE FUNCTION sales.admit_deal_win_intent() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
  UPDATE sales.deal SET win_generation = NEW.expected_generation + 1
  WHERE id = NEW.deal_id AND COALESCE(win_generation, 0) = NEW.expected_generation
    AND funnel = NEW.expected_funnel AND stage = NEW.expected_stage;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'Win intent admission CAS failed' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$"""

RESOLUTION_ADVANCE_SQL = """CREATE FUNCTION sales.advance_deal_win_resolution() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE i sales.deal_win_intent%ROWTYPE; r sales.deal_win_receipt%ROWTYPE;
        e sales.deal_stage_event%ROWTYPE;
BEGIN
  SELECT * INTO i FROM sales.deal_win_intent WHERE request_key = NEW.intent_key;
  IF NEW.action = 'committed' THEN
    SELECT * INTO r FROM sales.deal_win_receipt WHERE request_key = NEW.intent_key;
    SELECT * INTO e FROM sales.deal_stage_event WHERE id = r.stage_event_id;
    UPDATE sales.deal SET win_generation = i.reserved_generation + 1,
      stage = r.to_stage, closed_date = r.closed_date, stage_changed_at = e.changed_at
    WHERE id = i.deal_id AND win_generation = i.reserved_generation
      AND funnel = i.expected_funnel AND stage = i.expected_stage;
  ELSE
    UPDATE sales.deal SET win_generation = i.reserved_generation + 1
    WHERE id = i.deal_id AND win_generation = i.reserved_generation;
  END IF;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'Win resolution generation CAS failed' USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$"""

SINGLE_DEAL_BATCH_SQL = """CREATE FUNCTION sales.reject_multi_deal_win_intent_batch() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
  IF (SELECT count(DISTINCT deal_id) FROM inserted_win_intents) > 1 THEN
    RAISE EXCEPTION 'Multi-deal win intent batch is not supported' USING ERRCODE = '23514';
  END IF;
  RETURN NULL;
END $$"""

INTENT_SQL = """CREATE FUNCTION sales.guard_deal_win_intent() RETURNS trigger
LANGUAGE plpgsql VOLATILE AS $$
DECLARE d sales.deal%ROWTYPE; g bigint; resolution_action text;
BEGIN
  IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'Win intent cannot be deleted'; END IF;
  IF TG_OP = 'INSERT' THEN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
      RAISE EXCEPTION 'Win key admission requires READ COMMITTED' USING ERRCODE = '23514';
    END IF;
    SELECT * INTO d FROM sales.deal WHERE id = NEW.deal_id FOR UPDATE;
    IF d.id IS NULL OR NEW.state <> 'pending' OR NEW.acknowledged
       OR NEW.actor_subject = '' OR NEW.request_key IS DISTINCT FROM (NEW.request_key::uuid)::text
       OR NEW.command_hash !~ '^[0-9a-f]{64}$'
       OR NEW.expected_generation < 0
       OR NEW.reserved_generation IS DISTINCT FROM NEW.expected_generation + 1
       OR ROW(d.funnel, d.stage) IS DISTINCT FROM ROW(NEW.expected_funnel, NEW.expected_stage)
       OR NEW.command::jsonb IS DISTINCT FROM jsonb_build_object(
         'deal_id', NEW.deal_id, 'version', 1, 'request_key', NEW.request_key,
         'expected_funnel', NEW.expected_funnel, 'expected_stage', NEW.expected_stage)
    THEN RAISE EXCEPTION 'Win intent requires a current exact reserved command'; END IF;
    -- A separate SPI command follows the Deal lock. Hash collisions only serialize
    -- additional keys; the subsequent predicate compares the entire stored key.
    PERFORM pg_advisory_xact_lock(1935764590, hashtext(NEW.request_key));
    IF EXISTS (SELECT 1 FROM sales.deal_win_receipt r
               WHERE r.request_key = NEW.request_key) THEN
      RAISE EXCEPTION 'Win key is already bound' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
  END IF;
  IF (to_jsonb(NEW) - 'state' - 'acknowledged') IS DISTINCT FROM
     (to_jsonb(OLD) - 'state' - 'acknowledged') THEN
    RAISE EXCEPTION 'Win intent command is immutable';
  END IF;
  IF NEW.state IS DISTINCT FROM OLD.state THEN
    SELECT action INTO resolution_action FROM sales.deal_win_intent_resolution
      WHERE intent_key = NEW.request_key;
    SELECT win_generation INTO g FROM sales.deal WHERE id = NEW.deal_id;
    IF OLD.state <> 'pending' OR NEW.state NOT IN ('committed', 'cancelled')
       OR NEW.acknowledged IS DISTINCT FROM OLD.acknowledged
       OR resolution_action IS DISTINCT FROM NEW.state
       OR g IS DISTINCT FROM NEW.reserved_generation + 1 THEN
      RAISE EXCEPTION 'Win intent terminal state requires exact resolution and generation';
    END IF;
  ELSIF NEW.acknowledged IS DISTINCT FROM OLD.acknowledged THEN
    IF OLD.acknowledged OR NOT NEW.acknowledged OR NEW.state = 'pending' THEN
      RAISE EXCEPTION 'Only a terminal win intent may be acknowledged once';
    END IF;
  ELSE
    RAISE EXCEPTION 'Win intent update has no permitted change';
  END IF;
  RETURN NEW;
END $$"""


RECEIPT_KEY_SQL = """CREATE FUNCTION sales.guard_deal_win_receipt_key() RETURNS trigger
LANGUAGE plpgsql VOLATILE AS $$
DECLARE own_deal_id integer; i sales.deal_win_intent%ROWTYPE;
        e sales.deal_stage_event%ROWTYPE;
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'Win key admission requires READ COMMITTED' USING ERRCODE = '23514';
  END IF;
  IF NEW.born_root_xid IS NOT NULL THEN
    RAISE EXCEPTION 'Client-supplied win receipt root is forbidden' USING ERRCODE = '23514';
  END IF;
  IF NEW.request_key IS NULL THEN
    RAISE EXCEPTION 'Win key is required' USING ERRCODE = '23514';
  END IF;
  SELECT id INTO own_deal_id FROM sales.deal WHERE id = NEW.deal_id FOR UPDATE;
  IF own_deal_id IS NULL THEN
    RAISE EXCEPTION 'Win key requires a deal' USING ERRCODE = '23514';
  END IF;
  -- The legacy 0219 writer already holds this Deal; raw SQL follows the same order.
  PERFORM pg_advisory_xact_lock(1935764590, hashtext(NEW.request_key));
  SELECT * INTO i FROM sales.deal_win_intent WHERE request_key = NEW.request_key;
  IF i.request_key IS NOT NULL THEN
    SELECT * INTO e FROM sales.deal_stage_event WHERE id = NEW.stage_event_id;
    IF i.state IS DISTINCT FROM 'pending' OR i.deal_id IS DISTINCT FROM NEW.deal_id
       OR i.actor_subject IS DISTINCT FROM NEW.actor_subject
       OR i.command_hash IS DISTINCT FROM NEW.command_hash
       OR i.command::jsonb IS DISTINCT FROM NEW.command::jsonb
       OR ROW(i.expected_funnel, i.expected_stage) IS DISTINCT FROM
          ROW(NEW.from_funnel, NEW.from_stage)
       OR e.id IS NULL OR e.win_intent_key IS DISTINCT FROM i.request_key
       OR e.deal_id IS DISTINCT FROM i.deal_id
       OR e.source_ref IS NOT NULL OR e.from_stage IS DISTINCT FROM i.expected_stage
       OR e.to_stage IS DISTINCT FROM NEW.to_stage
       OR e.born_root_xid IS DISTINCT FROM txid_current() THEN
      RAISE EXCEPTION 'Win receipt requires its own pending exact intent and stage'
        USING ERRCODE = '23514';
    END IF;
    NEW.born_root_xid := txid_current();
  END IF;
  RETURN NEW;
END $$"""


STAGE_EVENT_SQL = """CREATE FUNCTION sales.guard_deal_win_stage_event() RETURNS trigger
LANGUAGE plpgsql VOLATILE AS $$
DECLARE i sales.deal_win_intent%ROWTYPE; own_deal_id integer;
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF OLD.win_intent_key IS NOT NULL THEN
      RAISE EXCEPTION 'Tagged win stage history is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN OLD;
  END IF;
  IF TG_OP = 'UPDATE' THEN
    IF NEW.born_root_xid IS DISTINCT FROM OLD.born_root_xid THEN
      RAISE EXCEPTION 'Win stage root is immutable' USING ERRCODE = '23514';
    END IF;
    IF OLD.win_intent_key IS NOT NULL OR NEW.win_intent_key IS NOT NULL THEN
      RAISE EXCEPTION 'Tagged win stage history is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.born_root_xid IS NOT NULL THEN
    RAISE EXCEPTION 'Client-supplied win stage root is forbidden' USING ERRCODE = '23514';
  END IF;
  IF NEW.win_intent_key IS NULL THEN RETURN NEW; END IF;
  SELECT id INTO own_deal_id FROM sales.deal WHERE id = NEW.deal_id FOR UPDATE;
  IF own_deal_id IS NULL THEN
    RAISE EXCEPTION 'Tagged win stage requires its own deal' USING ERRCODE = '23514';
  END IF;
  SELECT * INTO i FROM sales.deal_win_intent WHERE request_key = NEW.win_intent_key;
  IF NEW.source_ref IS NOT NULL OR i.request_key IS NULL OR i.state <> 'pending'
     OR i.deal_id IS DISTINCT FROM NEW.deal_id
     OR i.expected_stage IS DISTINCT FROM NEW.from_stage THEN
    RAISE EXCEPTION 'Tagged win stage requires its pending exact intent'
      USING ERRCODE = '23514';
  END IF;
  NEW.born_root_xid := txid_current();
  RETURN NEW;
END $$"""


STAGE_EVENT_TRUNCATE_SQL = """CREATE FUNCTION sales.guard_deal_win_stage_truncate() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
  IF EXISTS (SELECT 1 FROM sales.deal_stage_event WHERE win_intent_key IS NOT NULL) THEN
    RAISE EXCEPTION 'Tagged win stage history cannot be truncated' USING ERRCODE = '23514';
  END IF;
  RETURN NULL;
END $$"""


STAGE_DEFINITION_SQL = """CREATE FUNCTION sales.guard_deal_win_stage_definition() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
  -- A committed resolution in this root transaction has already checked the
  -- exact active won definition. Do not let SET CONSTRAINTS IMMEDIATE be
  -- followed by a local change or TRUNCATE before COMMIT.
  IF txid_current_if_assigned() IS NOT NULL AND EXISTS (
    SELECT 1 FROM sales.deal_win_intent_resolution
    WHERE action = 'committed' AND born_root_xid = txid_current_if_assigned()
  ) THEN
    RAISE EXCEPTION 'Committed win stage definition is frozen in this transaction'
      USING ERRCODE = '23514';
  END IF;
  RETURN NULL;
END $$"""

# This is an inactive, append-only envelope guard. It does not establish that a
# win intent, stage, receipt and outbox row belong to one terminal transaction.
OUTBOX_TAG_SQL = """CREATE FUNCTION sales.win_outbox_tagged(document json) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE AS $$ BEGIN
  IF document IS NULL OR json_typeof(document) IS DISTINCT FROM 'object' THEN
    RETURN false;
  END IF;
  RETURN EXISTS (SELECT 1 FROM json_object_keys(document) AS keys(key_name)
                 WHERE key_name = 'win_intent_key');
END $$"""

OUTBOX_ID_SQL = """CREATE FUNCTION sales.win_outbox_positive_id(document json, field_name text)
RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE raw text;
BEGIN
  IF json_typeof(document->field_name) IS DISTINCT FROM 'number' THEN RETURN false; END IF;
  raw := document->>field_name;
  IF raw !~ '^[1-9][0-9]{0,9}$' THEN RETURN false; END IF;
  RETURN raw::bigint <= 2147483647;
END $$"""

OUTBOX_GUARD_SQL = """CREATE FUNCTION sales.guard_deal_win_outbox() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE old_tagged boolean := false; new_tagged boolean := false;
        key_text text; hash_text text;
BEGIN
  IF TG_OP <> 'INSERT' THEN old_tagged := sales.win_outbox_tagged(OLD.payload); END IF;
  IF TG_OP <> 'DELETE' THEN new_tagged := sales.win_outbox_tagged(NEW.payload); END IF;
  IF TG_OP = 'DELETE' THEN
    IF old_tagged THEN RAISE EXCEPTION 'Tagged win outbox is immutable' USING ERRCODE='23514'; END IF;
    RETURN OLD;
  END IF;
  IF TG_OP = 'UPDATE' AND NEW.born_root_xid IS DISTINCT FROM OLD.born_root_xid THEN
    RAISE EXCEPTION 'Win outbox root is immutable' USING ERRCODE='23514';
  END IF;
  IF TG_OP = 'UPDATE' AND (old_tagged OR new_tagged) THEN
    IF NOT old_tagged OR NOT new_tagged OR
       NEW.id IS DISTINCT FROM OLD.id OR NEW.event_type IS DISTINCT FROM OLD.event_type OR
       NEW.version IS DISTINCT FROM OLD.version OR NEW.payload::text IS DISTINCT FROM OLD.payload::text OR
       NEW.created_at IS DISTINCT FROM OLD.created_at OR
       (OLD.processed_at IS NOT NULL AND NEW.processed_at IS DISTINCT FROM OLD.processed_at) THEN
      RAISE EXCEPTION 'Tagged win outbox is immutable' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
  END IF;
  IF TG_OP = 'INSERT' AND NEW.born_root_xid IS NOT NULL THEN
    RAISE EXCEPTION 'Client-supplied win outbox root is forbidden' USING ERRCODE='23514';
  END IF;
  IF NOT new_tagged THEN RETURN NEW; END IF;
  key_text := NEW.payload->>'win_intent_key';
  hash_text := NEW.payload->>'command_hash';
  IF NEW.event_type IS DISTINCT FROM 'sales.deal.won' OR NEW.version IS DISTINCT FROM 1 OR
     json_typeof(NEW.payload->'win_intent_key') IS DISTINCT FROM 'string' OR
     key_text !~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' OR
     json_typeof(NEW.payload->'command_hash') IS DISTINCT FROM 'string' OR
     hash_text !~ '^[0-9a-f]{64}$' OR
     NOT sales.win_outbox_positive_id(NEW.payload, 'deal_id') OR
     NOT sales.win_outbox_positive_id(NEW.payload, 'stage_event_id') OR
     EXISTS (SELECT 1 FROM json_object_keys(NEW.payload) AS keys(key_name)
             GROUP BY key_name HAVING count(*) > 1) THEN
    RAISE EXCEPTION 'Invalid tagged win outbox envelope' USING ERRCODE='23514';
  END IF;
  NEW.born_root_xid := txid_current();
  RETURN NEW;
END $$"""

OUTBOX_TRUNCATE_SQL = """CREATE FUNCTION sales.guard_deal_win_outbox_truncate() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'Win outbox truncate requires READ COMMITTED' USING ERRCODE='23514';
  END IF;
  IF EXISTS (SELECT 1 FROM public.outbox_event WHERE sales.win_outbox_tagged(payload)) THEN
    RAISE EXCEPTION 'Tagged win outbox cannot be truncated' USING ERRCODE='23514';
  END IF;
  RETURN NULL;
END $$"""

PG_OUTBOX_INDEX = "CREATE UNIQUE INDEX uq_deal_win_outbox_intent_key ON public.outbox_event " \
                  "((payload->>'win_intent_key')) WHERE sales.win_outbox_tagged(payload)"

PG_OUTBOX_TRIGGERS = (
    "CREATE TRIGGER guard_deal_win_outbox BEFORE INSERT OR UPDATE OR DELETE "
    "ON public.outbox_event FOR EACH ROW EXECUTE FUNCTION sales.guard_deal_win_outbox()",
    "CREATE TRIGGER no_truncate_tagged_win_outbox BEFORE TRUNCATE "
    "ON public.outbox_event FOR EACH STATEMENT "
    "EXECUTE FUNCTION sales.guard_deal_win_outbox_truncate()",
    "CREATE CONSTRAINT TRIGGER check_deal_win_outbox_terminal AFTER INSERT "
    "ON public.outbox_event DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
    "EXECUTE FUNCTION sales.check_deal_win_intent_terminal()",
)

RESOLUTION_SQL = """CREATE FUNCTION sales.guard_deal_win_intent_resolution() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE i sales.deal_win_intent%ROWTYPE; r sales.deal_win_receipt%ROWTYPE;
        e sales.deal_stage_event%ROWTYPE; d sales.deal%ROWTYPE;
        o public.outbox_event%ROWTYPE; target_deal_id integer; won_count integer;
BEGIN
  IF TG_OP <> 'INSERT' THEN
    RAISE EXCEPTION 'Win resolution is immutable' USING ERRCODE = '23514';
  END IF;
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'Win resolution requires READ COMMITTED' USING ERRCODE = '23514';
  END IF;
  IF NEW.born_root_xid IS NOT NULL THEN
    RAISE EXCEPTION 'Client-supplied win resolution root is forbidden' USING ERRCODE = '23514';
  END IF;
  SELECT deal_id INTO target_deal_id FROM sales.deal_win_intent WHERE request_key = NEW.intent_key;
  SELECT * INTO d FROM sales.deal WHERE id = target_deal_id FOR UPDATE;
  SELECT * INTO i FROM sales.deal_win_intent WHERE request_key = NEW.intent_key FOR UPDATE;
  SELECT * INTO r FROM sales.deal_win_receipt WHERE request_key = NEW.intent_key;
  IF i.request_key IS NULL OR i.state <> 'pending' OR NEW.action NOT IN ('committed', 'cancelled')
     OR NEW.actor_subject IS DISTINCT FROM i.actor_subject
     OR NEW.command_hash IS DISTINCT FROM i.command_hash
     OR d.win_generation IS DISTINCT FROM i.reserved_generation THEN
    RAISE EXCEPTION 'Win resolution does not match its reserved intent'
      USING ERRCODE = '23514';
  END IF;
  IF NEW.action = 'cancelled' THEN
    IF NEW.win_receipt_key IS NOT NULL OR r.request_key IS NOT NULL THEN
      RAISE EXCEPTION 'Cancelled intent cannot bind a win receipt' USING ERRCODE = '23514';
    END IF;
  ELSE
    -- 0130 uses this advisory lock for Stage semantic edits. Take it after
    -- the own Deal lock and before a non-waiting table lock to avoid inversion.
    PERFORM pg_advisory_xact_lock(1935764588, 1);
    LOCK TABLE sales.stage IN SHARE MODE NOWAIT;
    SELECT * INTO e FROM sales.deal_stage_event WHERE id = r.stage_event_id;
    SELECT count(*) INTO won_count FROM sales.stage
      WHERE funnel = i.expected_funnel AND kind = 'won' AND is_active;
    SELECT * INTO o FROM public.outbox_event
      WHERE sales.win_outbox_tagged(payload)
        AND payload->>'win_intent_key' = i.request_key;
    IF ROW(d.funnel,d.stage) IS DISTINCT FROM ROW(i.expected_funnel,i.expected_stage)
       OR NEW.win_receipt_key IS DISTINCT FROM i.request_key OR r.request_key IS NULL
       OR r.deal_id IS DISTINCT FROM i.deal_id
       OR r.actor_subject IS DISTINCT FROM i.actor_subject
       OR r.command_hash IS DISTINCT FROM i.command_hash
       OR r.command::jsonb IS DISTINCT FROM i.command::jsonb
       OR ROW(r.from_funnel, r.from_stage) IS DISTINCT FROM
          ROW(i.expected_funnel, i.expected_stage)
       OR r.born_root_xid IS DISTINCT FROM txid_current()
       OR e.id IS NULL OR e.deal_id IS DISTINCT FROM i.deal_id
       OR e.win_intent_key IS DISTINCT FROM i.request_key
       OR e.born_root_xid IS DISTINCT FROM txid_current()
       OR e.from_stage IS DISTINCT FROM i.expected_stage
       OR e.to_stage IS DISTINCT FROM r.to_stage
       OR i.expected_stage IS NOT DISTINCT FROM r.to_stage
       OR NOT EXISTS (SELECT 1 FROM sales.stage s
                      WHERE s.funnel = i.expected_funnel
                        AND s.code = i.expected_stage AND s.is_active)
       OR won_count <> 1 OR NOT EXISTS (
         SELECT 1 FROM sales.stage s WHERE s.funnel = i.expected_funnel
           AND s.code = r.to_stage AND s.kind = 'won' AND s.is_active)
       OR to_char(to_date(r.closed_date, 'DD.MM.YYYY'), 'DD.MM.YYYY') IS DISTINCT FROM r.closed_date
       OR o.id IS NULL OR o.event_type IS DISTINCT FROM 'sales.deal.won'
       OR o.version IS DISTINCT FROM 1 OR o.born_root_xid IS DISTINCT FROM txid_current()
       OR o.payload->>'deal_id' IS DISTINCT FROM i.deal_id::text
       OR o.payload->>'stage_event_id' IS DISTINCT FROM e.id::text
       OR o.payload->>'command_hash' IS DISTINCT FROM i.command_hash
       OR o.payload->>'entity_ref' IS DISTINCT FROM 'deal:' || i.deal_id::text
       OR o.payload->>'number' IS DISTINCT FROM d.number
       OR o.payload->>'owner' IS DISTINCT FROM d.owner
       OR json_typeof(o.payload->'amount') IS DISTINCT FROM 'number'
       OR (o.payload->>'amount')::numeric IS DISTINCT FROM d.amount THEN
      RAISE EXCEPTION 'Committed intent requires exact stage, receipt and outbox'
        USING ERRCODE = '23514';
    END IF;
  END IF;
  NEW.born_root_xid := txid_current();
  RETURN NEW;
END $$"""

DEAL_TERMINAL_SQL = """CREATE FUNCTION sales.guard_deal_win_terminal_change() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE i sales.deal_win_intent%ROWTYPE; r sales.deal_win_receipt%ROWTYPE;
        e sales.deal_stage_event%ROWTYPE;
BEGIN
  IF txid_current_if_assigned() IS NULL THEN
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
  END IF;
  SELECT p.* INTO i FROM sales.deal_win_intent p
    JOIN sales.deal_win_intent_resolution q ON q.intent_key = p.request_key
    WHERE p.deal_id = OLD.id AND q.action = 'committed'
      AND q.born_root_xid = txid_current_if_assigned()
    ORDER BY p.reserved_generation DESC LIMIT 1;
  IF i.request_key IS NULL THEN
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
  END IF;
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'Committed win Deal cannot be deleted in this transaction'
      USING ERRCODE = '23514';
  END IF;
  IF to_jsonb(NEW) IS NOT DISTINCT FROM to_jsonb(OLD) THEN RETURN NEW; END IF;
  SELECT * INTO r FROM sales.deal_win_receipt WHERE request_key = i.request_key;
  SELECT * INTO e FROM sales.deal_stage_event WHERE id = r.stage_event_id;
  IF OLD.win_generation IS DISTINCT FROM i.reserved_generation
     OR NEW.win_generation IS DISTINCT FROM i.reserved_generation + 1
     OR ROW(OLD.funnel,OLD.stage) IS DISTINCT FROM ROW(i.expected_funnel,i.expected_stage)
     OR NEW.funnel IS DISTINCT FROM OLD.funnel
     OR NEW.stage IS DISTINCT FROM r.to_stage
     OR NEW.closed_date IS DISTINCT FROM r.closed_date
     OR NEW.stage_changed_at IS DISTINCT FROM e.changed_at
     OR (to_jsonb(NEW) - 'win_generation' - 'stage' - 'closed_date' - 'stage_changed_at')
        IS DISTINCT FROM
        (to_jsonb(OLD) - 'win_generation' - 'stage' - 'closed_date' - 'stage_changed_at') THEN
    RAISE EXCEPTION 'Committed win Deal cannot change in this transaction'
      USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$"""


TERMINAL_SQL = """CREATE FUNCTION sales.check_deal_win_intent_terminal() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE key_text text; root bigint; i sales.deal_win_intent%ROWTYPE;
        q sales.deal_win_intent_resolution%ROWTYPE;
        r sales.deal_win_receipt%ROWTYPE; e sales.deal_stage_event%ROWTYPE;
        o public.outbox_event%ROWTYPE; d sales.deal%ROWTYPE;
BEGIN
  IF TG_TABLE_NAME = 'deal_stage_event' THEN
    key_text := NEW.win_intent_key; root := NEW.born_root_xid;
  ELSIF TG_TABLE_NAME = 'deal_win_receipt' THEN
    key_text := CASE WHEN NEW.born_root_xid IS NULL THEN NULL ELSE NEW.request_key END;
    root := NEW.born_root_xid;
  ELSIF TG_TABLE_NAME = 'outbox_event' THEN
    key_text := CASE WHEN sales.win_outbox_tagged(NEW.payload)
      THEN NEW.payload->>'win_intent_key' ELSE NULL END;
    root := NEW.born_root_xid;
  ELSE
    key_text := NEW.intent_key; root := NEW.born_root_xid;
  END IF;
  IF key_text IS NULL THEN RETURN NEW; END IF;
  SELECT * INTO i FROM sales.deal_win_intent WHERE request_key = key_text;
  SELECT * INTO q FROM sales.deal_win_intent_resolution WHERE intent_key = key_text;
  SELECT * INTO d FROM sales.deal WHERE id = i.deal_id;
  IF i.request_key IS NULL OR q.intent_key IS NULL OR root IS DISTINCT FROM txid_current()
     OR q.born_root_xid IS DISTINCT FROM txid_current()
     OR q.actor_subject IS DISTINCT FROM i.actor_subject
     OR q.command_hash IS DISTINCT FROM i.command_hash
     OR i.state IS DISTINCT FROM q.action
     OR d.win_generation IS NULL OR d.win_generation < i.reserved_generation + 1 THEN
    RAISE EXCEPTION 'Win terminal package is incomplete' USING ERRCODE = '23514';
  END IF;
  IF q.action = 'cancelled' THEN
    IF q.win_receipt_key IS NOT NULL OR EXISTS (
      SELECT 1 FROM sales.deal_stage_event WHERE win_intent_key = key_text)
      OR EXISTS (SELECT 1 FROM sales.deal_win_receipt WHERE request_key = key_text)
      OR EXISTS (SELECT 1 FROM public.outbox_event
                 WHERE sales.win_outbox_tagged(payload)
                   AND payload->>'win_intent_key' = key_text) THEN
      RAISE EXCEPTION 'Cancelled win cannot retain terminal artifacts' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
  END IF;
  SELECT * INTO r FROM sales.deal_win_receipt WHERE request_key = key_text;
  SELECT * INTO e FROM sales.deal_stage_event WHERE win_intent_key = key_text;
  SELECT * INTO o FROM public.outbox_event
    WHERE sales.win_outbox_tagged(payload) AND payload->>'win_intent_key' = key_text;
  IF q.action IS DISTINCT FROM 'committed' OR q.win_receipt_key IS DISTINCT FROM key_text
     OR r.request_key IS NULL OR r.born_root_xid IS DISTINCT FROM root
     OR r.deal_id IS DISTINCT FROM i.deal_id
     OR r.actor_subject IS DISTINCT FROM i.actor_subject
     OR r.command_hash IS DISTINCT FROM i.command_hash
     OR r.command::jsonb IS DISTINCT FROM i.command::jsonb
     OR ROW(r.from_funnel,r.from_stage) IS DISTINCT FROM
        ROW(i.expected_funnel,i.expected_stage)
     OR e.id IS NULL OR e.born_root_xid IS DISTINCT FROM root
     OR e.id IS DISTINCT FROM r.stage_event_id OR e.deal_id IS DISTINCT FROM i.deal_id
     OR e.source_ref IS NOT NULL OR e.from_stage IS DISTINCT FROM i.expected_stage
     OR e.to_stage IS DISTINCT FROM r.to_stage
     OR i.expected_stage IS NOT DISTINCT FROM r.to_stage
     OR o.id IS NULL OR o.born_root_xid IS DISTINCT FROM root
     OR o.event_type IS DISTINCT FROM 'sales.deal.won' OR o.version IS DISTINCT FROM 1
     OR o.payload->>'deal_id' IS DISTINCT FROM i.deal_id::text
     OR o.payload->>'stage_event_id' IS DISTINCT FROM e.id::text
     OR o.payload->>'command_hash' IS DISTINCT FROM i.command_hash
     OR o.payload->>'entity_ref' IS DISTINCT FROM 'deal:' || i.deal_id::text
     OR o.payload->>'number' IS DISTINCT FROM d.number
     OR o.payload->>'owner' IS DISTINCT FROM d.owner
     OR json_typeof(o.payload->'amount') IS DISTINCT FROM 'number'
     OR (o.payload->>'amount')::numeric IS DISTINCT FROM d.amount
     OR d.win_generation IS DISTINCT FROM i.reserved_generation + 1
     OR ROW(d.funnel,d.stage,d.closed_date,d.stage_changed_at) IS DISTINCT FROM
        ROW(i.expected_funnel,r.to_stage,r.closed_date,e.changed_at)
     OR (SELECT count(*) FROM sales.stage s WHERE s.funnel = i.expected_funnel
           AND s.kind = 'won' AND s.is_active) <> 1
     OR NOT EXISTS (SELECT 1 FROM sales.stage s WHERE s.funnel = i.expected_funnel
                    AND s.code = i.expected_stage AND s.is_active)
     OR NOT EXISTS (SELECT 1 FROM sales.stage s WHERE s.funnel = i.expected_funnel
                    AND s.code = r.to_stage AND s.kind = 'won' AND s.is_active) THEN
    RAISE EXCEPTION 'Committed win requires exact same-root terminal package'
      USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END $$"""

TRIGGERS = (
    "CREATE TRIGGER guard_deal_win_generation BEFORE INSERT OR UPDATE OF win_generation OR DELETE "
    "ON sales.deal FOR EACH ROW EXECUTE FUNCTION sales.guard_deal_win_generation()",
    "CREATE TRIGGER guard_deal_win_terminal_change BEFORE UPDATE OR DELETE "
    "ON sales.deal FOR EACH ROW EXECUTE FUNCTION sales.guard_deal_win_terminal_change()",
    "CREATE TRIGGER guard_deal_win_intent BEFORE INSERT OR UPDATE OR DELETE "
    "ON sales.deal_win_intent FOR EACH ROW EXECUTE FUNCTION sales.guard_deal_win_intent()",
    "CREATE TRIGGER guard_deal_win_receipt_key BEFORE INSERT "
    "ON sales.deal_win_receipt FOR EACH ROW EXECUTE FUNCTION sales.guard_deal_win_receipt_key()",
    "CREATE TRIGGER guard_deal_win_stage_event BEFORE INSERT OR UPDATE OR DELETE "
    "ON sales.deal_stage_event FOR EACH ROW EXECUTE FUNCTION sales.guard_deal_win_stage_event()",
    "CREATE TRIGGER no_truncate_tagged_win_stage BEFORE TRUNCATE "
    "ON sales.deal_stage_event FOR EACH STATEMENT "
    "EXECUTE FUNCTION sales.guard_deal_win_stage_truncate()",
    "CREATE TRIGGER guard_deal_win_stage_definition BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE "
    "ON sales.stage FOR EACH STATEMENT "
    "EXECUTE FUNCTION sales.guard_deal_win_stage_definition()",
    "CREATE CONSTRAINT TRIGGER check_deal_win_stage_terminal AFTER INSERT "
    "ON sales.deal_stage_event DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
    "EXECUTE FUNCTION sales.check_deal_win_intent_terminal()",
    "CREATE CONSTRAINT TRIGGER check_deal_win_receipt_terminal AFTER INSERT "
    "ON sales.deal_win_receipt DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
    "EXECUTE FUNCTION sales.check_deal_win_intent_terminal()",
    "CREATE TRIGGER admit_deal_win_intent AFTER INSERT "
    "ON sales.deal_win_intent FOR EACH ROW EXECUTE FUNCTION sales.admit_deal_win_intent()",
    "CREATE TRIGGER reject_multi_deal_win_intent_batch AFTER INSERT "
    "ON sales.deal_win_intent REFERENCING NEW TABLE AS inserted_win_intents "
    "FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_multi_deal_win_intent_batch()",
    "CREATE TRIGGER no_truncate_deal_win_intent BEFORE TRUNCATE "
    "ON sales.deal_win_intent FOR EACH STATEMENT EXECUTE FUNCTION sales.reject_deal_win_intent_history()",
    "CREATE TRIGGER guard_deal_win_intent_resolution BEFORE INSERT OR UPDATE OR DELETE "
    "ON sales.deal_win_intent_resolution FOR EACH ROW "
    "EXECUTE FUNCTION sales.guard_deal_win_intent_resolution()",
    "CREATE TRIGGER advance_deal_win_resolution AFTER INSERT "
    "ON sales.deal_win_intent_resolution FOR EACH ROW "
    "EXECUTE FUNCTION sales.advance_deal_win_resolution()",
    "CREATE TRIGGER no_truncate_deal_win_intent_resolution BEFORE TRUNCATE "
    "ON sales.deal_win_intent_resolution FOR EACH STATEMENT "
    "EXECUTE FUNCTION sales.reject_deal_win_intent_history()",
    "CREATE CONSTRAINT TRIGGER check_deal_win_intent_terminal AFTER INSERT "
    "ON sales.deal_win_intent_resolution DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
    "EXECUTE FUNCTION sales.check_deal_win_intent_terminal()",
)


SQLITE_TRIGGERS = (
    "CREATE TRIGGER sales.guard_deal_win_stage_off_insert BEFORE INSERT ON deal_stage_event "
    "WHEN (SELECT recursive_triggers FROM pragma_recursive_triggers) = 0 AND "
    "(NEW.win_intent_key IS NOT NULL OR EXISTS (SELECT 1 FROM deal_stage_event e "
    "WHERE e.win_intent_key IS NOT NULL AND "
    "(e.id = NEW.id OR (NEW.source_ref IS NOT NULL AND e.source_ref = NEW.source_ref) "
    "OR (NEW.win_intent_key IS NOT NULL AND e.win_intent_key = NEW.win_intent_key)))) "
    "BEGIN SELECT RAISE(ABORT, 'Recursive triggers required for tagged stage conflict'); END",
    "CREATE TRIGGER sales.guard_deal_win_stage_off_update BEFORE UPDATE ON deal_stage_event "
    "WHEN (SELECT recursive_triggers FROM pragma_recursive_triggers) = 0 AND "
    "EXISTS (SELECT 1 FROM deal_stage_event e WHERE e.rowid != OLD.rowid "
    "AND e.win_intent_key IS NOT NULL AND "
    "(e.id = NEW.id OR (NEW.source_ref IS NOT NULL AND e.source_ref = NEW.source_ref) "
    "OR (NEW.win_intent_key IS NOT NULL AND e.win_intent_key = NEW.win_intent_key))) "
    "BEGIN SELECT RAISE(ABORT, 'Recursive triggers required for tagged stage conflict'); END",
    "CREATE TRIGGER sales.guard_deal_win_stage_insert BEFORE INSERT ON deal_stage_event "
    "WHEN NEW.win_intent_key IS NOT NULL BEGIN "
    "SELECT RAISE(ABORT, 'Tagged win stage requires its pending exact intent') WHERE "
    "NEW.source_ref IS NOT NULL OR NOT EXISTS (SELECT 1 FROM deal_win_intent i "
    "WHERE i.request_key = NEW.win_intent_key AND i.state = 'pending' "
    "AND i.deal_id = NEW.deal_id AND i.expected_stage IS NEW.from_stage); END",
    "CREATE TRIGGER sales.guard_deal_win_stage_update BEFORE UPDATE ON deal_stage_event "
    "WHEN OLD.win_intent_key IS NOT NULL OR NEW.win_intent_key IS NOT NULL BEGIN "
    "SELECT RAISE(ABORT, 'Tagged win stage history is immutable'); END",
    "CREATE TRIGGER sales.guard_deal_win_stage_delete BEFORE DELETE ON deal_stage_event "
    "WHEN OLD.win_intent_key IS NOT NULL BEGIN "
    "SELECT RAISE(ABORT, 'Tagged win stage history is immutable'); END",
    "CREATE TRIGGER sales.guard_deal_win_stage_root_insert BEFORE INSERT ON deal_stage_event "
    "WHEN NEW.born_root_xid IS NOT NULL BEGIN "
    "SELECT RAISE(ABORT, 'Client-supplied win stage root is forbidden'); END",
    "CREATE TRIGGER sales.guard_deal_win_stage_root_update "
    "BEFORE UPDATE OF born_root_xid ON deal_stage_event "
    "WHEN NEW.born_root_xid IS NOT OLD.born_root_xid BEGIN "
    "SELECT RAISE(ABORT, 'Win stage root is immutable'); END",
    "CREATE TRIGGER sales.guard_deal_win_receipt_root_insert BEFORE INSERT ON deal_win_receipt "
    "WHEN NEW.born_root_xid IS NOT NULL BEGIN "
    "SELECT RAISE(ABORT, 'Client-supplied win receipt root is forbidden'); END",
    "CREATE TRIGGER sales.guard_deal_win_receipt_root_update "
    "BEFORE UPDATE OF born_root_xid ON deal_win_receipt "
    "WHEN NEW.born_root_xid IS NOT OLD.born_root_xid BEGIN "
    "SELECT RAISE(ABORT, 'Win receipt root is immutable'); END",
    "CREATE TRIGGER sales.guard_deal_win_off_insert BEFORE INSERT ON deal "
    "WHEN (SELECT recursive_triggers FROM pragma_recursive_triggers) = 0 "
    "AND EXISTS (SELECT 1 FROM deal d WHERE d.win_generation IS NOT NULL "
    "AND (d.id = NEW.id OR d.number = NEW.number)) BEGIN "
    "SELECT RAISE(ABORT, 'Recursive triggers required for used Deal conflict'); END",
    "CREATE TRIGGER sales.guard_deal_win_identity_update BEFORE UPDATE ON deal "
    "WHEN OLD.win_generation IS NOT NULL AND NEW.id IS NOT OLD.id BEGIN "
    "SELECT RAISE(ABORT, 'Activated Deal identity is immutable'); END",
    "CREATE TRIGGER sales.guard_deal_win_off_update BEFORE UPDATE ON deal "
    "WHEN (SELECT recursive_triggers FROM pragma_recursive_triggers) = 0 "
    "AND EXISTS (SELECT 1 FROM deal d WHERE d.id != OLD.id AND d.win_generation IS NOT NULL "
    "AND (d.id = NEW.id OR d.number = NEW.number)) BEGIN "
    "SELECT RAISE(ABORT, 'Recursive triggers required for used Deal conflict'); END",
    "CREATE TRIGGER sales.guard_deal_win_generation_insert BEFORE INSERT ON deal "
    "WHEN NEW.win_generation IS NOT NULL BEGIN "
    "SELECT RAISE(ABORT, 'Win generation must start NULL'); END",
    "CREATE TRIGGER sales.guard_deal_win_generation_update BEFORE UPDATE OF win_generation ON deal "
    "WHEN NEW.win_generation IS NOT OLD.win_generation BEGIN "
    "SELECT RAISE(ABORT, 'Win generation requires an inserted intent or resolution') "
    "WHERE NEW.win_generation IS NULL OR NEW.win_generation != COALESCE(OLD.win_generation, 0) + 1 "
    "OR NOT (EXISTS (SELECT 1 FROM deal_win_intent i WHERE i.deal_id = NEW.id "
    "AND i.state = 'pending' AND i.expected_generation = COALESCE(OLD.win_generation, 0) "
    "AND i.reserved_generation = NEW.win_generation) "
    "OR EXISTS (SELECT 1 FROM deal_win_intent_resolution r "
    "JOIN deal_win_intent i ON i.request_key = r.intent_key WHERE i.deal_id = NEW.id "
    "AND i.state = 'pending' AND i.reserved_generation = OLD.win_generation "
    "AND NEW.win_generation = i.reserved_generation + 1)); END",
    "CREATE TRIGGER sales.guard_deal_win_generation_delete BEFORE DELETE ON deal "
    "WHEN OLD.win_generation IS NOT NULL BEGIN "
    "SELECT RAISE(ABORT, 'Used win generation cannot be deleted'); END",
    "CREATE TRIGGER sales.admit_deal_win_intent AFTER INSERT ON deal_win_intent BEGIN "
    "UPDATE deal SET win_generation = NEW.expected_generation + 1 "
    "WHERE id = NEW.deal_id AND COALESCE(win_generation, 0) = NEW.expected_generation "
    "AND funnel = NEW.expected_funnel AND stage = NEW.expected_stage; "
    "SELECT RAISE(ABORT, 'Win intent admission CAS failed') WHERE changes() != 1; END",
    "CREATE TRIGGER sales.guard_deal_win_intent_off_insert BEFORE INSERT ON deal_win_intent "
    "WHEN (SELECT recursive_triggers FROM pragma_recursive_triggers) = 0 BEGIN "
    "SELECT RAISE(ABORT, 'Recursive triggers required for win intent'); END",
    "CREATE TRIGGER sales.guard_deal_win_intent_off_update BEFORE UPDATE ON deal_win_intent "
    "WHEN (SELECT recursive_triggers FROM pragma_recursive_triggers) = 0 BEGIN "
    "SELECT RAISE(ABORT, 'Recursive triggers required for win intent'); END",
    "CREATE TRIGGER sales.guard_deal_win_intent_update BEFORE UPDATE ON deal_win_intent BEGIN "
    "SELECT RAISE(ABORT, 'Win intent command is immutable') WHERE "
    "NEW.rowid IS NOT OLD.rowid OR NEW.request_key IS NOT OLD.request_key "
    "OR NEW.deal_id IS NOT OLD.deal_id "
    "OR NEW.actor_subject IS NOT OLD.actor_subject OR NEW.command IS NOT OLD.command "
    "OR NEW.command_hash IS NOT OLD.command_hash "
    "OR NEW.expected_funnel IS NOT OLD.expected_funnel "
    "OR NEW.expected_stage IS NOT OLD.expected_stage "
    "OR NEW.expected_generation IS NOT OLD.expected_generation "
    "OR NEW.reserved_generation IS NOT OLD.reserved_generation "
    "OR NEW.created_at IS NOT OLD.created_at OR NOT ("
    "(OLD.state = 'pending' AND NEW.state IN ('committed', 'cancelled') "
    "AND NEW.acknowledged IS OLD.acknowledged "
    "AND EXISTS (SELECT 1 FROM deal_win_intent_resolution r "
    "WHERE r.intent_key = OLD.request_key AND r.action = NEW.state) "
    "AND (SELECT win_generation FROM deal WHERE id = OLD.deal_id) >= OLD.reserved_generation + 1) "
    "OR (NEW.state IS OLD.state AND OLD.state IN ('committed', 'cancelled') "
    "AND OLD.acknowledged = 0 AND NEW.acknowledged = 1)); END",
    "CREATE TRIGGER sales.guard_deal_win_intent_delete BEFORE DELETE ON deal_win_intent BEGIN "
    "SELECT RAISE(ABORT, 'Win intent cannot be deleted'); END",
    "CREATE TRIGGER sales.guard_deal_win_resolution_off_insert "
    "BEFORE INSERT ON deal_win_intent_resolution "
    "WHEN (SELECT recursive_triggers FROM pragma_recursive_triggers) = 0 BEGIN "
    "SELECT RAISE(ABORT, 'Recursive triggers required for win resolution'); END",
    "CREATE TRIGGER sales.guard_deal_win_resolution_root_insert "
    "BEFORE INSERT ON deal_win_intent_resolution "
    "WHEN NEW.born_root_xid IS NOT NULL BEGIN "
    "SELECT RAISE(ABORT, 'Client-supplied win resolution root is forbidden'); END",
    "CREATE TRIGGER sales.guard_deal_win_resolution_update "
    "BEFORE UPDATE ON deal_win_intent_resolution BEGIN "
    "SELECT RAISE(ABORT, 'Win resolution is immutable'); END",
    "CREATE TRIGGER sales.guard_deal_win_resolution_delete "
    "BEFORE DELETE ON deal_win_intent_resolution BEGIN "
    "SELECT RAISE(ABORT, 'Win resolution is immutable'); END",
    "CREATE TRIGGER sales.advance_deal_win_resolution AFTER INSERT ON deal_win_intent_resolution BEGIN "
    "UPDATE deal SET win_generation = (SELECT reserved_generation + 1 FROM deal_win_intent "
    "WHERE request_key = NEW.intent_key) WHERE id = (SELECT deal_id FROM deal_win_intent "
    "WHERE request_key = NEW.intent_key) AND win_generation = (SELECT reserved_generation "
    "FROM deal_win_intent WHERE request_key = NEW.intent_key); "
    "SELECT RAISE(ABORT, 'Win resolution generation CAS failed') WHERE changes() != 1; END",
)

# The outbox lives in SQLite main, including when sales is attached for Alembic.
# Keep this index expression and the trigger's reserved-key classification equal.
SQLITE_OUTBOX_TAG = (
    "EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid({row}.payload) "
    "THEN {row}.payload ELSE '{{}}' END) WHERE key = 'win_intent_key')"
)
SQLITE_OUTBOX_KEY = (
    "json_extract(CASE WHEN json_valid({row}.payload) THEN {row}.payload "
    "ELSE '{{}}' END, '$.win_intent_key')"
)
SQLITE_OUTBOX_INDEX = (
    "CREATE UNIQUE INDEX main.uq_deal_win_outbox_intent_key ON outbox_event "
    "(json_extract(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, "
    "'$.win_intent_key')) WHERE "
    "json_type(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, "
    "'$.win_intent_key') IS NOT NULL"
)
_new_tag = SQLITE_OUTBOX_TAG.format(row="NEW")
_old_tag = SQLITE_OUTBOX_TAG.format(row="OLD")
_existing_tag = SQLITE_OUTBOX_TAG.format(row="e")
_new_key = SQLITE_OUTBOX_KEY.format(row="NEW")
_existing_key = SQLITE_OUTBOX_KEY.format(row="e")
_json_new = "CASE WHEN json_valid(NEW.payload) THEN NEW.payload ELSE '{}' END"
_key_shape = (
    f"json_type({_json_new}, '$.win_intent_key') IS NOT 'text' OR "
    f"length({_new_key}) != 36 OR "
    f"substr({_new_key}, 9, 1) != '-' OR substr({_new_key}, 14, 1) != '-' OR "
    f"substr({_new_key}, 19, 1) != '-' OR substr({_new_key}, 24, 1) != '-' OR "
    f"length(replace({_new_key}, '-', '')) != 32 OR "
    f"instr(CAST({_new_key} AS BLOB), x'00') > 0 OR "
    f"replace({_new_key}, '-', '') GLOB '*[^0-9a-f]*'"
)
_hash = f"json_extract({_json_new}, '$.command_hash')"
_hash_shape = (
    f"json_type({_json_new}, '$.command_hash') IS NOT 'text' OR "
    f"length({_hash}) != 64 OR instr(CAST({_hash} AS BLOB), x'00') > 0 OR "
    f"{_hash} GLOB '*[^0-9a-f]*'"
)
_id_shape = " OR ".join(
    f"(json_type({_json_new}, '$.{field}') IS NOT 'integer' OR "
    f"json_extract({_json_new}, '$.{field}') NOT BETWEEN 1 AND 2147483647)"
    for field in ("deal_id", "stage_event_id")
)
SQLITE_OUTBOX_TRIGGERS = (
    "CREATE TRIGGER main.guard_deal_win_outbox_insert BEFORE INSERT ON outbox_event BEGIN "
    "SELECT RAISE(ABORT, 'Client-supplied win outbox root is forbidden') "
    "WHERE NEW.born_root_xid IS NOT NULL; "
    "SELECT RAISE(ABORT, 'Invalid win outbox JSON') WHERE NOT json_valid(NEW.payload); "
    f"SELECT RAISE(ABORT, 'Invalid tagged win outbox envelope') WHERE {_new_tag} AND "
    f"(NEW.event_type IS NOT 'sales.deal.won' OR NEW.version IS NOT 1 OR {_key_shape} OR "
    f"{_hash_shape} OR {_id_shape} OR "
    f"(SELECT count(*) != count(DISTINCT key) FROM json_each({_json_new}))); END",
    "CREATE TRIGGER main.guard_deal_win_outbox_update BEFORE UPDATE ON outbox_event BEGIN "
    "SELECT RAISE(ABORT, 'Win outbox root is immutable') "
    "WHERE NEW.born_root_xid IS NOT OLD.born_root_xid; "
    "SELECT RAISE(ABORT, 'Invalid win outbox JSON') WHERE NOT json_valid(NEW.payload); "
    f"SELECT RAISE(ABORT, 'Tagged win outbox is immutable') WHERE ({_old_tag} OR {_new_tag}) "
    "AND (OLD.rowid IS NOT NEW.rowid OR OLD.id IS NOT NEW.id OR "
    "OLD.event_type IS NOT NEW.event_type OR OLD.version IS NOT NEW.version OR "
    "OLD.payload IS NOT NEW.payload OR OLD.created_at IS NOT NEW.created_at OR "
    "(OLD.processed_at IS NOT NULL AND OLD.processed_at IS NOT NEW.processed_at)); END",
    "CREATE TRIGGER main.guard_deal_win_outbox_delete BEFORE DELETE ON outbox_event "
    f"WHEN {_old_tag} BEGIN SELECT RAISE(ABORT, 'Tagged win outbox is immutable'); END",
    "CREATE TRIGGER main.guard_deal_win_outbox_off_insert BEFORE INSERT ON outbox_event "
    "WHEN (SELECT recursive_triggers FROM pragma_recursive_triggers) = 0 AND "
    f"({_new_tag} OR EXISTS (SELECT 1 FROM outbox_event e WHERE {_existing_tag} "
    f"AND (e.id = NEW.id OR ({_new_tag} AND {_existing_key} = {_new_key})))) "
    "BEGIN SELECT RAISE(ABORT, 'Recursive triggers required for tagged win outbox'); END",
    "CREATE TRIGGER main.guard_deal_win_outbox_off_update BEFORE UPDATE ON outbox_event "
    "WHEN (SELECT recursive_triggers FROM pragma_recursive_triggers) = 0 AND "
    f"EXISTS (SELECT 1 FROM outbox_event e WHERE e.rowid != OLD.rowid AND {_existing_tag} "
    f"AND (e.id = NEW.id OR ({_new_tag} AND {_existing_key} = {_new_key}))) "
    "BEGIN SELECT RAISE(ABORT, 'Recursive triggers required for tagged win outbox'); END",
)


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect not in {"postgresql", "sqlite"}:
        raise RuntimeError("Win intent migration requires PostgreSQL or isolated SQLite")
    if dialect == "sqlite":
        _require_sqlite_direct_lineage_ddl(bind)
        _require_sqlite_outbox_shape(bind)
        if bind.exec_driver_sql(
            "SELECT 1 FROM main.outbox_event WHERE NOT json_valid(payload) OR "
            "json_type(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, "
            "'$.win_intent_key') IS NOT NULL LIMIT 1"
        ).first() is not None:
            raise RuntimeError("Existing outbox JSON cannot be classified as legacy untagged")
    else:
        isolation = bind.exec_driver_sql("SHOW transaction_isolation").scalar_one()
        if not isinstance(isolation, str) or isolation.lower() != "read committed":
            raise RuntimeError("Win outbox upgrade requires READ COMMITTED")
    op.add_column("deal", sa.Column("win_generation", sa.BigInteger(), nullable=True), schema="sales")
    if dialect == "sqlite":
        bind.exec_driver_sql(
            "ALTER TABLE sales.deal_stage_event ADD COLUMN born_root_xid BIGINT DEFAULT NULL"
        )
        bind.exec_driver_sql(
            "ALTER TABLE sales.deal_win_receipt ADD COLUMN born_root_xid BIGINT DEFAULT NULL"
        )
        bind.exec_driver_sql(
            "ALTER TABLE main.outbox_event ADD COLUMN born_root_xid BIGINT DEFAULT NULL"
        )
    else:
        op.add_column("deal_stage_event", sa.Column("born_root_xid", sa.BigInteger(), nullable=True),
                      schema="sales")
        op.add_column("deal_win_receipt", sa.Column("born_root_xid", sa.BigInteger(), nullable=True),
                      schema="sales")
        op.add_column("outbox_event", sa.Column("born_root_xid", sa.BigInteger(), nullable=True))
    if dialect == "postgresql":
        bind.exec_driver_sql("LOCK TABLE public.outbox_event IN SHARE ROW EXCLUSIVE MODE")
        op.execute(OUTBOX_TAG_SQL)
        if bind.exec_driver_sql(
            "SELECT 1 FROM public.outbox_event WHERE sales.win_outbox_tagged(payload) LIMIT 1"
        ).first() is not None:
            raise RuntimeError("Existing reserved win outbox tag requires separate migration")
    if dialect == "postgresql":
        op.create_check_constraint("deal_win_generation_nonnegative", "deal",
                                   "win_generation IS NULL OR win_generation >= 0", schema="sales")
    op.create_table(
        "deal_win_intent",
        sa.Column("request_key", sa.String(36), primary_key=True),
        sa.Column("deal_id", sa.Integer(), sa.ForeignKey("sales.deal.id"), nullable=False),
        sa.Column("actor_subject", sa.String(64), nullable=False),
        sa.Column("command", sa.JSON(), nullable=False),
        sa.Column("command_hash", sa.String(64), nullable=False),
        sa.Column("expected_funnel", sa.String(32), nullable=False),
        sa.Column("expected_stage", sa.String(32), nullable=False),
        sa.Column("expected_generation", sa.BigInteger(), nullable=False),
        sa.Column("reserved_generation", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("acknowledged", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.CheckConstraint("expected_generation BETWEEN 0 AND 9223372036854775805 "
                           "AND reserved_generation = expected_generation + 1",
                           name="deal_win_intent_epoch"),
        sa.CheckConstraint("state IN ('pending', 'committed', 'cancelled')", name="deal_win_intent_state"),
        sa.CheckConstraint("NOT acknowledged OR state <> 'pending'", name="deal_win_intent_ack"),
        schema="sales",
    )
    lineage_column = sa.Column(
        "win_intent_key", sa.String(36),
        sa.ForeignKey("sales.deal_win_intent.request_key",
                      name="fk_deal_stage_event_win_intent"), nullable=True,
    )
    if dialect == "sqlite":
        bind.exec_driver_sql(
            "ALTER TABLE sales.deal_stage_event ADD COLUMN win_intent_key VARCHAR(36) "
            "REFERENCES deal_win_intent(request_key) DEFAULT NULL"
        )
    else:
        op.add_column("deal_stage_event", lineage_column, schema="sales")
    op.create_index("uq_deal_stage_event_win_intent_key", "deal_stage_event",
                    ["win_intent_key"], unique=True, schema="sales")
    op.create_index("uq_deal_win_intent_pending", "deal_win_intent", ["deal_id"], unique=True,
                    schema="sales", postgresql_where=sa.text("state = 'pending'"),
                    sqlite_where=sa.text("state = 'pending'"))
    op.create_index("uq_deal_win_intent_unacknowledged", "deal_win_intent",
                    ["deal_id", "actor_subject"], unique=True, schema="sales",
                    postgresql_where=sa.text("NOT acknowledged"),
                    sqlite_where=sa.text("NOT acknowledged"))
    op.create_table(
        "deal_win_intent_resolution",
        sa.Column("intent_key", sa.String(36), sa.ForeignKey("sales.deal_win_intent.request_key"),
                  primary_key=True),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("actor_subject", sa.String(64), nullable=False),
        sa.Column("command_hash", sa.String(64), nullable=False),
        sa.Column("win_receipt_key", sa.String(36), sa.ForeignKey("sales.deal_win_receipt.request_key"),
                  unique=True),
        sa.Column("born_root_xid", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.CheckConstraint("action IN ('committed', 'cancelled')", name="deal_win_resolution_action"),
        sa.CheckConstraint("(action = 'committed' AND win_receipt_key IS NOT NULL "
                           "AND win_receipt_key = intent_key) OR "
                           "(action = 'cancelled' AND win_receipt_key IS NULL)",
                           name="deal_win_resolution_receipt"),
        schema="sales",
    )
    if dialect == "postgresql":
        for statement in (REJECT_SQL, GENERATION_SQL, ADMISSION_SQL, RESOLUTION_ADVANCE_SQL,
                          SINGLE_DEAL_BATCH_SQL, INTENT_SQL, RECEIPT_KEY_SQL,
                          STAGE_EVENT_SQL, STAGE_EVENT_TRUNCATE_SQL, STAGE_DEFINITION_SQL,
                          RESOLUTION_SQL, DEAL_TERMINAL_SQL, TERMINAL_SQL, *TRIGGERS,
                          OUTBOX_ID_SQL, OUTBOX_GUARD_SQL,
                          OUTBOX_TRUNCATE_SQL, PG_OUTBOX_INDEX, *PG_OUTBOX_TRIGGERS):
            op.execute(statement)
    else:
        for statement in SQLITE_TRIGGERS:
            bind.exec_driver_sql(statement)
        bind.exec_driver_sql(SQLITE_OUTBOX_INDEX)
        for statement in SQLITE_OUTBOX_TRIGGERS:
            bind.exec_driver_sql(statement)


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect == "postgresql":
        isolation = bind.exec_driver_sql("SHOW transaction_isolation").scalar_one()
        if not isinstance(isolation, str) or isolation.lower() != "read committed":
            raise RuntimeError("Win intent downgrade requires READ COMMITTED")
        bind.exec_driver_sql("LOCK TABLE sales.deal, sales.stage, sales.deal_win_receipt, "
                             "sales.deal_stage_event, sales.deal_win_intent, "
                             "sales.deal_win_intent_resolution, "
                             "public.outbox_event "
                             "IN ACCESS EXCLUSIVE MODE")
    elif dialect != "sqlite":
        raise RuntimeError("Win intent downgrade requires PostgreSQL or isolated SQLite")
    else:
        _require_sqlite_direct_lineage_ddl(bind)
        _require_sqlite_outbox_shape(bind, with_stamp=True)
        driver = getattr(bind.connection, "driver_connection", None)
        if getattr(driver, "in_transaction", None) is not True:
            raise RuntimeError("SQLite win intent downgrade requires an active DBAPI transaction")
    for table in ("sales.deal_stage_event", "sales.deal_win_receipt",
                  "sales.deal_win_intent_resolution", "public.outbox_event" if dialect == "postgresql"
                  else "main.outbox_event"):
        if bind.exec_driver_sql(
            f"SELECT 1 FROM {table} WHERE born_root_xid IS NOT NULL LIMIT 1"
        ).first() is not None:
            raise RuntimeError("Cannot downgrade stamped win transaction history")
    if dialect == "postgresql":
        if bind.exec_driver_sql(
            "SELECT 1 FROM public.outbox_event WHERE sales.win_outbox_tagged(payload) LIMIT 1"
        ).first() is not None:
            raise RuntimeError("Cannot downgrade tagged win outbox history")
    elif bind.exec_driver_sql(
        "SELECT 1 FROM main.outbox_event WHERE NOT json_valid(payload) OR "
        "json_type(CASE WHEN json_valid(payload) THEN payload ELSE '{}' END, "
        "'$.win_intent_key') IS NOT NULL LIMIT 1"
    ).first() is not None:
        raise RuntimeError("Cannot downgrade unclassified or tagged win outbox history")
    for name, key in (("deal_win_intent", "request_key"),
                      ("deal_win_intent_resolution", "intent_key")):
        table = sa.table(name, sa.column(key), schema="sales")
        if bind.execute(sa.select(sa.literal(1)).select_from(table).limit(1)).first() is not None:
            raise RuntimeError("Cannot downgrade used durable win intent state")
    if bind.exec_driver_sql(
        "SELECT 1 FROM sales.deal WHERE win_generation IS NOT NULL LIMIT 1"
    ).first() is not None:
        raise RuntimeError("Cannot downgrade used durable win generation")
    if dialect == "sqlite" and bind.exec_driver_sql(
        "SELECT 1 FROM sales.deal_stage_event WHERE win_intent_key IS NOT NULL LIMIT 1"
    ).first() is not None:
        raise RuntimeError("Cannot downgrade used durable win intent lineage")
    if dialect == "sqlite":
        for name in ("guard_deal_win_stage_off_insert", "guard_deal_win_stage_off_update",
                     "guard_deal_win_stage_insert", "guard_deal_win_stage_update",
                     "guard_deal_win_stage_delete", "guard_deal_win_stage_root_insert",
                     "guard_deal_win_stage_root_update", "guard_deal_win_receipt_root_insert",
                     "guard_deal_win_receipt_root_update", "guard_deal_win_resolution_root_insert",
                     "guard_deal_win_off_insert", "guard_deal_win_identity_update",
                     "guard_deal_win_off_update", "guard_deal_win_generation_insert",
                     "guard_deal_win_generation_update",
                     "guard_deal_win_generation_delete", "admit_deal_win_intent",
                     "guard_deal_win_intent_off_insert", "guard_deal_win_intent_off_update",
                     "guard_deal_win_intent_update", "guard_deal_win_intent_delete",
                     "guard_deal_win_resolution_off_insert", "guard_deal_win_resolution_update",
                     "guard_deal_win_resolution_delete",
                     "advance_deal_win_resolution"):
            bind.exec_driver_sql(f"DROP TRIGGER sales.{name}")
        for statement in SQLITE_OUTBOX_TRIGGERS:
            bind.exec_driver_sql(f"DROP TRIGGER main.{statement.split()[2].removeprefix('main.')}")
        bind.exec_driver_sql("DROP INDEX main.uq_deal_win_outbox_intent_key")
    else:
        for name in ("guard_deal_win_outbox", "no_truncate_tagged_win_outbox",
                     "check_deal_win_outbox_terminal"):
            op.execute(f"DROP TRIGGER {name} ON public.outbox_event")
        op.execute("DROP INDEX public.uq_deal_win_outbox_intent_key")
        for name in ("guard_deal_win_outbox_truncate", "guard_deal_win_outbox",
                     "win_outbox_positive_id", "win_outbox_tagged"):
            if name == "win_outbox_positive_id":
                op.execute("DROP FUNCTION sales.win_outbox_positive_id(json, text)")
            elif name == "win_outbox_tagged":
                op.execute("DROP FUNCTION sales.win_outbox_tagged(json)")
            else:
                op.execute(f"DROP FUNCTION sales.{name}()")
        op.execute("DROP TRIGGER guard_deal_win_stage_event ON sales.deal_stage_event")
        op.execute("DROP TRIGGER no_truncate_tagged_win_stage ON sales.deal_stage_event")
        op.execute("DROP TRIGGER guard_deal_win_stage_definition ON sales.stage")
        op.execute("DROP TRIGGER check_deal_win_stage_terminal ON sales.deal_stage_event")
        op.execute("DROP TRIGGER check_deal_win_receipt_terminal ON sales.deal_win_receipt")
        op.execute("DROP TRIGGER guard_deal_win_receipt_key ON sales.deal_win_receipt")
        op.execute("DROP TRIGGER guard_deal_win_generation ON sales.deal")
        op.execute("DROP TRIGGER guard_deal_win_terminal_change ON sales.deal")
    op.drop_index("uq_deal_stage_event_win_intent_key", table_name="deal_stage_event",
                  schema="sales")
    if dialect == "sqlite":
        bind.exec_driver_sql("ALTER TABLE sales.deal_stage_event DROP COLUMN win_intent_key")
        bind.exec_driver_sql("ALTER TABLE sales.deal_stage_event DROP COLUMN born_root_xid")
        bind.exec_driver_sql("ALTER TABLE sales.deal_win_receipt DROP COLUMN born_root_xid")
        bind.exec_driver_sql("ALTER TABLE main.outbox_event DROP COLUMN born_root_xid")
    else:
        op.drop_column("deal_stage_event", "win_intent_key", schema="sales")
        op.drop_column("deal_stage_event", "born_root_xid", schema="sales")
        op.drop_column("deal_win_receipt", "born_root_xid", schema="sales")
        op.drop_column("outbox_event", "born_root_xid")
    op.drop_table("deal_win_intent_resolution", schema="sales")
    op.drop_index("uq_deal_win_intent_unacknowledged", table_name="deal_win_intent", schema="sales")
    op.drop_index("uq_deal_win_intent_pending", table_name="deal_win_intent", schema="sales")
    op.drop_table("deal_win_intent", schema="sales")
    if dialect == "postgresql":
        op.drop_constraint("deal_win_generation_nonnegative", "deal", schema="sales", type_="check")
        op.drop_column("deal", "win_generation", schema="sales")
    else:
        bind.exec_driver_sql("ALTER TABLE sales.deal DROP COLUMN win_generation")
    if dialect == "postgresql":
        for name in ("check_deal_win_intent_terminal", "guard_deal_win_intent_resolution",
                     "guard_deal_win_intent", "guard_deal_win_receipt_key",
                     "guard_deal_win_stage_event", "guard_deal_win_stage_truncate",
                     "guard_deal_win_stage_definition", "guard_deal_win_terminal_change",
                     "guard_deal_win_generation",
                     "admit_deal_win_intent", "advance_deal_win_resolution",
                     "reject_multi_deal_win_intent_batch",
                     "reject_deal_win_intent_history"):
            op.execute(f"DROP FUNCTION sales.{name}()")
