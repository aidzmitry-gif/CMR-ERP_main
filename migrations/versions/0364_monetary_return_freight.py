"""Route a subsequent freight expense through a posted monetary return."""

from pathlib import Path

from alembic import op

revision = "0364"
down_revision = "0363"
branch_labels = None
depends_on = None

DISPOSITION = "accounting.quantity_shipment_disposition(integer,integer,integer,integer,date,integer)"
DISTRIBUTION = "accounting.quantity_shipment_expense_distribution(integer,integer,integer,integer,date,integer,numeric)"
ROUTING = "accounting.return_freight_destinations(integer,integer,integer,integer,date,integer,numeric,numeric)"
RETURN_GROUPS = "accounting.valued_customer_return_groups(integer,integer,text,text,jsonb,date,integer)"


def _edit(function, changes, *, reverse=False):
    if reverse:
        changes = [(new, old) for old, new in reversed(changes)]
    checks = "\n".join(f"""
      IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
        RAISE EXCEPTION 'Unexpected monetary freight anchor in {function}';
      END IF;
      body := replace(body,$old${old}$old$,$new${new}$new$);
    """ for old, new in changes)
    op.execute(f"""
      DO $edit$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        {checks}
        EXECUTE body;
      END $edit$;
    """)


STOCK_END = "    ), resale AS MATERIALIZED ("
MONETARY_STOCK = """        UNION ALL
        SELECT al.admission_line_id,al.return_line_id,reg.registration_token,al.admitted_on,
               al.quantity,al.receipt_line_id,al.source_movement_id,
               jsonb_build_object('warehouse',al.warehouse,'sku',al.sku_code,'lot',al.internal_lot_id)
        FROM accounting.monetary_return_fifo_source reg
        JOIN accounting.monetary_return_admission_evidence al ON al.admission_line_id=reg.admission_line_id
        WHERE al.organization_id=org AND al.admitted_on<=through_date
          AND (before_token IS NULL OR reg.registration_token<before_token)
          AND EXISTS (SELECT 1 FROM root r WHERE r.dimensions->>'warehouse'=al.warehouse
                                             AND r.dimensions->>'sku'=al.sku_code)
"""
ZERO_RESALE = """                 AND c->'inventory_dimensions'=a.dimensions AND (c->>'issue_cost_byn')::numeric=0"""
VALUED_RESALE = """                 AND c->'inventory_dimensions'=a.dimensions
                 AND CASE WHEN (c->'return_quantity_origin') ? 'freight_value_line_id' THEN
                       c->'return_quantity_origin'=accounting.read_valued_return_source(
                         org,a.id,(c->>'posting_date')::date,e.id)
                     ELSE (c->>'issue_cost_byn')::numeric=0 END"""
RETURN_END = "    ), edges AS MATERIALIZED ("
MONETARY_RETURN = """        UNION ALL
        SELECT l.id,s.id,s.stock_id,r.anchor_entry_id,r.posting_date,l.quantity,
               jsonb_build_object('warehouse',l.warehouse,'sku',l.sku_code,'lot',l.internal_lot_id),
               accounting.verify_monetary_freight_return(org,s.id,r.id,l.id,s.origin,r.act_digest)
        FROM sales s
        JOIN accounting.shipment_return_accounting_receipt r ON r.organization_id=org AND r.shipment_receipt_id=s.id
        JOIN accounting.shipment_return_accounting_line l ON l.receipt_id=r.id
        WHERE s.origin ? 'freight_value_line_id' AND l.accounting_line_id IS NOT NULL
          AND l.warehouse=s.dimensions->>'warehouse' AND l.sku_code=s.dimensions->>'sku'
          AND l.original_lot=s.dimensions->>'lot'
          AND r.posting_date<=through_date AND (before_token IS NULL OR r.anchor_entry_id<before_token)
"""
READ_STOCK = "accounting.read_quantity_return_fifo_source(org,e.id,through_date,before_token) IS NOT NULL"
READ_EITHER = """(accounting.read_quantity_return_reporting_source(org,e.id,through_date,before_token) IS NOT NULL
                         OR accounting.unconsumed_monetary_freight_stock(org,e.id,through_date,before_token) IS NOT NULL)"""
