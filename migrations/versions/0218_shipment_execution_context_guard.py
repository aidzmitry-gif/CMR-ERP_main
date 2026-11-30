"""Pin the G15 v2 shipment execution-context validation without rewriting history."""

import sqlalchemy as sa
from alembic import op

revision = "0218"
down_revision = "0217"
branch_labels = None
depends_on = None

# Frozen pre-0218 function source, copied from the reviewed 0208 installation.
# The old legacy-parent branch and all origin/hash/lineage checks remain byte-for-byte.
_PRE_0218_FUNCTION = r"""
CREATE FUNCTION wms.native_origin_validate_package(p_kind text, p_id integer) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE p record; r wms.invoice_reservation; snap jsonb; cmd jsonb; data jsonb; expected jsonb;
  line record; a jsonb; saved jsonb; base jsonb; result_lines jsonb:='[]'; requested jsonb;
  b wms.reservation_version; v wms.reservation_version; m wms.stock_movement; native boolean;
BEGIN
  SELECT * INTO p FROM (
    SELECT 'shipment'::text kind,id,organization_id,document_id,source_key,request_hash,digest,snapshot::jsonb snapshot,actor
      FROM wms.physical_shipment_act
    UNION ALL SELECT 'full',id,organization_id,document_id,source_key,request_hash,digest,snapshot::jsonb,actor
      FROM wms.invoice_reservation_release
    UNION ALL SELECT 'remainder',id,organization_id,document_id,source_key,request_hash,digest,snapshot::jsonb,actor
      FROM wms.invoice_remainder_release
  ) packages WHERE kind=p_kind AND id=p_id;
  PERFORM wms.native_origin_require(p.id IS NOT NULL,'Native origin package is missing');
  SELECT * INTO r FROM wms.invoice_reservation WHERE document_id=p.document_id;
  native:=wms.native_origin_validate_reservation(p.document_id);
  snap:=p.snapshot;
  IF NOT native THEN
    PERFORM wms.native_origin_require(NOT snap ?| ARRAY['origin_policy','command_digest','command']
      AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(snap->'lines') e WHERE e ?| ARRAY['origin_slices','warehouse_id']),
      'Legacy package cannot carry native origin fields');
    RETURN;
  END IF;
  cmd:=snap->'command'; data:=cmd->'data';
  PERFORM wms.native_origin_require(p.organization_id=r.organization_id
    AND snap->'organization_id'=to_jsonb(p.organization_id) AND snap->'document_id'=to_jsonb(p.document_id)
    AND snap->>'reservation_digest'=r.digest AND snap->>'actor'=p.actor
    AND snap->'origin_policy'=r.snapshot::jsonb->'origin_policy'
    AND p.digest=accounting.financial_sha(snap) AND p.request_hash=accounting.financial_sha(cmd)
    AND snap->>'command_digest'=p.request_hash AND jsonb_typeof(data)='object'
    AND data->>'source_key'=p.source_key AND data->'evidence'=snap->'evidence'
    AND jsonb_typeof(snap->'lines')='array' AND jsonb_array_length(snap->'lines')>0,
    'Native origin package identity, full digest or command digest changed');
  expected:=jsonb_build_object('organization_id',r.organization_id,'document_id',r.document_id,
    CASE WHEN p_kind='full' THEN 'version' ELSE 'document_version' END,r.snapshot::jsonb->'version',
    'content_sha256',r.snapshot::jsonb->'content_sha256','origin_policy',r.snapshot::jsonb->'origin_policy','data',data);
  IF p_kind='shipment' THEN expected:=expected||jsonb_build_object('execution_mode',snap->'execution_mode'); END IF;
  PERFORM wms.native_origin_require(cmd=expected,'Native origin command scope changed');
  IF p_kind='full' THEN
    PERFORM wms.native_origin_require(wms.native_origin_keys(data,ARRAY['source_key','expected_reservation_digest',
      'expected_remaining_digest','fulfillment_review_id','fulfillment_review_digest','evidence'])
      AND data->>'expected_reservation_digest'=r.digest
      AND data->>'expected_remaining_digest'=accounting.financial_sha(snap->'before')
      AND snap->'document_version'=r.snapshot::jsonb->'version'
      AND snap->'content_sha256'=r.snapshot::jsonb->'content_sha256',
      'Native full cancellation command is inconsistent');
  ELSE
    PERFORM wms.native_origin_require(data->'expected_version'=r.snapshot::jsonb->'version'
      AND data->'expected_content_sha256'=r.snapshot::jsonb->'content_sha256'
      AND snap->>'source_key'=p.source_key AND snap->>'request_hash'=p.request_hash,
      'Native origin child command identity changed');
    IF p_kind='shipment' THEN
      PERFORM wms.native_origin_require(wms.native_origin_keys(data,ARRAY['source_key','expected_version',
        'expected_content_sha256','expected_reservation_digest','expected_remaining_digest','expected_physical_digest',
        'operation_date','evidence','lines']) AND data->>'expected_reservation_digest'=r.digest
        AND data->>'expected_remaining_digest'=accounting.financial_sha(snap->'before')
        AND data->>'expected_physical_digest'=accounting.financial_sha(snap->'physical')
        AND data->'operation_date'=snap->'operation_date'
        AND snap->'document_version'=r.snapshot::jsonb->'version'
        AND snap->'content_sha256'=r.snapshot::jsonb->'content_sha256'
        AND snap->>'kind'='internal_physical_shipment' AND snap->>'execution_mode' IN ('wms','document')
        AND jsonb_typeof(data->'lines')='array',
        'Native shipment command is inconsistent');
      PERFORM wms.native_origin_require(EXISTS(SELECT 1 FROM wms.physical_shipment_act x WHERE x.id=p_id
        AND x.document_version=(snap->>'document_version')::integer AND x.content_sha256=snap->>'content_sha256'
        AND x.reservation_digest=r.digest AND x.operation_date::text=snap->>'operation_date'),
        'Native shipment typed header differs from snapshot');
    ELSE
      PERFORM wms.native_origin_require(wms.native_origin_keys(data,ARRAY['source_key','expected_version',
        'expected_content_sha256','expected_basis_digest','evidence'])
        AND data->>'expected_basis_digest'=accounting.financial_sha(jsonb_build_object('before',snap->'before','acts',snap->'acts')),
        'Native remainder command is inconsistent');
    END IF;
  END IF;
  PERFORM wms.native_origin_validate_before(r.document_id,p_kind,p_id,snap);
  FOR line IN SELECT * FROM (
    SELECT 'shipment'::text kind,l.id,l.source,l.line_no,l.before_id,l.after_id,l.qty,l.movement_id,l.sku_code,l.warehouse
      FROM wms.physical_shipment_line l WHERE p_kind='shipment' AND l.act_id=p_id
    UNION ALL SELECT 'full',l.id,l.source,l.line_no,l.before_id,l.after_id,l.released_qty,NULL,NULL,NULL
      FROM wms.invoice_reservation_release_line l WHERE p_kind='full' AND l.release_id=p_id
    UNION ALL SELECT 'remainder',l.id,l.source,l.line_no,l.before_id,l.after_id,l.qty,NULL,NULL,NULL
      FROM wms.invoice_remainder_release_line l WHERE p_kind='remainder' AND l.release_id=p_id
    ) linked_lines ORDER BY source COLLATE "C"
  LOOP
    SELECT value INTO a FROM jsonb_array_elements(r.snapshot::jsonb->'allocations') WHERE value->>'source'=line.source;
    SELECT value INTO saved FROM jsonb_array_elements(snap->'lines') WHERE value->>'source'=line.source;
    SELECT * INTO b FROM wms.reservation_version WHERE id=line.before_id;
    SELECT * INTO v FROM wms.reservation_version WHERE id=line.after_id;
    PERFORM wms.native_origin_require(a IS NOT NULL AND saved IS NOT NULL AND b.id IS NOT NULL AND v.id IS NOT NULL
      AND line.line_no=(a->>'line_no')::integer AND b.organization_id=r.organization_id AND v.organization_id=r.organization_id
      AND b.source=line.source AND v.source=line.source AND b.sku_code=a->>'sku_code' AND v.sku_code=b.sku_code
      AND b.warehouse=a->>'warehouse' AND v.warehouse=b.warehouse
      AND line.qty>0 AND line.qty<1000000000000 AND v.version=b.version+1 AND b.qty-line.qty=v.qty AND v.qty>=0,
      'Native package line crosses reservation scope or quantity chain');
    IF p_kind='shipment' THEN
      SELECT * INTO m FROM wms.stock_movement WHERE id=line.movement_id;
      PERFORM wms.native_origin_require(m.id IS NOT NULL AND m.organization_id=r.organization_id
        AND m.warehouse=b.warehouse AND m.sku_code=b.sku_code AND line.warehouse=b.warehouse AND line.sku_code=b.sku_code
        AND m.kind='out' AND m.reason='shipment' AND m.qty=line.qty AND m.receipt_line_id IS NULL
        AND m.doc_ref='physical-act:'||p_id::text
        AND snap->>'execution_mode'=CASE WHEN (r.execution_modes::jsonb->>b.warehouse)::boolean THEN 'wms' ELSE 'document' END,
        'Native shipment movement or execution mode differs from package');
      base:=jsonb_build_object('source',line.source,'line_no',line.line_no,'sku_code',b.sku_code,'warehouse',b.warehouse,
        'qty',line.qty::numeric(14,2)::text,'before_id',b.id,'after_id',v.id,'movement_id',m.id);
    ELSIF p_kind='full' THEN
      PERFORM wms.native_origin_require(b.version=1 AND v.version=2 AND v.qty=0,'Native full cancellation must release initial reservation');
      base:=jsonb_build_object('source',line.source,'line_no',line.line_no,'sku_code',b.sku_code,'warehouse',b.warehouse,
        'before_id',b.id,'before_version',b.version,'before_qty',b.qty::numeric(14,2)::text,
        'after_id',v.id,'after_version',v.version,'after_qty','0.00','released_qty',line.qty::numeric(14,2)::text);
    ELSE
      PERFORM wms.native_origin_require(v.qty=0,'Native remainder must release every selected remainder');
      base:=jsonb_build_object('source',line.source,'line_no',line.line_no,'qty',line.qty::numeric(14,2)::text,
        'before_id',b.id,'after_id',v.id);
    END IF;
    IF a ? 'origin_slices' THEN
      PERFORM wms.native_origin_require(saved->'warehouse_id'=a->'warehouse_id','Native package warehouse ID changed');
      PERFORM wms.native_origin_validate_slices(saved->'origin_slices',line.qty,r.organization_id,
        (a->>'warehouse_id')::integer,a->>'warehouse',a->>'sku_code');
      base:=base||jsonb_build_object('warehouse_id',a->'warehouse_id','origin_slices',saved->'origin_slices');
    END IF;
    PERFORM wms.native_origin_require(saved=base,'Native package line snapshot differs from its typed links');
    PERFORM wms.native_origin_require(EXISTS(SELECT 1 FROM jsonb_array_elements(snap->'before'->'versions') e
      WHERE e->>'source'=line.source AND e->'id'=to_jsonb(b.id)), 'Native package consumed a stale reservation version');
    IF p_kind='shipment' THEN
      requested:=jsonb_build_object('line_no',line.line_no,'warehouse',b.warehouse,'qty',line.qty::numeric(14,2)::text);
      IF a ? 'origin_slices' THEN requested:=requested||jsonb_build_object('origin_slices',saved->'origin_slices'); END IF;
      PERFORM wms.native_origin_require((SELECT count(*) FROM jsonb_array_elements(data->'lines') e WHERE e=requested)=1,
        'Native shipment command line differs from package');
    ELSIF a ? 'origin_slices' THEN
      PERFORM wms.native_origin_require(EXISTS(SELECT 1 FROM jsonb_array_elements(snap->'before'->'origin_remaining') e
        WHERE e->>'source'=line.source AND e->'slices'=saved->'origin_slices'),
        'Native cancellation did not release exactly the remaining origin slices');
    END IF;
    result_lines:=result_lines||jsonb_build_array(base);
  END LOOP;
  PERFORM wms.native_origin_require(snap->'lines'=result_lines AND jsonb_array_length(result_lines)>0,
    'Native package has missing, duplicate, reordered or extra lines');
  IF p_kind='shipment' THEN
    PERFORM wms.native_origin_require(jsonb_array_length(data->'lines')=jsonb_array_length(result_lines),
      'Native shipment command contains extra lines');
  ELSE
    PERFORM wms.native_origin_require((SELECT count(*) FROM jsonb_array_elements(snap->'before'->'versions') e
      WHERE (e->>'qty')::numeric>0)=jsonb_array_length(result_lines),
      'Native cancellation omitted a positive remainder');
  END IF;
END $$;
"""

