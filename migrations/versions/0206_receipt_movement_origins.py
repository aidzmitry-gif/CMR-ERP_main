"""Bind only explicit-QC primary receipt movements to their physical lines."""

import sqlalchemy as sa
from alembic import op

revision = "0206"
down_revision = "0205"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("stock_movement", sa.Column("receipt_line_id", sa.Integer(), nullable=True), schema="wms")
    op.create_foreign_key("fk_stock_movement_receipt_line_id_receipt_line", "stock_movement",
                          "receipt_line", ["receipt_line_id"], ["id"], source_schema="wms",
                          referent_schema="wms")
    op.create_unique_constraint("uq_stock_movement_receipt_line_id", "stock_movement",
                                ["receipt_line_id"], schema="wms")
    op.execute("""
        CREATE FUNCTION wms.guard_receipt_movement_origin_change() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF OLD.receipt_line_id IS NOT NULL OR NEW.receipt_line_id IS NOT NULL THEN
                    RAISE EXCEPTION 'Linked receipt movement is immutable' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;
            IF OLD.receipt_line_id IS NOT NULL THEN
                RAISE EXCEPTION 'Linked receipt movement is immutable' USING ERRCODE = '23514';
            END IF;
            RETURN OLD;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER guard_receipt_movement_origin_change
        BEFORE UPDATE OR DELETE ON wms.stock_movement
        FOR EACH ROW EXECUTE FUNCTION wms.guard_receipt_movement_origin_change()
    """)
    op.execute("""
        CREATE FUNCTION wms.guard_receipt_movement_truncate() RETURNS trigger
        LANGUAGE plpgsql AS $$ BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Receipt movement truncate requires read committed isolation'
                    USING ERRCODE = '23514';
            END IF;
            IF EXISTS (SELECT 1 FROM wms.stock_movement WHERE receipt_line_id IS NOT NULL) THEN
                RAISE EXCEPTION 'Linked receipt movement history cannot be truncated' USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER guard_receipt_movement_truncate
        BEFORE TRUNCATE ON wms.stock_movement
        FOR EACH STATEMENT EXECUTE FUNCTION wms.guard_receipt_movement_truncate()
    """)
    op.execute("""
        CREATE FUNCTION wms.validate_receipt_movement_origin() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE source_line wms.receipt_line;
        DECLARE receipt wms.receipt;
        DECLARE binding wms.primary_receipt_binding;
        BEGIN
            IF NEW.receipt_line_id IS NULL THEN RETURN NEW; END IF;
            SELECT * INTO source_line FROM wms.receipt_line WHERE id = NEW.receipt_line_id;
            IF source_line.id IS NULL THEN
                RAISE EXCEPTION 'Receipt movement origin has no physical line' USING ERRCODE = '23514';
            END IF;
            SELECT * INTO receipt FROM wms.receipt WHERE id = source_line.receipt_id;
            SELECT * INTO binding FROM wms.primary_receipt_binding WHERE receipt_id = source_line.receipt_id;
            IF receipt.id IS NULL OR binding.receipt_id IS NULL
               OR receipt.status <> 'accepted'
               OR NEW.organization_id IS DISTINCT FROM receipt.organization_id
               OR NEW.organization_id IS DISTINCT FROM binding.organization_id
               OR NEW.sku_code <> source_line.sku_code
               OR NEW.warehouse <> receipt.warehouse
               OR NEW.qty <= 0 OR source_line.accepted_qty IS NULL
               OR NEW.qty <> source_line.accepted_qty
               OR NEW.location_id IS DISTINCT FROM source_line.location_id
               OR NEW.batch_ref <> source_line.batch_ref
               OR NEW.doc_ref <> receipt.number
               OR NEW.kind <> 'in' OR NEW.reason <> 'receipt'
               OR NOT EXISTS (
                   SELECT 1 FROM jsonb_array_elements(binding.line_bindings::jsonb) AS line
                   WHERE (line->>'receipt_line_id')::integer = source_line.id
                     AND line->>'sku_code' = source_line.sku_code
               ) THEN
                RAISE EXCEPTION 'Receipt movement origin differs from its primary physical line'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE CONSTRAINT TRIGGER validate_receipt_movement_origin
        AFTER INSERT ON wms.stock_movement DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION wms.validate_receipt_movement_origin()
    """)


def downgrade():
    connection = op.get_bind()
    if connection.execute(sa.text("SHOW transaction_isolation")).scalar_one() != "read committed":
        raise RuntimeError("Receipt movement downgrade requires read committed isolation")
    connection.execute(sa.text("LOCK TABLE wms.stock_movement IN ACCESS EXCLUSIVE MODE"))
    if connection.execute(sa.text(
        "SELECT count(*) FROM wms.stock_movement WHERE receipt_line_id IS NOT NULL"
    )).scalar_one():
        raise RuntimeError("Linked receipt movement history must be preserved; refusing downgrade")
    op.execute("DROP TRIGGER validate_receipt_movement_origin ON wms.stock_movement")
    op.execute("DROP TRIGGER guard_receipt_movement_truncate ON wms.stock_movement")
    op.execute("DROP TRIGGER guard_receipt_movement_origin_change ON wms.stock_movement")
    op.execute("DROP FUNCTION wms.validate_receipt_movement_origin()")
    op.execute("DROP FUNCTION wms.guard_receipt_movement_truncate()")
    op.execute("DROP FUNCTION wms.guard_receipt_movement_origin_change()")
    op.drop_constraint("uq_stock_movement_receipt_line_id", "stock_movement", schema="wms", type_="unique")
    op.drop_constraint("fk_stock_movement_receipt_line_id_receipt_line", "stock_movement",
                       schema="wms", type_="foreignkey")
    op.drop_column("stock_movement", "receipt_line_id", schema="wms")