HISTORY_ORDER = "               ) ORDER BY token,kind,id,bucket),"
HISTORY_PRICED = """               ) || CASE WHEN kind='sale' AND bucket<>0 AND EXISTS (
                   SELECT 1 FROM accounting.shipment_accounting_receipt priced
                   CROSS JOIN LATERAL jsonb_array_elements(priced.snapshot::jsonb->'costs') c
                   WHERE priced.organization_id=org AND priced.id=remaining.id AND c->'inventory_dimensions'=remaining.dimensions
                     AND (c->'return_quantity_origin') ? 'freight_value_line_id' AND (c->>'issue_cost_byn')::numeric>0
               ) THEN jsonb_build_object('priced',true) ELSE '{}'::jsonb END ORDER BY token,kind,id,bucket),"""

BOOKED = "(item->>'cost_byn')::numeric AS booked"
BOOKED_CENTS = """(item->>'cost_byn')::numeric*100 AS booked,
                           CASE WHEN node->>'priced'='true' THEN accounting.financial_canonical(item-'cost_byn') END AS sort_key"""
PREFIX = "SELECT *, sum(qty) OVER (ORDER BY ordinal) AS upto FROM ordered"
VALUED_PREFIX = """SELECT *, sum(qty) OVER (ORDER BY sort_key COLLATE "C",ordinal) AS upto,
                              sum(booked) OVER () AS full_book, row_number() OVER (ORDER BY sort_key COLLATE "C",ordinal) AS rank
                    FROM ordered"""
GROUPS = """SELECT line_source,account,dimensions,min(ordinal) AS first_order,sum(qty) AS qty,
                           sum(div(cents*upto,quantity)-div(cents*(upto-qty),quantity)) AS share,
                           bool_and(qty>0 AND booked=0 AND account ~ '^90[.]4([.]|$)'"""
VALUED_GROUPS = """SELECT line_source,account,dimensions,min(rank) AS first_order,sum(qty) AS qty,
                           sum(booked) AS book,
                           sum(div((full_book+cents)*upto,quantity)-div((full_book+cents)*(upto-qty),quantity)) AS share,
                           bool_and(qty>0 AND booked>=0 AND (node ? 'priced' OR booked=0)
                                    AND booked=div(full_book*upto,quantity)-div(full_book*(upto-qty),quantity)
                                    AND account ~ '^90[.]4([.]|$)'"""
GROUP_OUTPUT = """SELECT line_source,sum(qty) AS qty,sum(share) AS share,bool_and(verified IS TRUE) AS verified,
                       jsonb_agg(jsonb_build_object('account',account,'dimensions',dimensions,
                            'adjusted_cents',share) ORDER BY first_order) AS allocations"""
VALUED_OUTPUT = """SELECT line_source,sum(qty) AS qty,sum(share) AS share,sum(book) AS book,
                       bool_and(verified IS TRUE) AS verified,
                       jsonb_agg(jsonb_build_object('account',account,'dimensions',dimensions,'original_cents',book,
                            'adjusted_cents',share) ORDER BY first_order) AS allocations"""
RETURN_BOUNDARY = "after_cents := accounting.round_itemized_cost(part.share,consumed,part.qty);"
VALUED_BOUNDARY = """after_cents := accounting.round_itemized_cost(part.share,consumed,part.qty)
                                   -accounting.round_itemized_cost(part.book,consumed,part.qty);
                    IF after_cents<before_cents THEN
                        RAISE EXCEPTION 'Return freight with decreasing cumulative cents requires a signed return rule';
                    END IF;"""
