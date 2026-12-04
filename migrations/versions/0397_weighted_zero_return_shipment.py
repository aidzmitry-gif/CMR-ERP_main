"""Authenticate weighted-average issues from admitted zero-cost return stock."""

from pathlib import Path

from alembic import op

revision = "0397"
down_revision = "0396"
branch_labels = None
depends_on = None

WEIGHTED_VERIFIER = "accounting.validate_weighted_shipment_costs(integer)"
LAYER_SOURCE_GUARD = """         OR (layer->>'source_entry_id')::integer IS NULL
         OR (layer->>'source_line_id')::integer IS NULL THEN"""
LAYER_SOURCE_GUARD_WITH_ZERO_RETURN = """         OR (layer ? 'origin_kind' AND layer->>'origin_kind' IS DISTINCT FROM 'weighted_zero_return')
         OR (layer->>'origin_kind'='weighted_zero_return' AND (
           layer->'source_entry_id' IS DISTINCT FROM 'null'::jsonb
           OR layer->'source_line_id' IS DISTINCT FROM 'null'::jsonb
           OR nullif(layer->>'return_admission_line_id','')::integer IS NULL
           OR nullif(layer->>'registration_token','')::integer IS NULL
           OR (layer->>'registration_token')::integer<=0
           OR nullif(layer->>'posting_date','')::date IS NULL
         ))
         OR (layer->>'origin_kind' IS DISTINCT FROM 'weighted_zero_return' AND (
           (layer->>'source_entry_id')::integer IS NULL
           OR (layer->>'source_line_id')::integer IS NULL
         )) THEN"""

RETURN_ACQUISITION_BRANCH = """      IF cost#>>'{acquisition,kind}'='customer_return' THEN"""
WEIGHTED_ZERO_RETURN_BRANCH = """      IF layer->>'origin_kind'='weighted_zero_return' THEN
        proof := accounting.weighted_zero_return_shipment_source(
          r.organization_id,(layer->>'return_admission_line_id')::integer,posting_day,r.anchor_entry_id);
        IF proof IS NULL
           OR proof->>'kind' IS DISTINCT FROM 'weighted_zero_return'
           OR proof->>'admission_line_id' IS DISTINCT FROM layer->>'return_admission_line_id'
           OR proof->>'registration_token' IS DISTINCT FROM layer->>'registration_token'
           OR proof->>'posting_date' IS DISTINCT FROM layer->>'posting_date'
           OR proof->>'account' IS DISTINCT FROM bucket.account
           OR proof->'inventory_dimensions' IS DISTINCT FROM cost->'inventory_dimensions'
           OR proof->'source_entry_id' IS DISTINCT FROM 'null'::jsonb
           OR proof->'source_line_id' IS DISTINCT FROM 'null'::jsonb
           OR proof->>'admission_id' IS DISTINCT FROM cost#>>'{acquisition,admission_id}'
           OR proof->>'admission_line_id' IS DISTINCT FROM cost#>>'{acquisition,admission_line_id}'
           OR proof->>'quality_line_id' IS DISTINCT FROM cost#>>'{acquisition,quality_line_id}'
           OR proof->>'accounting_receipt_id' IS DISTINCT FROM cost#>>'{acquisition,accounting_receipt_id}'
           OR cost#>>'{acquisition,kind}' IS DISTINCT FROM 'customer_return'
           OR cost#>'{acquisition,accounting_line_id}' IS DISTINCT FROM 'null'::jsonb
           OR proof->>'receipt_line_id' IS DISTINCT FROM cost#>>'{warehouse_sources,0,receipt_line_id}'
           OR proof->>'source_movement_id' IS DISTINCT FROM cost#>>'{warehouse_sources,0,source_movement_id}'
           OR (proof->>'quantity')::numeric IS DISTINCT FROM
               (proof->>'available_quantity')::numeric+(proof->>'consumed_quantity')::numeric
           OR bucket.quantity>(proof->>'available_quantity')::numeric
           OR (SELECT count(*) FROM jsonb_array_elements(cost->'warehouse_sources') source
               WHERE source->>'receipt_line_id' IS DISTINCT FROM proof->>'receipt_line_id'
                  OR source->>'source_movement_id' IS DISTINCT FROM proof->>'source_movement_id')>0
           OR NOT EXISTS (
             SELECT 1 FROM accounting.quantity_return_act_slices(
               r.organization_id,(r.snapshot::jsonb#>>'{act,act_id}')::integer,proof->'physical_origin') s
             HAVING bool_and(s.exact_origin IS TRUE) AND sum(s.quantity)=bucket.quantity
                AND count(*)=count(DISTINCT s.line_source)
           ) THEN
          RAISE EXCEPTION 'Weighted zero-return shipment source is not independently verified';
        END IF;
      ELSIF cost#>>'{acquisition,kind}'='customer_return' THEN"""

