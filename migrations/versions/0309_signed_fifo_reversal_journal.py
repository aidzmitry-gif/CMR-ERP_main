"""Enforce a complete signed FIFO reversal on the actual journal."""

from pathlib import Path

from alembic import op

revision = "0309"
down_revision = "0308"
branch_labels = None
depends_on = None

STRUCTURE = "accounting.verify_pool_expense_reversal_structure(integer)"
VERIFY = "accounting.verify_pool_expense_reversal(integer)"
COMPARE = "accounting.compare_fifo_reversal_amounts(integer,integer,date,integer,jsonb)"
SIGNED = "accounting.requires_signed_fifo_reversal(jsonb)"
REPLAY = "accounting.fifo_reversal_destinations(integer,date,integer,text,text,text,text,jsonb,integer)"
ITEMIZED = "accounting.itemized_pool_destinations(integer,date,integer,text,text,text,text,jsonb)"
SHIPMENT = "accounting.validate_shipment_costs(integer)"
RETURNS = "accounting.fifo_reversal_return_shares(integer,integer,integer,date,integer,jsonb)"
LEGACY_SIDE = "j.item->>'kind'='inventory' AND l.side='credit' AND l.quantity IS NULL"
VERIFIED_SIDE = """j.item->>'kind'='inventory' AND l.quantity IS NULL
                AND l.side=CASE WHEN r.basis->>'method'='signed_fifo' THEN j.item->>'side' ELSE 'credit' END"""
INVENTORY_ORIGIN = "l.category,l.cash,v.acquisition_line_id,v.acquisition_entry_id,"
WITH_REVERSAL_ORIGIN = """l.category,l.cash,coalesce(v.acquisition_line_id,prior.source_line_id) AS acquisition_line_id,
                   coalesce(v.acquisition_entry_id,prior.source_entry_id) AS acquisition_entry_id,"""
VERIFIED_VALUE = "CASE WHEN l.quantity IS NOT NULL THEN true"
WITH_REVERSAL_VALUE = "CASE WHEN l.quantity IS NOT NULL OR prior.source_line_id IS NOT NULL THEN true"
OFFICIAL_LINK = "LEFT JOIN accounting.late_pool_inventory_value_link v ON v.value_line_id=l.id"
WITH_REVERSAL_LINK = OFFICIAL_LINK + """
            LEFT JOIN LATERAL (
              SELECT (j.item->>'source_line_id')::integer AS source_line_id,
                     (j.item->>'source_entry_id')::integer AS source_entry_id
              FROM accounting.pool_expense_reversal r
              CROSS JOIN LATERAL jsonb_array_elements(r.basis->'lines') WITH ORDINALITY j(item,ord)
              WHERE e.operation='pool_expense_reversal' AND r.entry_id=e.id AND r.organization_id=org
                AND """ + VERIFIED_SIDE + """
                AND j.ord=(SELECT count(*) FROM accounting.line prior_line
                           WHERE prior_line.entry_id=e.id AND prior_line.id<=l.id)
            ) prior ON true"""
OLD_SHIPMENT_VALUE = "IF policy.inventory_method<>'fifo' OR movement.side<>'credit' OR movement.amount<=0 OR qty<=0"
NEW_SHIPMENT_VALUE = "IF policy.inventory_method<>'fifo' OR movement.amount<=0 OR qty<=0"
OLD_REMOVED = "sum((j.item->>'credit_byn')::numeric*100)"
SIGNED_REMOVED = """sum(100*CASE WHEN r.basis->>'method'='signed_fifo' THEN
                    (j.item->>'amount_byn')::numeric*CASE WHEN j.item->>'side'='credit' THEN 1 ELSE -1 END
                    ELSE (j.item->>'credit_byn')::numeric END)"""

READERS = (
    (REPLAY, ((LEGACY_SIDE, VERIFIED_SIDE),)),
    (ITEMIZED, ((INVENTORY_ORIGIN, WITH_REVERSAL_ORIGIN), (VERIFIED_VALUE, WITH_REVERSAL_VALUE),
                (OFFICIAL_LINK, WITH_REVERSAL_LINK))),
    (SHIPMENT, ((OLD_SHIPMENT_VALUE, NEW_SHIPMENT_VALUE),)),
    (RETURNS, ((OLD_REMOVED, SIGNED_REMOVED),)),
)
LEGACY_REPLAY_AT = "  IF jsonb_array_length(expected) IS DISTINCT FROM jsonb_array_length(r.basis->'lines') THEN"
LEGACY_REPLAY = (
    "  PERFORM accounting.verify_fifo_reversal_amounts(r.organization_id,p.id,e.posting_date,target,r.basis->'lines');\n"
    + LEGACY_REPLAY_AT
)

LEGACY_START = """  IF EXISTS (
    WITH planned AS (
      SELECT (l->>'acquisition_entry_id')::integer"""
LEGACY_END = """    RAISE EXCEPTION 'Pool expense reversal has an invalid source line';
  END IF;"""
