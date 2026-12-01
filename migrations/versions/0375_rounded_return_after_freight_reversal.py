"""Keep verified zero-cost FIFO return quantities after full freight reversal."""

from alembic import op

revision = "0375"
down_revision = "0374"
branch_labels = None
depends_on = None

ORIGIN = "accounting.rounded_purchase_return_origin(integer,integer,text,integer,integer,numeric,date,integer)"
JOURNAL = "accounting.verify_split_return_journal(integer)"
DECLARATION = "        previous_cents numeric; next_cents numeric;"
CORRECTIONS = DECLARATION + """
        freight_entries integer[]; freight_basis jsonb; previous_adjusted numeric; invalid_history boolean;"""
DIRECT = """    -- Direct postings carry the exact acquisition in their two FIFO histories.
    IF EXISTS (
        SELECT 1 FROM accounting.late_pool_package p"""
COLLECT = """    -- Direct postings carry the exact acquisition in their two FIFO histories.
    SELECT array_agg(DISTINCT e.id ORDER BY e.id) INTO freight_entries
        FROM accounting.late_pool_package p"""
END_DIRECT = """    ) THEN RETURN NULL; END IF;

    -- A late expense on this sale needs a combined, signed cost distribution."""
AUTHENTICATE = """    ;
    IF freight_entries IS NOT NULL THEN
        freight_basis := accounting.direct_freight_return_basis(org,shipment_id,physical_source,original.lot,
            wms_line,incoming_movement,cutoff,before_entry);
        IF freight_basis IS NULL OR freight_basis->'sources' IS DISTINCT FROM '[]'::jsonb
           OR (freight_basis->>'full_quantity')::numeric IS DISTINCT FROM share.shipped_quantity
           OR jsonb_array_length(freight_basis->'groups') IS DISTINCT FROM 1
           OR (freight_basis#>>'{groups,0,original_cents}')::numeric IS DISTINCT FROM share.original_byn*100
           OR (freight_basis#>>'{groups,0,adjusted_cents}')::numeric IS DISTINCT FROM share.original_byn*100
           OR freight_entries IS DISTINCT FROM (
               SELECT array_agg((item->>'expense_entry_id')::integer ORDER BY (item->>'expense_entry_id')::integer)
               FROM jsonb_array_elements(freight_basis->'reversals') item
               JOIN accounting.pool_expense_reversal rev ON rev.entry_id=(item->>'reversed_by')::integer
                 AND rev.original_entry_id=(item->>'expense_entry_id')::integer AND rev.organization_id=org
           ) THEN RETURN NULL; END IF;

        SELECT coalesce(sum((effective.groups#>>'{0,adjusted_byn}')::numeric),0),
               coalesce(bool_or(CASE WHEN l.accounting_line_id IS NULL THEN
                   l.restored_cost_byn<>0 OR l.original_cogs_byn<>0 OR l.late_cogs_byn<>0
                   OR NOT EXISTS (
                       SELECT 1 FROM jsonb_array_elements(r.snapshot::jsonb->'quantity_origins') claim
                       WHERE claim->'quality_line_id'=to_jsonb(l.quality_line_id)
                         AND claim#>>'{origin,kind}'='rounded_purchase_return')
                 ELSE
                   jsonb_array_length(effective.groups) IS DISTINCT FROM 1
                   OR effective.groups#>'{0,account}' IS DISTINCT FROM freight_basis#>'{groups,0,account}'
                   OR effective.groups#>'{0,dimensions}' IS DISTINCT FROM freight_basis#>'{groups,0,dimensions}'
                   OR (effective.groups#>>'{0,original_byn}')::numeric IS DISTINCT FROM l.original_cogs_byn
                 END),false)
        INTO previous_adjusted,invalid_history
        FROM accounting.shipment_return_accounting_receipt r
        JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=r.id
        LEFT JOIN LATERAL jsonb_array_elements(r.snapshot::jsonb->'split_cogs') booked(item)
          ON booked.item->'quality_line_id'=to_jsonb(l.quality_line_id)
        CROSS JOIN LATERAL (
            SELECT accounting.direct_freight_history_groups(r.id,l.quality_line_id,
                     freight_basis->'reversals',booked.item->'groups') AS groups
            WHERE l.accounting_line_id IS NOT NULL
            UNION ALL SELECT NULL::jsonb WHERE l.accounting_line_id IS NULL
        ) effective
        WHERE r.organization_id=org AND r.shipment_receipt_id=shipment_id
          AND (before_entry IS NULL OR r.anchor_entry_id<before_entry)
          AND (l.line_source,l.original_lot,l.receipt_line_id,l.source_movement_id)=
              (physical_source,original.lot,wms_line,incoming_movement);
        IF invalid_history OR previous_adjusted*100<>previous_cents THEN RETURN NULL; END IF;
    END IF;

    -- A late expense on this sale needs a combined, signed cost distribution."""