_OLD_KEY_CALL = """wms.native_origin_keys(data,ARRAY['source_key','expected_version',
        'expected_content_sha256','expected_reservation_digest','expected_remaining_digest','expected_physical_digest',
        'operation_date','evidence','lines'])"""
_NEW_KEY_CALL = _OLD_KEY_CALL.replace("'lines'])", "'lines','execution_context'])")
_CONTEXT_GUARD = """      IF data ? 'execution_context' THEN
        PERFORM wms.native_origin_require(
        wms.native_origin_keys(data->'execution_context',ARRAY[
          'version','expected_principal','installation_revision','installation_request_id','organization_unp'])
        AND wms.native_origin_id(data->'execution_context'->'version')=2
        AND CASE WHEN jsonb_typeof(data->'execution_context'->'expected_principal')='string'
          AND data->'execution_context'->>'expected_principal' ~ '^app_user:[1-9][0-9]{0,9}$'
          THEN split_part(data->'execution_context'->>'expected_principal',':',2)::numeric<=2147483647
          ELSE false END
        AND wms.native_origin_id(data->'execution_context'->'installation_revision')>0
        AND jsonb_typeof(data->'execution_context'->'installation_request_id')='string'
        AND length(data->'execution_context'->>'installation_request_id') BETWEEN 1 AND 36
        AND jsonb_typeof(data->'execution_context'->'organization_unp')='string'
        AND length(data->'execution_context'->>'organization_unp') BETWEEN 1 AND 9,
        'Native shipment execution context is invalid');
      END IF;
"""
_PACKAGE_TABLES = (
    "wms.invoice_reservation",
    "wms.physical_shipment_act",
    "wms.invoice_reservation_release",
    "wms.invoice_remainder_release",
)