RETAINED = """(original->>'adjusted_cents')::numeric-(used->>'amount_cents')::numeric)"""
VALUED_RETAINED = """(original->>'adjusted_cents')::numeric-(used->>'amount_cents')::numeric
                                -(original->>'original_cents')::numeric+(previous->>'amount_cents')::numeric)"""
USED = "                        ORDER BY n\n                    LOOP"
ORIGINAL_USED = """                        JOIN jsonb_array_elements(accounting.split_return_group_boundary(
                            part.allocations,consumed,part.qty,'original_cents'
                        )) WITH ORDINALITY b(previous,n) USING (n)
                        ORDER BY n
                    LOOP"""
TAIL = "'cents',part.share-before_cents,"
CLEAN_ALLOCATION = "retained||jsonb_build_array(allocation-'adjusted_cents')"
INVENTORY = """        FROM jsonb_array_elements(projected) item WHERE item->>'kind'='stock' AND (item->>'cents')::numeric<>0"""
ROWS = "    WITH sales AS ("
REQUIRE_STOCK = """    IF EXISTS (
      SELECT 1 FROM jsonb_array_elements(projected) item
      WHERE item->>'kind'='stock' AND (item->>'cents')::numeric<>0
        AND accounting.read_monetary_return_fifo_source(org,(item->>'id')::integer,cutoff,before_entry) IS NULL
        AND accounting.read_quantity_return_fifo_source(org,(item->>'id')::integer,cutoff,before_entry) IS NULL
    ) THEN RAISE EXCEPTION 'A second freight on a valued quantity-only return needs a separate valuation rule'; END IF;
    IF EXISTS (
      SELECT 1 FROM accounting.late_pool_package p
      JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=p.organization_id
      CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'destinations') d
      JOIN jsonb_array_elements(current_history->'history') event
        ON event ? 'priced' AND event->'id'=d->'identity' AND event->'dimensions'=d->'inventory_dimensions'
      WHERE p.organization_id=org AND (before_entry IS NULL OR e.id<before_entry)
        AND d->>'kind'='shipment_split' AND d ? 'return_origin_shipment_id'
        AND (d->>'delta_byn')::numeric<>0
    ) THEN RAISE EXCEPTION 'A further expense on this priced sale requires its adjusted cost history'; END IF;
"""
INVENTORY_ROUTE = """        FROM jsonb_array_elements(projected) item
        WHERE item->>'kind'='stock' AND (item->>'cents')::numeric<>0
          AND accounting.read_monetary_return_fifo_source(org,(item->>'id')::integer,cutoff,before_entry) IS NULL
        UNION ALL
        SELECT jsonb_build_object('kind','inventory','account',money.source->'account_code',
            'dimensions',money.source->'inventory_dimensions','source_entry_id',money.source->'entry_id',
            'source_line_id',money.source->'line_id','monetary_admission_line_id',item->'id',
            'return_origin_shipment_id',shipment_key,'delta_byn',((item->>'cents')::numeric*0.01)::numeric(20,2)::text)
        FROM jsonb_array_elements(projected) item CROSS JOIN LATERAL (
            SELECT accounting.read_monetary_return_fifo_source(org,(item->>'id')::integer,cutoff,before_entry) AS source
        ) money WHERE item->>'kind'='stock' AND (item->>'cents')::numeric<>0 AND money.source IS NOT NULL"""
REPLAY_RETURN = "  ) THEN RAISE EXCEPTION 'Valued return with subsequent expense requires verified cost replay'; END IF;"
ROUTED_RETURN = """  ) OR EXISTS (
    SELECT 1 FROM accounting.late_pool_package p
    JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=p.organization_id
    CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'destinations') d
    WHERE p.organization_id=target_org AND e.posting_date<=cutoff AND e.id<before_entry
      AND d->>'kind'='shipment_split' AND (d->>'identity')::integer=shipment_key
      AND d ? 'return_origin_shipment_id' AND d->'inventory_dimensions'=inventory_dimensions
  ) THEN RAISE EXCEPTION 'Valued return with subsequent expense requires verified cost replay'; END IF;"""


