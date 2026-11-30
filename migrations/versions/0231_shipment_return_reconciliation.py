"""Append immutable documentary return-quantity attestations by shipment lot."""

import sqlalchemy as sa
from alembic import op

revision = "0231"
down_revision = "0230"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.create_table(
        "shipment_return_reconciliation",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("organization_id", sa.Integer,
                  sa.ForeignKey("accounting.organization.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("shipment_receipt_id", sa.Integer,
                  sa.ForeignKey("accounting.shipment_accounting_receipt.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source", sa.String(160), nullable=False),
        sa.Column("request_key", sa.String(36), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("previous_record_id", sa.Integer,
                  sa.ForeignKey("accounting.shipment_return_reconciliation.id", ondelete="RESTRICT")),
        sa.Column("previous_record_digest", sa.String(64)),
        sa.Column("issue_date", sa.Date, nullable=False),
        sa.Column("cutoff_date", sa.Date, nullable=False),
        sa.Column("act_digest", sa.String(64), nullable=False),
        sa.Column("anchor_entry_id", sa.Integer,
                  sa.ForeignKey("accounting.entry.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("ledger_basis_digest", sa.String(64), nullable=False),
        sa.Column("actor", sa.String(256), nullable=False),
        sa.Column("snapshot", sa.JSON, nullable=False),
        sa.Column("record_digest", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("organization_id", "request_key", name="uq_return_reconcile_request"),
        sa.CheckConstraint("organization_id > 0 AND shipment_receipt_id > 0 AND anchor_entry_id > 0",
                           name=op.f("ck_shipment_return_reconciliation_return_reconcile_positive_anchors")),
        sa.CheckConstraint("issue_date <= cutoff_date",
                           name=op.f("ck_shipment_return_reconciliation_return_reconcile_cutoff_after_issue")),
        sa.CheckConstraint("length(act_digest) = 64 AND length(ledger_basis_digest) = 64 "
                           "AND length(request_digest) = 64 AND length(record_digest) = 64",
                           name=op.f("ck_shipment_return_reconciliation_return_reconcile_digest_lengths")),
        schema="accounting",
    )
    op.create_index(
        "ix_return_reconcile_source_id",
        "shipment_return_reconciliation",
        ["organization_id", "source", "id"],
        schema="accounting",
    )
    op.create_index(
        "ix_return_reconcile_source_cutoff_id",
        "shipment_return_reconciliation",
        ["organization_id", "source", "cutoff_date", "id"],
        schema="accounting",
    )
    op.execute("""
        CREATE FUNCTION accounting.guard_shipment_return_reconciliation_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Shipment return reconciliations are append-only';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_shipment_return_reconciliation_mutation
        BEFORE UPDATE OR DELETE OR TRUNCATE ON accounting.shipment_return_reconciliation
        FOR EACH STATEMENT
        EXECUTE FUNCTION accounting.guard_shipment_return_reconciliation_mutation()
    """)


def downgrade() -> None:
    if op.get_context().dialect.name != "postgresql":
        return
    op.execute("LOCK TABLE accounting.shipment_accounting_receipt, "
               "accounting.shipment_return_reconciliation IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM accounting.shipment_return_reconciliation) THEN
                RAISE EXCEPTION 'Documentary return reconciliations must be preserved before downgrade';
            END IF;
        END;
        $$
    """)
    op.drop_table("shipment_return_reconciliation", schema="accounting")
    op.execute("DROP FUNCTION accounting.guard_shipment_return_reconciliation_mutation()")