PROOF = "    RETURN proof||jsonb_build_object("
WITH_PROOF = """    IF freight_basis IS NOT NULL THEN
        proof := proof||jsonb_build_object('physical_freight_reversals',freight_basis->'reversals');
    END IF;
""" + PROOF
PRIOR = "        IF NOT (prior.snapshot ? 'split_cogs') OR NOT EXISTS ("
QUANTITY_PRIOR = """        IF jsonb_array_length(package_groups->'reversals')>0 AND EXISTS (
          SELECT 1 FROM accounting.shipment_return_accounting_line pl
          JOIN LATERAL jsonb_array_elements(prior.snapshot->'quantity_origins') claim
            ON claim->'quality_line_id'=to_jsonb(pl.quality_line_id)
          WHERE pl.receipt_id=prior.id AND pl.accounting_line_id IS NULL
            AND pl.original_cogs_byn=0 AND pl.late_cogs_byn=0 AND pl.restored_cost_byn=0
            AND pl.line_source=returned.line_source AND pl.original_lot=returned.original_lot
            AND pl.receipt_line_id=returned.receipt_line_id AND pl.source_movement_id=returned.source_movement_id
            AND claim#>>'{origin,kind}'='rounded_purchase_return'
        ) THEN
          PERFORM accounting.verify_quantity_return_package(prior.id);
          CONTINUE;
        END IF;
""" + PRIOR
TOTALS = """        )
        (SELECT * FROM expected EXCEPT ALL SELECT * FROM actual)
        UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM expected)"""
VALUED_TOTALS = """        ), expected_value AS (
          SELECT * FROM expected WHERE coalesce(jsonb_array_length(package_groups->'reversals'),0)=0
                                       OR original_cents<>0 OR adjusted_cents<>0
        ), actual_value AS (
          SELECT * FROM actual WHERE coalesce(jsonb_array_length(package_groups->'reversals'),0)=0
                                     OR original_cents<>0 OR adjusted_cents<>0
        )
        (SELECT * FROM expected_value EXCEPT ALL SELECT * FROM actual_value)
        UNION ALL (SELECT * FROM actual_value EXCEPT ALL SELECT * FROM expected_value)"""


def _patch(function, changes):
    replacements = "\n".join(f"""
        IF cardinality(string_to_array(body,$old${before}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected rounded after-reversal definition for {function}';
        END IF;
        body := replace(body,$old${before}$old$,$new${after}$new$);
    """ for before, after in changes)
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        {replacements}
        EXECUTE body;
      END $patch$;
    """)


ORIGIN_CHANGES = ((DECLARATION, CORRECTIONS), (DIRECT, COLLECT), (END_DIRECT, AUTHENTICATE), (PROOF, WITH_PROOF))
JOURNAL_CHANGES = ((PRIOR, QUANTITY_PRIOR), (TOTALS, VALUED_TOTALS))


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        _patch(ORIGIN, ORIGIN_CHANGES)
        _patch(JOURNAL, JOURNAL_CHANGES)


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      LOCK TABLE accounting.shipment_return_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Rounded after-reversal downgrade requires read committed isolation';
        END IF;
        IF EXISTS (SELECT 1 FROM accounting.shipment_return_accounting_receipt
            WHERE snapshot::jsonb @? '$.quantity_origins[*].origin.physical_freight_reversals') THEN
          RAISE EXCEPTION 'Cannot downgrade with rounded returns posted after freight reversal';
        END IF;
      END $guard$;
    """)
    _patch(JOURNAL, [(after, before) for before, after in reversed(JOURNAL_CHANGES)])
    _patch(ORIGIN, [(after, before) for before, after in reversed(ORIGIN_CHANGES)])
