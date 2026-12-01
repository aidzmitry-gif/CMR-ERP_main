"""Transactional facade for exact invoice reservations; no user routes here."""
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator


class OriginSliceIn(BaseModel):
    """Pure shared input contract; it does not read WMS or any other module."""

    model_config = ConfigDict(extra="forbid")

    source_movement_id: StrictInt = Field(gt=0, le=2_147_483_647)
    receipt_line_id: StrictInt = Field(gt=0, le=2_147_483_647)
    qty: StrictStr

    @field_validator("qty")
    @classmethod
    def exact_positive_quantity(cls, value: str) -> str:
        if not re.fullmatch(r"(?:0|[1-9][0-9]*)\.[0-9]{2}", value, flags=re.ASCII):
            raise ValueError("Origin quantity must be a canonical two-place decimal string")
        try:
            quantity = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError("Origin quantity is invalid") from exc
        if not quantity.is_finite() or quantity <= 0 or quantity >= Decimal("1000000000000"):
            raise ValueError("Origin quantity is outside its supported range")
        return value


def origin_allocation_payload(allocation: BaseModel, *, mode: Literal["json", "python"] = "python") -> dict:
    """Omit only the absent new field; retain all historical defaults and nulls."""
    result = allocation.model_dump(mode=mode)
    if "origin_slices" not in allocation.model_fields_set:
        result.pop("origin_slices", None)
    return result


class WmsReservationGateway(Protocol):
    async def production_receipt_status(self, session, organization_id: int, event_id: int, source: dict) -> dict: ...

    async def receiving_places(self, session, organization_id: int, query: str) -> list[dict]: ...

    async def receiving_place(self, session, organization_id: int, warehouse: str, location_id: int) -> dict: ...

    async def receipt_reconciliation(self, session: Any, organization_id: int, source: dict) -> dict:
        """Read explicit primary bindings and QC quantities for an authorized, locked book."""
        ...

    async def invoice_fulfillment_snapshot(self, session: Any, organization_id: int,
                                          source: dict) -> dict:
        """Verified local reservation/pick/physical history, not legacy coverage.

        Caller owns organization/deal/document locks. Preserve any physical act
        even if later movements restore the balance; corruption raises. Return
        actual persisted facts and a deterministic digest, never commit or issue
        a no-shipment certificate from absence of locally observed movements.
        """
        ...

    async def accounting_shipment_source(self, session: Any, organization_id: int,
                                         key: str, sales_source: Any) -> dict | None:
        """Read a verified existing act and its printable view for an authorized book.

        Caller authorizes book membership and holds the org lock. Revalidate Sales
        ownership/exact original and WMS links; never create stock or commit.
        """
        ...

    async def delivery_issue_acts(
        self, session: Any, exact_invoice: Any, act_ids: list[int] | None, *, issued_through: date | None = None,
    ) -> list[dict]:
        """Read verified quantities within the authorized invoice; None discovers candidates."""
        ...

    async def accounting_shipment_valuation_facts(self, session: Any, organization_id: int,
                                                  receipt: dict) -> dict:
        """Return earlier verified act lines and accepted lots for this verified act."""
        ...

    async def accounting_shipment_prior_lines(self, session: Any, organization_id: int,
                                               receipt: dict) -> list[dict]:
        """Read prior quantities for the same verified invoice and issued version."""
        ...

    async def accounting_shipment_prior_acts(self, session: Any, organization_id: int,
                                             receipt: dict) -> list[dict]:
        """Read verified earlier acts separately so rounding follows the original event order."""
        ...

    async def accounting_shipment_document_batches(self, session: Any, organization_id: int,
                                                     receipt: dict, *, include_purchase_basis: bool = False,
                                                     include_return_country: bool = False) -> dict:
        """Read exact accepted batch facts for a verified act without altering stock."""
        ...

    async def accounting_shipment_lot_predecessors(self, session: Any, organization_id: int,
                                                    receipt: dict, allocations: list[dict]) -> list[dict]:
        """Earlier verified acts sharing the warehouse and exact primary purchase line."""
        ...

    async def invoice_shipment_preview(self, session: Any, organization_id: int, source: dict,
                                       *, warehouse_access_scope: Any) -> dict:
        """Caller supplies verified Sales facts and current read scope for every disclosed warehouse."""
        ...

    async def create_invoice_shipment(self, session: Any, organization_id: int, source: dict,
                                      request: dict, actor: str, *,
                                      warehouse_access_scope: Any,
                                      installation_context: Any | None = None) -> dict:
        """Atomic physical/reservation act inside the caller's transaction.

        Caller supplies a current server-minted employee scope with explicit
        shipment grants. Fresh issuance also requires the already shared-locked
        installation context; exact historical replay is read-only and does not
        depend on the current installation.
        Caller owns authorization, Organization -> Installation -> Sales locks,
        source_changed for first creation and exact-ID outbox emission; this
        facade never commits. Sales source lookup may serialize by updating Deal;
        a caller that catches any later authorization/validation error must roll
        back the caller-owned transaction before reuse or commit.
        """
        ...

    async def invoice_shipment_by_key(self, session: Any, organization_id: int,
                                     document_id: int, key: str,
                                     *, warehouse_access_scope: Any) -> dict | None:
        """Return verified historical receipt within current read scope for its full snapshot."""
        ...

    async def invoice_shipments_register(self, session: Any, organization_id: int,
                                        document_ids: list[int], *, original_reader: tuple[Any, Any] | None = None,
                                        invoice_source: dict | None = None) -> dict:
        """Return verified internal WMS acts for exact invoice IDs.

        The result is a read-only document-register projection.  It must keep
        internal acts distinct from statutory TN/TTN documents and return an
        explicit coverage status when no certified external document exists.
        An optional (core, user) reader checks access to each act's original.
        An exact invoice source requests quantities and proof of complete history.
        """
        ...

    async def invoice_availability(self, session: Any, organization_id: int,
                                   sku_codes: list[str], warehouse_scope: Any | None = None) -> dict:
        """Caller authorizes and holds org lock. Null physical/free means unknown.

        Exact physical minus current ERP reserves, no global stock or 1C fallback.
        This observation neither reserves stock nor confirms journal completeness.
        """
        ...

    async def resolve_warehouse_access_scope(
        self, session: Any, organization_id: int, user: Any,
    ) -> Any | None:
        """Resolve current org membership and active User->Employee under ordered locks."""
        ...

    async def invoice_warehouse_access_scope(
        self, session: Any, organization_id: int, base_scope: Any,
        *, warehouse_names: list[str] | None = None, action: str = "read",
    ) -> Any | None:
        """Lock and narrow a resolved transaction-bound invoice scope after item/SKU locks."""
        ...

    async def restrict_warehouse_access_scope(
        self, session: Any, scope: Any, warehouse_ids: list[int], action: str,
    ) -> Any:
        """Return an exact same-transaction scope containing only granted warehouses."""
        ...

    async def catalog_origin_choices(self, session: Any, organization_id: int, warehouse_id: int,
                                     warehouse: str, sku_id: int, sku_code: str,
                                     include_origin_metadata: bool = False, *,
                                     selected_scope: Any | None = None,
                                     access_action: str = "select", metadata_version: int = 1) -> dict:
        """Read certified receipt origins for one explicitly selected SKU and warehouse.

        Caller owns organization membership, warehouse verification, the read
        transaction, and final context recheck. The implementation serializes
        warehouse-name writes before proving origin history. It never reserves,
        moves stock, commits, or returns price/cost/supplier facts. Default
        output is the stable origin-choice v1 object; the opt-in form wraps that
        same object beside independently scoped receipt metadata. Metadata v1
        is the default for existing snapshots; opt-in v2 adds the actual arrival
        date for current proposals and requires include_origin_metadata. An optional
        server-minted selected scope is rechecked after the warehouse-name lock;
        omitted scope preserves internal legacy callers.
        """
        ...

    async def reserve_invoice(self, session: Any, organization_id: int, source: dict,
                              request: dict, actor: str,
                              *, warehouse_scope: Any | None = None) -> dict:
        """Reserve exact original invoice lines in the caller's transaction.

        Caller authorizes the actor, holds org/deal/invoice locks and supplies
        verified Sales source facts. Request contains explicit warehouse/line
        allocations and physical-journal evidence. Never commit, move physical
        stock, call 1C, or substitute global/default-warehouse availability.
        """
        ...

    async def invoice_release_preview(self, session: Any, organization_id: int,
                                      source: dict) -> dict:
        """Caller holds org/deal/invoice locks and provides verified Sales facts."""
        ...

    async def release_invoice(self, session: Any, organization_id: int, source: dict,
                              request: dict, actor: str, fulfillment_verifier: Any) -> dict:
        """Release exact unshipped reserve under caller's transaction; never commit.

        Caller owns money/CRM permissions. Verifier must dereference persisted
        fulfillment evidence, not trust client flags. This does not cancel sales.
        """
        ...