LOT_BALANCE_CHECK = """      IF bucket.quantity > (
        SELECT coalesce(sum(CASE WHEN l.side='debit' THEN l.quantity ELSE -l.quantity END),0)
        FROM accounting.line l
        JOIN accounting.entry e ON e.id=l.entry_id
        WHERE e.organization_id=r.organization_id AND e.id<r.anchor_entry_id AND e.posting_date<=posting_day
          AND l.account_code=bucket.account AND l.dimensions::jsonb=cost->'inventory_dimensions'
      ) THEN
        RAISE EXCEPTION 'Weighted shipment exceeds the book quantity of its physical lot';
      END IF;"""
LOT_BALANCE_CHECK_WITH_ZERO_RETURN = """      IF layer->>'origin_kind'='weighted_zero_return' THEN
        IF bucket.quantity>(proof->>'available_quantity')::numeric THEN
          RAISE EXCEPTION 'Weighted shipment exceeds the authenticated zero-return lot quantity';
        END IF;
      ELSIF bucket.quantity > (
        SELECT coalesce(sum(CASE WHEN l.side='debit' THEN l.quantity ELSE -l.quantity END),0)
        FROM accounting.line l
        JOIN accounting.entry e ON e.id=l.entry_id
        WHERE e.organization_id=r.organization_id AND e.id<r.anchor_entry_id AND e.posting_date<=posting_day
          AND l.account_code=bucket.account AND l.dimensions::jsonb=cost->'inventory_dimensions'
      ) THEN
        RAISE EXCEPTION 'Weighted shipment exceeds the book quantity of its physical lot';
      END IF;"""

CHRONOLOGICAL_SOURCE_LOOP = """      SELECT c.value AS weighted_cost
      FROM jsonb_array_elements(r.snapshot::jsonb->'costs') c(value)
      CROSS JOIN LATERAL jsonb_array_elements(c.value->'inventory_layers') s(value)
      JOIN accounting.line l ON l.id=(s.value->>'source_line_id')::integer
        AND l.entry_id=(s.value->>'source_entry_id')::integer
      JOIN accounting.entry e ON e.id=l.entry_id
      WHERE c.value->>'account'=pool.account
        AND c.value->'inventory_dimensions'->>'warehouse'=pool.warehouse
        AND c.value->'inventory_dimensions'->>'sku'=pool.sku_code
        AND e.organization_id=r.organization_id
      ORDER BY e.posting_date,e.id,l.id"""
CHRONOLOGICAL_SOURCE_LOOP_WITH_ZERO_RETURN = """      SELECT source.weighted_cost
      FROM (
        SELECT c.value AS weighted_cost,e.posting_date AS sort_date,e.id AS sort_token,l.id AS sort_source
        FROM jsonb_array_elements(r.snapshot::jsonb->'costs') c(value)
        CROSS JOIN LATERAL jsonb_array_elements(c.value->'inventory_layers') s(value)
        JOIN accounting.line l ON l.id=(s.value->>'source_line_id')::integer
          AND l.entry_id=(s.value->>'source_entry_id')::integer
        JOIN accounting.entry e ON e.id=l.entry_id
        WHERE c.value->>'account'=pool.account
          AND c.value->'inventory_dimensions'->>'warehouse'=pool.warehouse
          AND c.value->'inventory_dimensions'->>'sku'=pool.sku_code
          AND e.organization_id=r.organization_id
          AND s.value->>'origin_kind' IS DISTINCT FROM 'weighted_zero_return'
        UNION ALL
        SELECT c.value AS weighted_cost,(source_proof->>'posting_date')::date AS sort_date,
          (source_proof->>'registration_token')::integer AS sort_token,
          (source_proof->>'admission_line_id')::integer AS sort_source
        FROM jsonb_array_elements(r.snapshot::jsonb->'costs') c(value)
        CROSS JOIN LATERAL jsonb_array_elements(c.value->'inventory_layers') s(value)
        CROSS JOIN LATERAL accounting.weighted_zero_return_shipment_source(
          r.organization_id,(s.value->>'return_admission_line_id')::integer,posting_day,r.anchor_entry_id
        ) source_proof
        WHERE c.value->>'account'=pool.account
          AND c.value->'inventory_dimensions'->>'warehouse'=pool.warehouse
          AND c.value->'inventory_dimensions'->>'sku'=pool.sku_code
          AND s.value->>'origin_kind'='weighted_zero_return'
      ) source
      ORDER BY source.sort_date,source.sort_token,source.sort_source"""

