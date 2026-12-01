"""Include the registered paths needed to allocate freight by physical sale line."""

from alembic import op

revision = "0358"
down_revision = "0357"
branch_labels = None
depends_on = None

MARKER = "               'sold_quantity',coalesce(sum(remaining_quantity) FILTER (WHERE kind='sale'),0),"
HISTORY = """               'account',(SELECT origin->>'account' FROM root LIMIT 1),
               'history',jsonb_agg(jsonb_build_object(
                   'kind',kind,'id',id,'bucket',bucket,'parent_kind',parent_kind,'parent_id',parent_id,
                   'parent_bucket',parent_bucket,'quantity',quantity::text,'remaining',remaining_quantity::text,
                   'dimensions',dimensions,'token',token,'date',on_date,'line_source',
                   CASE WHEN kind='return' THEN (
                       SELECT l.line_source FROM accounting.shipment_return_accounting_line l WHERE l.id=remaining.id
                   ) END
               ) ORDER BY token,kind,id,bucket),
"""


def _apply(old, new):
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute(f"""
      DO $patch$
      DECLARE body text := pg_get_functiondef(
          'accounting.quantity_shipment_disposition(integer,integer,integer,integer,date,integer)'::regprocedure);
      BEGIN
        IF cardinality(string_to_array(body,$old${old}$old$))<>2 THEN
          RAISE EXCEPTION 'Unexpected shipment disposition reader';
        END IF;
        EXECUTE replace(body,$old${old}$old$,$new${new}$new$);
      END $patch$;
    """)


def upgrade():
    _apply(MARKER, HISTORY + MARKER)


def downgrade():
    _apply(HISTORY + MARKER, MARKER)