def _patch(*, reverse=False):
    for function, pairs in (
        (DISPOSITION, [(STOCK_END, MONETARY_STOCK + STOCK_END), (ZERO_RESALE, VALUED_RESALE),
                       (RETURN_END, MONETARY_RETURN + RETURN_END), (READ_STOCK, READ_EITHER),
                       (HISTORY_ORDER, HISTORY_PRICED)]),
        (DISTRIBUTION, [(BOOKED, BOOKED_CENTS), (PREFIX, VALUED_PREFIX), (GROUPS, VALUED_GROUPS),
                        (GROUP_OUTPUT, VALUED_OUTPUT), (RETURN_BOUNDARY, VALUED_BOUNDARY),
                        (RETAINED, VALUED_RETAINED), (USED, ORIGINAL_USED),
                        (TAIL, "'cents',part.share-part.book-before_cents,"),
                        (CLEAN_ALLOCATION, "retained||jsonb_build_array(allocation-ARRAY['original_cents','adjusted_cents'])")]),
        (ROUTING, [(ROWS, REQUIRE_STOCK + ROWS), (INVENTORY, INVENTORY_ROUTE)]),
        (RETURN_GROUPS, [(REPLAY_RETURN, ROUTED_RETURN)]),
    ):
        _edit(function, pairs, reverse=reverse)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
        _patch()


def downgrade():
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $guard$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Monetary return freight downgrade requires read committed isolation';
        END IF;
      END $guard$;
      LOCK TABLE accounting.late_pool_package IN ACCESS EXCLUSIVE MODE;
      DO $guard$ BEGIN
        IF EXISTS (
            SELECT 1 FROM accounting.late_pool_package p
            CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'destinations') d
            WHERE d ? 'monetary_admission_line_id' OR (
              d->>'kind'='shipment_split' AND d ? 'return_origin_shipment_id' AND EXISTS (
                SELECT 1 FROM accounting.shipment_accounting_receipt s
                CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c
                WHERE s.organization_id=p.organization_id AND s.id=(d->>'identity')::integer
                  AND c->'inventory_dimensions'=d->'inventory_dimensions'
                  AND (c->'return_quantity_origin') ? 'freight_value_line_id'
              )
            )
        ) OR EXISTS (
            -- A priced branch can receive zero cents while another branch
            -- retains the rounded share. Its archived proof still uses 0364.
            SELECT 1 FROM accounting.late_pool_package p
            JOIN accounting.entry e ON e.id=p.late_entry_id AND e.organization_id=p.organization_id
            CROSS JOIN LATERAL jsonb_array_elements(p.calculation->'pools') pool
            CROSS JOIN LATERAL jsonb_array_elements(pool->'movements') move
            WHERE move->>'quantity_only'='true' AND EXISTS (
              SELECT 1 FROM jsonb_array_elements(p.calculation->'destinations') d
              WHERE d->'return_origin_shipment_id'=move->'receipt_id'
            )
            AND accounting.quantity_shipment_disposition(p.organization_id,(move->>'receipt_id')::integer,
              (move#>>'{baseline,layers,0,source_entry_id}')::integer,
              (move#>>'{baseline,layers,0,source_line_id}')::integer,e.posting_date,e.id)
                @? '$.history[*] ? (@.priced == true)'
        ) THEN RAISE EXCEPTION 'Cannot downgrade with posted monetary return freight'; END IF;
      END $guard$;
    """)
    _patch(reverse=True)
    op.execute("DROP TRIGGER require_current_monetary_freight_stock ON accounting.late_pool_package")
    op.execute("DROP FUNCTION accounting.require_current_monetary_freight_stock()")
    op.execute("DROP FUNCTION accounting.unconsumed_monetary_freight_stock(integer,integer,date,integer)")
    op.execute("DROP FUNCTION accounting.verify_monetary_freight_return(integer,integer,integer,integer,jsonb,text)")