FREIGHT_RETURN_SOURCES = "accounting.weighted_freight_return_sources(integer,integer,text,text,jsonb,date,integer,integer,integer)"
FREIGHT_RETURN_CALL = "  sources := accounting.weighted_freight_return_lot_sources(org,shipment_id,line_source,inventory_code,"
FREIGHT_RETURN_GUARD = """  IF EXISTS (
    SELECT 1 FROM accounting.shipment_accounting_receipt s
    CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c(value)
    CROSS JOIN LATERAL jsonb_array_elements(c.value->'inventory_layers') layer(value)
    CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb#>'{act,snapshot,lines}') physical(value)
    CROSS JOIN LATERAL jsonb_array_elements(coalesce(physical.value->'origin_slices','[]'::jsonb)) slice(value)
    JOIN wms.receipt_line incoming ON incoming.id=(slice.value->>'receipt_line_id')::integer
    WHERE s.id=shipment_id AND s.organization_id=org AND c.value->>'account'=inventory_code
      AND c.value->'inventory_dimensions'=inventory_dimensions
      AND layer.value->>'origin_kind'='weighted_zero_return'
      AND physical.value->>'source'=line_source
      AND physical.value->>'warehouse'=inventory_dimensions->>'warehouse'
      AND physical.value->>'sku_code'=inventory_dimensions->>'sku'
      AND incoming.id=wms_line AND incoming.batch_ref=inventory_dimensions->>'lot'
      AND (slice.value->>'source_movement_id')::integer=incoming_movement
  ) THEN RAISE EXCEPTION 'Weighted return from a zero-cost return layer needs an authenticated freight proof'; END IF;
""" + FREIGHT_RETURN_CALL

REVERSAL_RETURN_SOURCES = "accounting.weighted_reversal_return_sources(integer,integer,text,text,jsonb,date,integer,integer,integer)"
REVERSAL_RETURN_SELECT = "    SELECT * INTO STRICT r FROM accounting.shipment_accounting_receipt"
REVERSAL_RETURN_GUARD = """    IF EXISTS (
        SELECT 1 FROM accounting.shipment_accounting_receipt s
        CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c(value)
        CROSS JOIN LATERAL jsonb_array_elements(c.value->'inventory_layers') layer(value)
        CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb#>'{act,snapshot,lines}') physical(value)
        CROSS JOIN LATERAL jsonb_array_elements(coalesce(physical.value->'origin_slices','[]'::jsonb)) slice(value)
        JOIN wms.receipt_line incoming ON incoming.id=(slice.value->>'receipt_line_id')::integer
        WHERE s.id=shipment_id AND s.organization_id=org AND c.value->>'account'=inventory_code
          AND c.value->'inventory_dimensions'=inventory_dimensions
          AND layer.value->>'origin_kind'='weighted_zero_return'
          AND physical.value->>'source'=line_source
          AND physical.value->>'warehouse'=inventory_dimensions->>'warehouse'
          AND physical.value->>'sku_code'=inventory_dimensions->>'sku'
          AND incoming.id=wms_line AND incoming.batch_ref=inventory_dimensions->>'lot'
          AND (slice.value->>'source_movement_id')::integer=incoming_movement
    ) THEN RAISE EXCEPTION 'Weighted return from a zero-cost return layer needs an authenticated reversal proof'; END IF;
""" + REVERSAL_RETURN_SELECT

REVERSAL_SALE = "accounting.weighted_freight_reversal_sale(integer,integer,text,text,text,numeric)"
REVERSAL_SALE_ANCHOR = "    saved := r.snapshot::jsonb;"
REVERSAL_SALE_GUARD = """    saved := r.snapshot::jsonb;
    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements(saved->'costs') c(value)
        CROSS JOIN LATERAL jsonb_array_elements(c.value->'inventory_layers') layer(value)
        WHERE c.value->>'method'='weighted_average' AND c.value->>'account'=inventory_code
          AND c.value#>>'{inventory_dimensions,warehouse}'=site
          AND c.value#>>'{inventory_dimensions,sku}'=product
          AND layer.value->>'origin_kind'='weighted_zero_return'
    ) THEN RAISE EXCEPTION 'Weighted reversal for a zero-cost return layer lacks an authenticated source allocation'; END IF;"""

REPORT_SOURCE = "accounting.read_quantity_return_reporting_source(integer,integer,date,integer)"
REPORT_LOT = "          AND l.dimensions->>'lot'=basis.lot"
REPORT_LOT_WITH_WEIGHTED_CREDIT = REPORT_LOT + """
          AND NOT EXISTS (
            SELECT 1 FROM accounting.verified_weighted_zero_return_credit_lines(
              target_org,basis.admission_line_id,as_of_date,before_token) verified
            WHERE verified.entry_id=e.id AND verified.line_id=l.id
          )"""