def _replace_function(source, *, context):
    if source.count(_OLD_KEY_CALL) != 1:
        raise RuntimeError("Pinned native shipment command key list changed")
    if context:
        # Exact pre-0218 native commands remain valid. New commands must carry
        # exactly the v2 context key set, which is validated immediately below.
        dual_shape = f"({_OLD_KEY_CALL} OR {_NEW_KEY_CALL})"
        source = source.replace(_OLD_KEY_CALL, dual_shape, 1)
    anchor = "        'Native shipment command is inconsistent');"
    if source.count(anchor) != 1:
        raise RuntimeError("Pinned native shipment validation anchor changed")
    if context:
        source = source.replace(anchor, anchor + "\n" + _CONTEXT_GUARD.rstrip(), 1)
    return source.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def upgrade():
    op.execute(_replace_function(_PRE_0218_FUNCTION, context=True))


def downgrade():
    connection = op.get_bind()
    if connection.exec_driver_sql("SHOW transaction_isolation").scalar_one() != "read committed":
        raise RuntimeError("Shipment context downgrade requires read committed isolation")
    connection.exec_driver_sql(
        "LOCK TABLE " + ", ".join(_PACKAGE_TABLES) + " IN ACCESS EXCLUSIVE MODE"
    )
    # ACCESS EXCLUSIVE blocks concurrent shipment/release inserts until this
    # scan and function replacement commit. Preserve even malformed context history.
    has_context = connection.execute(sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM (
                SELECT snapshot::jsonb AS snap FROM wms.physical_shipment_act
                UNION ALL SELECT snapshot::jsonb FROM wms.invoice_reservation_release
                UNION ALL SELECT snapshot::jsonb FROM wms.invoice_remainder_release
            ) packages
            WHERE COALESCE(snap->'command'->'data' ? 'execution_context', false)
        )
    """)).scalar_one()
    if has_context:
        raise RuntimeError("Shipment execution-context history must be preserved; refusing downgrade")
    op.execute(_replace_function(_PRE_0218_FUNCTION, context=False))
