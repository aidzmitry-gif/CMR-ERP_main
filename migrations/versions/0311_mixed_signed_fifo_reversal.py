"""Verify ordinary sale shares alongside analytical split FIFO expense reversals."""

from pathlib import Path

from alembic import op

revision = "0311"
down_revision = "0310"
branch_labels = None
depends_on = None

SIGNATURE = "(integer,date,integer,text,text,text,text,jsonb)"
LAYER_REPLAY = "accounting.fifo_registration_layer_destinations" + SIGNATURE
SIGNED_BASIS = "accounting.split_pool_reversal_basis(integer,integer,date,integer)"
OLD_KINDS = "item->>'kind' NOT IN ('inventory','shipment_split')"
MIXED_KINDS = "item->>'kind' NOT IN ('inventory','shipment_split','entry')"
BEFORE_PAYABLE = "  SELECT * INTO STRICT payable FROM accounting.line WHERE entry_id=original.id ORDER BY id DESC LIMIT 1;"
MIXED_BEFORE_PAYABLE = """  expected := expected||accounting.signed_fifo_ordinary_sale_shares(org,package.id,cutoff,before_entry);

""" + BEFORE_PAYABLE

PER_PORTION = "                    new_take := new_take+extra_cents;"
DETAILED_PORTION = PER_PORTION + """
                    IF ev.kind='entry' AND extra_cents<>portion.book THEN
                        destinations := destinations||jsonb_build_object('kind','entry','identity',ev.identity,
                            'account',ev.destination_account,'dimensions',ev.dimensions,
                            'source_entry_id',portion.entry,'source_line_id',portion.line,
                            'shipment_credit_line_id',ev.line_id,
                            'delta_byn',((extra_cents-portion.book)*0.01)::numeric(20,2)::text);
                    END IF;"""
AGGREGATE = """            destinations := destinations||jsonb_build_object('kind',CASE WHEN ev.kind='split' THEN 'entry' ELSE ev.kind END,'identity',ev.identity,'account',
                ev.destination_account,'dimensions',ev.dimensions,'delta_byn',(delta*0.01)::numeric(20,2)::text);"""
AGGREGATE_OTHER = "            IF ev.kind<>'entry' OR method<>'fifo' THEN\n" + AGGREGATE + "\n            END IF;"


def _edit(function, *pairs):
    changes = "\n".join(f"""
      IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
        RAISE EXCEPTION 'Unexpected mixed FIFO replay definition for {function}';
      END IF;
      body := replace(body,$old${old}$old$,$new${new}$new$);
    """ for old, new in pairs)
    op.execute(f"""
      DO $edit$
      DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        {changes}
        EXECUTE body;
      END $edit$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    # Build from the split-aware, historically verified kernel. Keep its public
    # aggregate result and the legacy reversal replay intact for their callers.
    _edit("accounting.itemized_pool_destinations" + SIGNATURE,
          ("accounting.itemized_pool_destinations(", "accounting.fifo_registration_layer_destinations("),
          (PER_PORTION, DETAILED_PORTION), (AGGREGATE, AGGREGATE_OTHER))
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _edit(SIGNED_BASIS, (OLD_KINDS, MIXED_KINDS), (BEFORE_PAYABLE, MIXED_BEFORE_PAYABLE))


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $isolation$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Mixed FIFO reversal downgrade requires read committed isolation';
        END IF;
      END $isolation$;
      LOCK TABLE accounting.pool_expense_reversal IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.pool_expense_reversal r
          JOIN accounting.late_pool_package p
            ON p.organization_id=r.organization_id AND p.late_entry_id=r.original_entry_id
          CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'destinations') d(item)
          WHERE r.basis->>'method'='signed_fifo' AND d.item->>'kind'='entry'
            AND (d.item->>'delta_byn')::numeric<>0
        ) THEN
          RAISE EXCEPTION 'Cannot downgrade with signed mixed FIFO reversals';
        END IF;
      END $guard$;
    """)
    _edit(SIGNED_BASIS, (MIXED_BEFORE_PAYABLE, BEFORE_PAYABLE), (MIXED_KINDS, OLD_KINDS))
    op.execute(f"DROP FUNCTION accounting.signed_fifo_ordinary_sale_shares(integer,integer,date,integer); "
               f"DROP FUNCTION {LAYER_REPLAY};")