WEIGHTED_PURCHASE_RETURN = "accounting.verify_weighted_purchase_return_slices(integer)"
RETURN_SLICE_ORIGIN = "accounting.weighted_zero_slice_return_origin(integer,integer,text,integer,integer,numeric,date,integer)"
ZERO_RETURN_ORIGIN_ANCHOR = "    IF returned_qty IS NULL OR returned_qty<=0 OR cutoff IS NULL THEN RETURN NULL; END IF;"
ZERO_RETURN_ORIGIN_GUARD = """    IF EXISTS (
        SELECT 1 FROM accounting.shipment_accounting_receipt shipment
        JOIN wms.receipt_line incoming ON incoming.id=wms_line
        CROSS JOIN LATERAL jsonb_array_elements(shipment.snapshot::jsonb->'costs') cost(value)
        CROSS JOIN LATERAL jsonb_array_elements(cost.value->'inventory_layers') layer(value)
        CROSS JOIN LATERAL jsonb_array_elements(shipment.snapshot::jsonb#>'{act,snapshot,lines}') physical(value)
        CROSS JOIN LATERAL jsonb_array_elements(coalesce(physical.value->'origin_slices','[]'::jsonb)) slice(value)
        WHERE shipment.id=shipment_id AND shipment.organization_id=org
          AND (before_entry IS NULL OR shipment.anchor_entry_id<before_entry)
          AND (shipment.command->>'posting_date')::date<=cutoff
          AND (shipment.snapshot#>>'{act,snapshot,operation_date}')::date<=cutoff
          AND cost.value->>'method'='weighted_average'
          AND layer.value->>'origin_kind'='weighted_zero_return'
          AND physical.value->>'source'=physical_source
          AND (slice.value->>'receipt_line_id')::integer=wms_line
          AND (slice.value->>'source_movement_id')::integer=incoming_movement
          AND incoming.batch_ref=cost.value#>>'{inventory_dimensions,lot}'
          AND incoming.sku_code=cost.value#>>'{inventory_dimensions,sku}'
          AND physical.value->>'warehouse'=cost.value#>>'{inventory_dimensions,warehouse}'
          AND physical.value->>'sku_code'=cost.value#>>'{inventory_dimensions,sku}'
    ) THEN RAISE EXCEPTION 'Weighted zero-return source has no authenticated monetary customer-return path'; END IF;
""" + ZERO_RETURN_ORIGIN_ANCHOR

PURCHASE_RETURN_GUARD_ANCHOR = "  FOR returned IN"
PURCHASE_RETURN_GUARD = """  IF EXISTS (
    SELECT 1 FROM accounting.shipment_return_accounting_receipt return_header
    JOIN accounting.shipment_accounting_receipt s
      ON s.id=return_header.shipment_receipt_id AND s.organization_id=return_header.organization_id
    JOIN accounting.shipment_return_accounting_line retline ON retline.receipt_id=return_header.id
    CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c(value)
    CROSS JOIN LATERAL jsonb_array_elements(c.value->'inventory_layers') layer(value)
    WHERE return_header.id=receipt_key AND c.value->>'method'='weighted_average'
      AND layer.value->>'origin_kind'='weighted_zero_return'
      AND c.value#>>'{inventory_dimensions,lot}'=retline.original_lot
      AND c.value#>>'{inventory_dimensions,warehouse}'=retline.warehouse
      AND c.value#>>'{inventory_dimensions,sku}'=retline.sku_code
      AND retline.accounting_line_id IS NOT NULL
      AND EXISTS (
        SELECT 1 FROM jsonb_array_elements(s.snapshot::jsonb#>'{act,snapshot,lines}') physical(value)
        CROSS JOIN LATERAL jsonb_array_elements(physical.value->'origin_slices') slice(value)
        WHERE physical.value->>'source'=retline.line_source
          AND (slice.value->>'receipt_line_id')::integer=retline.receipt_line_id
          AND (slice.value->>'source_movement_id')::integer=retline.source_movement_id
      )
  ) THEN RAISE EXCEPTION 'Weighted return from a zero-cost return layer needs an authenticated purchase-return proof'; END IF;
""" + PURCHASE_RETURN_GUARD_ANCHOR


