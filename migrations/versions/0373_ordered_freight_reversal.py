"""Replay signed freight corrections along exact returned FIFO receipt layers."""

from pathlib import Path

from alembic import op

revision = "0373"
down_revision = "0372"
branch_labels = None
depends_on = None

BASIS = "accounting.split_pool_reversal_basis(integer,integer,date,integer)"
STRUCTURE = "accounting.verify_pool_expense_reversal_structure(integer)"
COMPARE = "accounting.compare_fifo_reversal_amounts(integer,integer,date,integer,jsonb)"
ORDINARY = "accounting.signed_fifo_ordinary_sale_shares(integer,integer,date,integer)"
SIGNED_ANCHOR = "IF accounting.requires_signed_fifo_reversal(p.calculation) THEN"
DIRECT_DECLARATION = "        scope record; pool_overlay jsonb;"
DIRECT_GATE = "  IF shipment_key IS NULL THEN"
DIRECT_OVERLAY = """  ordered := accounting.ordered_freight_reversal_facts(org,original.id,cutoff,before_entry);
  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(ordered) fact
    JOIN jsonb_array_elements(overlay) existing ON existing->'source_line_id'=fact->'source_line_id'
  ) THEN RAISE EXCEPTION 'A return cannot be assigned to both reversal calculations'; END IF;
  overlay := overlay||coalesce((SELECT jsonb_agg(fact) FROM jsonb_array_elements(ordered) fact
                               WHERE (fact->>'amount_byn')::numeric<>0),'[]'::jsonb);
  IF shipment_key IS NULL AND jsonb_array_length(ordered)=0 THEN"""
MIXED_CALL = "accounting.signed_fifo_ordinary_sale_shares(org,package.id,cutoff,before_entry);"
ORDERED_CALL = "accounting.signed_fifo_ordinary_sale_shares(org,package.id,cutoff,before_entry,ordered);"

EVENT_KEY = """(fact->'shipment_entry_id',fact->'shipment_credit_line_id',
          fact->'acquisition_entry_id',fact->'acquisition_line_id')=
         (event.item->'identity',event.item->'shipment_credit_line_id',
          event.item->'source_entry_id',event.item->'source_line_id')"""
EVENT_LOOP = """  FOR event IN SELECT item FROM jsonb_array_elements(events) d(item)"""
ORDERED_EVENT_CHECK = """  IF EXISTS (
    SELECT 1 FROM jsonb_array_elements(ordered) fact
    WHERE 1<>(SELECT count(*) FROM jsonb_array_elements(events) event(item)
      WHERE event.item->>'kind'='entry' AND (event.item->>'delta_byn')::numeric<>0
        AND """ + EVENT_KEY + """)
  ) THEN RAISE EXCEPTION 'Ordered freight fact lacks its exact registered sale portion'; END IF;

""" + EVENT_LOOP
ORDINARY_START = "    restored := accounting.fifo_reversal_return_shares(org,original.id,"
ORDERED_START = ("""    SELECT count(*),coalesce(-sum((fact->>'amount_byn')::numeric),0)
      INTO matching,returned_amount
    FROM jsonb_array_elements(ordered) fact WHERE """
                 + EVENT_KEY.replace("event.item", "event") + """;
    IF matching=0 THEN
""" + ORDINARY_START)
ORDINARY_END = "    IF returned_amount=delta THEN CONTINUE; END IF;"
ORDERED_END = "    END IF;\n" + ORDINARY_END
ORDINARY_AMOUNT = "'side','credit','amount_byn',(delta-returned_amount)::numeric(20,2)::text);"
ORDERED_AMOUNT = """'side',CASE WHEN delta>returned_amount THEN 'credit' ELSE 'debit' END,
      'amount_byn',abs(delta-returned_amount)::numeric(20,2)::text);"""

STRUCTURE_GATE = ("""IF accounting.has_ordered_freight_returns(r.organization_id,r.original_entry_id,
                                         'infinity'::date,target,e.posting_date) THEN
    RAISE EXCEPTION 'Ordered freight reversal date precedes a registered return';
  END IF;
  """
    "IF accounting.requires_signed_fifo_reversal(p.calculation) OR\n"
    "     accounting.has_ordered_freight_returns(r.organization_id,r.original_entry_id,e.posting_date,target) THEN"
)
COMPARE_GATE = (
    "IF accounting.requires_signed_fifo_reversal(p.calculation) OR\n"
    "       accounting.has_ordered_freight_returns(org,orig.id,cutoff,before_entry) THEN"
)
SIGNED_CHECK = "IF signed_basis->>'method' IS DISTINCT FROM 'signed_fifo'"
ORDERED_CHECK = SIGNED_CHECK + """
         OR (accounting.has_ordered_freight_returns(org,orig.id,cutoff,before_entry)
             IS DISTINCT FROM coalesce(signed_basis->>'return_allocation'='ordered_receipt_cost_v1',false))"""


def _edit(function, pairs, *, reverse=False):
    if reverse:
        pairs = [(new, old) for old, new in reversed(pairs)]
    changes = "\n".join(f"""
      IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
        RAISE EXCEPTION 'Unexpected ordered freight reversal anchor in {function}';
      END IF;
      body := replace(body,$old${old}$old$,$new${new}$new$);
    """ for old, new in pairs)
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        {changes}
        EXECUTE body;
      END $patch$;
    """)


def _patch_readers(*, reverse=False):
    _edit(BASIS, [
        (DIRECT_DECLARATION, DIRECT_DECLARATION + " ordered jsonb;"),
        (DIRECT_GATE, DIRECT_OVERLAY), (MIXED_CALL, ORDERED_CALL),
    ], reverse=reverse)
    _edit(STRUCTURE, [(SIGNED_ANCHOR, STRUCTURE_GATE)], reverse=reverse)
    _edit(COMPARE, [(SIGNED_ANCHOR, COMPARE_GATE), (SIGNED_CHECK, ORDERED_CHECK)], reverse=reverse)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _edit(ORDINARY, [
        ("cutoff date, before_entry integer)", "cutoff date, before_entry integer, ordered jsonb)"),
        ("returned_amount numeric;", "returned_amount numeric; matching integer;"),
        (EVENT_LOOP, ORDERED_EVENT_CHECK), (ORDINARY_START, ORDERED_START),
        (ORDINARY_END, ORDERED_END), (ORDINARY_AMOUNT, ORDERED_AMOUNT),
    ])
    _patch_readers()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Ordered freight reversal downgrade requires read committed isolation';
        END IF;
      END $$;
      LOCK TABLE accounting.pool_expense_reversal IN ACCESS EXCLUSIVE MODE;
      DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.pool_expense_reversal r
          WHERE r.basis->>'return_allocation'='ordered_receipt_cost_v1')
        THEN RAISE EXCEPTION 'Cannot downgrade with posted ordered freight reversals'; END IF;
      END $$;
    """)
    _patch_readers(reverse=True)
    op.execute("DROP FUNCTION accounting.signed_fifo_ordinary_sale_shares(integer,integer,date,integer,jsonb)")
    op.execute("DROP FUNCTION accounting.ordered_freight_reversal_facts(integer,integer,date,integer)")
    op.execute("DROP FUNCTION accounting.has_ordered_freight_returns(integer,integer,date,integer,date)")