SIGNED_START = """  IF accounting.requires_signed_fifo_reversal(p.calculation) THEN
    IF r.basis->>'method' IS DISTINCT FROM 'signed_fifo'
       OR jsonb_typeof(r.basis->'lines') IS DISTINCT FROM 'array' THEN
      RAISE EXCEPTION 'Analytical FIFO issues require a signed reversal basis';
    END IF;
    SELECT jsonb_agg(jsonb_build_array(j.item->>'account',j.item->'dimensions',
             (j.item->>'amount_byn')::numeric,j.item->>'side') ORDER BY j.ordinal)
      INTO expected
      FROM jsonb_array_elements(r.basis->'lines') WITH ORDINALITY j(item,ordinal);
  ELSE
    IF r.basis ? 'method' THEN
      RAISE EXCEPTION 'Unexpected FIFO reversal basis method';
    END IF;
""" + LEGACY_START
SIGNED_END = LEGACY_END + "\n  END IF;"

BALANCE = "l->'dimensions' AS dims, sum((l->>'credit_byn')::numeric) AS amount"
SIGNED_BALANCE = """l->'dimensions' AS dims,
          sum(CASE WHEN r.basis->>'method'='signed_fifo' THEN
               (l->>'amount_byn')::numeric*CASE WHEN l->>'side'='credit' THEN 1 ELSE -1 END
               ELSE (l->>'credit_byn')::numeric END) AS amount"""

COMPARE_START = """    SELECT * INTO STRICT orig FROM accounting.entry WHERE id=p.late_entry_id AND organization_id=org;"""
COMPARE_SIGNED = COMPARE_START + """
    IF accounting.requires_signed_fifo_reversal(p.calculation) THEN
      SELECT r.basis INTO STRICT signed_basis FROM accounting.pool_expense_reversal r
       WHERE r.entry_id=before_entry AND r.original_entry_id=orig.id AND r.organization_id=org;
      IF signed_basis->>'method' IS DISTINCT FROM 'signed_fifo'
         OR signed_basis->'lines' IS DISTINCT FROM provided THEN
        RAISE EXCEPTION 'Analytical FIFO issues require their exact signed reversal basis';
      END IF;
      PERFORM accounting.validate_split_pool_reversal_basis(org,orig.id,cutoff,before_entry,signed_basis);
      RETURN;
    END IF;"""


def _swap(function, *pairs):
    changes = "\n".join(f"""
      IF cardinality(string_to_array(body,$before${before}$before$))<>2 THEN
        RAISE EXCEPTION 'Unexpected reversal definition for {function}';
      END IF;
      body := replace(body,$before${before}$before$,$after${after}$after$);
    """ for before, after in pairs)
    op.execute(f"""
    DO $patch$
    DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
    BEGIN
      {changes}
      EXECUTE body;
    END $patch$;
    """)


def upgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _swap(STRUCTURE, (LEGACY_START, SIGNED_START), (LEGACY_END, SIGNED_END), (BALANCE, SIGNED_BALANCE))
    _swap(COMPARE, ("DECLARE p accounting.late_pool_package;",
                    "DECLARE signed_basis jsonb; p accounting.late_pool_package;"), (COMPARE_START, COMPARE_SIGNED))
    for function, pairs in READERS:
        _swap(function, *pairs)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $isolation$ BEGIN
        IF current_setting('transaction_isolation') <> 'read committed' THEN
          RAISE EXCEPTION 'Signed FIFO reversal downgrade requires read committed isolation';
        END IF;
      END $isolation$;
      LOCK TABLE accounting.entry,accounting.pool_expense_reversal IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (SELECT 1 FROM accounting.pool_expense_reversal WHERE basis->>'method'='signed_fifo') THEN
          RAISE EXCEPTION 'Cannot downgrade with signed FIFO reversal receipts';
        END IF;
      END $guard$;
    """)
    for function, pairs in reversed(READERS):
        _swap(function, *((after, before) for before, after in reversed(pairs)))
    _swap(COMPARE, (COMPARE_SIGNED, COMPARE_START),
          ("DECLARE signed_basis jsonb; p accounting.late_pool_package;", "DECLARE p accounting.late_pool_package;"))
    _swap(STRUCTURE, (SIGNED_BALANCE, BALANCE), (SIGNED_END, LEGACY_END), (SIGNED_START, LEGACY_START))
    op.execute(f"""
      DO $restore$
      DECLARE body text := pg_get_functiondef('{STRUCTURE}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$anchor${LEGACY_REPLAY_AT}$anchor$))<>2 THEN
          RAISE EXCEPTION 'Unexpected legacy FIFO reversal structure';
        END IF;
        body := replace(body, 'accounting.verify_pool_expense_reversal_structure(',
                              'accounting.verify_pool_expense_reversal(');
        EXECUTE replace(body,$anchor${LEGACY_REPLAY_AT}$anchor$,$replay${LEGACY_REPLAY}$replay$);
      END $restore$;
    """)
    op.execute(f"DROP FUNCTION {SIGNED}")