def _patch(function: str, before: str, after: str, *, reverse: bool = False) -> None:
    if reverse:
        before, after = after, before
    op.execute(f"""
      DO $patch$ DECLARE body text := pg_get_functiondef('{function}'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${before}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected weighted zero-return function definition: {function}';
        END IF;
        EXECUTE replace(body,$old${before}$old$,$new${after}$new$);
      END $patch$;
    """)


def _edit(function: str, pairs, *, reverse: bool = False) -> None:
    operations = tuple((new, old) for old, new in reversed(pairs)) if reverse else pairs
    for before, after in operations:
        _patch(function, before, after)


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(Path(__file__).with_suffix(".sql").read_text(encoding="utf-8"))
    _edit(WEIGHTED_VERIFIER, (
        (LAYER_SOURCE_GUARD, LAYER_SOURCE_GUARD_WITH_ZERO_RETURN),
        (RETURN_ACQUISITION_BRANCH, WEIGHTED_ZERO_RETURN_BRANCH),
        (LOT_BALANCE_CHECK, LOT_BALANCE_CHECK_WITH_ZERO_RETURN),
        (CHRONOLOGICAL_SOURCE_LOOP, CHRONOLOGICAL_SOURCE_LOOP_WITH_ZERO_RETURN),
    ))
    _patch(FREIGHT_RETURN_SOURCES, FREIGHT_RETURN_CALL, FREIGHT_RETURN_GUARD)
    _patch(REVERSAL_RETURN_SOURCES, REVERSAL_RETURN_SELECT, REVERSAL_RETURN_GUARD)
    _patch(REVERSAL_SALE, REVERSAL_SALE_ANCHOR, REVERSAL_SALE_GUARD)
    _patch(RETURN_SLICE_ORIGIN, ZERO_RETURN_ORIGIN_ANCHOR, ZERO_RETURN_ORIGIN_GUARD)
    _patch(WEIGHTED_PURCHASE_RETURN, PURCHASE_RETURN_GUARD_ANCHOR, PURCHASE_RETURN_GUARD)
    _patch(REPORT_SOURCE, REPORT_LOT, REPORT_LOT_WITH_WEIGHTED_CREDIT)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("""
      DO $$ BEGIN
        IF current_setting('transaction_isolation')<>'read committed' THEN
          RAISE EXCEPTION 'Weighted zero-return shipment downgrade requires read committed isolation';
        END IF;
      END $$;
      LOCK TABLE accounting.shipment_accounting_receipt IN ACCESS EXCLUSIVE MODE;
      DO $$ BEGIN
        IF EXISTS (
          SELECT 1 FROM accounting.shipment_accounting_receipt s
          CROSS JOIN LATERAL jsonb_array_elements(s.snapshot::jsonb->'costs') c(value)
          CROSS JOIN LATERAL jsonb_array_elements(c.value->'inventory_layers') layer(value)
          WHERE layer.value->>'origin_kind'='weighted_zero_return'
        ) THEN RAISE EXCEPTION 'Cannot downgrade posted weighted zero-return shipments'; END IF;
      END $$;
    """)
    _patch(WEIGHTED_PURCHASE_RETURN, PURCHASE_RETURN_GUARD, PURCHASE_RETURN_GUARD_ANCHOR)
    _patch(RETURN_SLICE_ORIGIN, ZERO_RETURN_ORIGIN_GUARD, ZERO_RETURN_ORIGIN_ANCHOR)
    _patch(REVERSAL_SALE, REVERSAL_SALE_GUARD, REVERSAL_SALE_ANCHOR)
    _patch(REVERSAL_RETURN_SOURCES, REVERSAL_RETURN_GUARD, REVERSAL_RETURN_SELECT)
    _patch(FREIGHT_RETURN_SOURCES, FREIGHT_RETURN_GUARD, FREIGHT_RETURN_CALL)
    _patch(REPORT_SOURCE, REPORT_LOT_WITH_WEIGHTED_CREDIT, REPORT_LOT)
    _edit(WEIGHTED_VERIFIER, (
        (LAYER_SOURCE_GUARD, LAYER_SOURCE_GUARD_WITH_ZERO_RETURN),
        (RETURN_ACQUISITION_BRANCH, WEIGHTED_ZERO_RETURN_BRANCH),
        (LOT_BALANCE_CHECK, LOT_BALANCE_CHECK_WITH_ZERO_RETURN),
        (CHRONOLOGICAL_SOURCE_LOOP, CHRONOLOGICAL_SOURCE_LOOP_WITH_ZERO_RETURN),
    ), reverse=True)
    op.execute("""
      DROP FUNCTION accounting.weighted_zero_return_shipment_source(integer,integer,date,integer);
      DROP FUNCTION accounting.verified_weighted_zero_return_credit_lines(integer,integer,date,integer);
    """)