@dataclass(frozen=True)
class EvidenceReference:
    scope: str
    record_id: str
    revision: str
    sha256: str


@dataclass(frozen=True)
class VerifiedNoShipment:
    organization_id: int
    document_id: int
    document_version: int
    content_sha256: str
    reservation_digest: str | None
    review_id: str
    review_digest: str
    reviewed_by: str
    references: tuple[EvidenceReference, ...]


class FulfillmentVerifier(Protocol):
    async def verify_no_shipment(self, session, organization_id, source, review_id,
                                 expected_review_digest) -> VerifiedNoShipment:
        """Dereference current server-side records under caller's locks, or raise.

        Required scopes: wms_issue, wms_pick, logistics_shipment, accounting_issue,
        legacy_fulfillment. Each record_id/revision/hash must resolve to stored
        evidence, including explicit negative inventory/coverage reviews for an
        empty scope. Do not construct this result from client flags or echo IDs.
        Review signature/authority and external-history coverage are verifier
        responsibilities. No unknown/partial review may return VerifiedNoShipment.
        Revalidate generation/coverage on every FIRST release, never commit.
        """
        ...


def no_shipment_review_digest(review: VerifiedNoShipment):
    """Canonical manifest fingerprint; verifier must also resolve its references."""
    return _review_hash({"organization_id": review.organization_id, "document_id": review.document_id,
        "document_version": review.document_version, "content_sha256": review.content_sha256,
        "reservation_digest": review.reservation_digest, "review_id": review.review_id,
        "reviewed_by": review.reviewed_by, "references": sorted([
            {"scope": r.scope, "record_id": r.record_id, "revision": r.revision, "sha256": r.sha256}
            for r in review.references], key=_review_json)})



def _review_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _review_hash(value):
    return hashlib.sha256(_review_json(value).encode()).hexdigest()
