"""Internal sales source contract for transactional event consumers."""
from typing import Any, Protocol


class SalesSourceGateway(Protocol):
    async def require_lead_conversion_stage(self, session: Any) -> None:
        """Verify the active CRM intake stage before committing lead conversion."""
        ...

    async def work_refusal_reservations_to_release(self, session: Any, payload: dict, event_id: int | None) -> list[int]:
        """Read the exact refusal's frozen reservations under the consumer's organization lock."""
        ...

    async def authorize_shipping_deal(self, session: Any, deal_id: int, user: Any) -> None:
        """Verify persisted Sales visibility; no foreign-module ORM or commit."""
        ...

    async def invoice_shipping_source(
        self, session: Any, document_id: int, *, organization_id: int,
        expected_version: int, expected_content_sha256: str,
        operation: str = "fulfill", read_only: bool = False,
    ) -> dict:
        """Lock and verify the exact original invoice for a logistics operation.

        Caller authorizes the actor and holds the discovered organization lock
        before invoking this internal facade; caller owns commit/rollback.
        `historical_claim` permits attribution of terminal history only, never
        new fulfillment. `cancellation` additionally permits a verified ERP
        on-order original without a reservation; it never grants fulfillment.
        `pickup_receipt` also exposes the current confirmed pickup revision.
        Neither result grants user access or proves stock. Read-only discovery
        for historical claims takes no write locks and includes original labels.
        `shipment_progress` is read-only and includes verified unreserved on-order originals.
        Before writing, callers must verify again with the normal locked path.
        """
        ...

    async def invoice_organization(self, session: Any, document_id: int) -> int:
        """Read explicit immutable ownership without row locks.

        Discovery only: lock that organization, then reload the locked invoice
        and compare ownership before using any source facts.
        """
        ...

    async def shipment_package_event_owner(self, session: Any, payload: dict) -> int | None:
        """Verify a saved exact package event; this does not authorize posting."""
        ...

    async def invoice_shipment_valuation_source(
        self, session: Any, document_id: int, *, organization_id: int,
        expected_version: int, expected_content_sha256: str, read_only: bool = False,
    ) -> dict:
        """Return frozen commercial lines for an authorized, exact historical invoice."""
        ...

    async def invoice_reservation(self, session: Any, document_id: int, *, read_only: bool = False) -> dict:
        """Lock source and return its explicit owner and original goods quantities.

        Internal outbox use only; this is not a user-facing authorization grant.
        The caller owns the transaction, holds the discovered organization lock,
        and must compare event facts and the locked owner to the discovery result.
        """
        ...
