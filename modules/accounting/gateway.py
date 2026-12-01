from fastapi import HTTPException
from sqlalchemy import and_, or_, select

from config.access import is_package_allowed
from modules.accounting.models import AccessGrant, Organization, Period, SourceControl
from modules.accounting.routes import current_member, organization_role, serialize, subject
from modules.accounting.service import lock_organization

_WAREHOUSE_CURSOR_ABSENT = object()


class AccountingService:
    def __init__(self, services=None):
        # Resolve at call time: procurement may register after accounting.
        self.services = services

    async def additional_expense_status(self, session, organization_id, user, expense_id):
        from modules.accounting import late_pool_cost
        from modules.accounting.models import Entry, LateCostReceipt, SourceControl

        await self.source_member(session, organization_id, user)
        saved = await session.scalar(select(LateCostReceipt).where(LateCostReceipt.organization_id == organization_id,
            LateCostReceipt.expense_id == expense_id))
        if saved is None:
            control = await session.scalar(select(SourceControl).where(
                SourceControl.organization_id == organization_id,
                SourceControl.source == f"procurement:additional-expense:{expense_id}",
            ))
            if control is None or control.entry_id is None:
                return None
            entry = await session.get(Entry, control.entry_id)
            if (entry is None or entry.organization_id != organization_id or entry.source != control.source
                    or entry.source_version != control.version or entry.rule_version != "late-cost-pool-v3"):
                raise HTTPException(409, "Additional expense posting identity is inconsistent")
            try:
                package = await late_pool_cost.load_package(session, organization_id, entry.id)
            except ValueError as exc:
                raise HTTPException(409, "Additional expense posting evidence is inconsistent") from exc
            if (package["expense_id"], package["source_version"], package["digest"]) != (
                expense_id, control.version, entry.digest,
            ):
                raise HTTPException(409, "Additional expense posting identity is inconsistent")
            return {"entry_id": entry.id, "version": control.version, "digest": entry.digest, "command_version": 3}
        entry = await session.get(Entry, saved.entry_id)
        if (entry is None or entry.organization_id != organization_id or entry.digest != saved.digest
            or entry.source != f"procurement:additional-expense:{expense_id}" or entry.source_version != saved.source_version):
            raise HTTPException(409, "Additional expense posting identity is inconsistent")
        return {"entry_id": entry.id, "version": saved.source_version, "digest": saved.digest,
                **({"command_version": 2} if saved.command.get("command_version") == 2 else {})}

    async def physical_shipment_preview(self, session, organization_id, user, receipt, document):
        from pydantic import ValidationError

        from modules.accounting import service, shipment_preview

        if not is_package_allowed("accounting", user.roles):
            raise HTTPException(403, "Accounting module access required")
        actor = await self.source_member(session, organization_id, user)
        role = await session.scalar(select(AccessGrant.role).where(
            AccessGrant.organization_id == organization_id, AccessGrant.subject == actor,
        ))
        if role not in {"accountant", "chief"}:
            raise HTTPException(403, "Accounting write access required")
        try:
            data = shipment_preview.ShipmentPlanInput.model_validate(document)
            return await shipment_preview.prepare(session, organization_id, receipt, data,
                procurement=getattr(self.services, "procurement_source", None))
        except (ValidationError, service.AccountingError) as exc:
            raise HTTPException(422, str(exc)) from exc

    async def invoice_fulfillment_snapshot(self, session, organization_id, user, document_id):
        from modules.accounting.invoice_fulfillment import snapshot

        await self.source_member(session, organization_id, user)
        return await snapshot(session, organization_id, document_id)

    async def work_contact_invoice_digest(self, session, organization_id, document_ids):
        from modules.accounting.invoice_fulfillment import work_contact_invoice_digest

        await self.lock_event_organization(session, organization_id)
        return await work_contact_invoice_digest(session, organization_id, document_ids)

    async def invoice_seller(self, session, organization_id, user, on, currency):
        from modules.accounting import seller_profiles
        await self.source_member(session, organization_id, user)
        return await seller_profiles.current(session, organization_id, on, currency)

    async def lock_event_organization(self, session, organization_id):
        if type(organization_id) is not int or organization_id <= 0:
            raise ValueError("An exact positive source organization is required")
        await lock_organization(session, organization_id)

    async def invoice_receivables(self, session, organization_id, user, invoices, as_of, *, exact_dimensions=None):
        from modules.accounting.trade_settlement_report import invoice_receivables

        await self.source_member(session, organization_id, user)
        return await invoice_receivables(session, organization_id, invoices, as_of, exact_dimensions=exact_dimensions)

    async def invoice_receivable(self, session, organization_id, user, document_id, currency, as_of, *,
                                 include_evidence=False, expected_dimensions=None):
        from modules.accounting.trade_settlement_report import invoice_receivable

        await self.source_member(session, organization_id, user)
        return await invoice_receivable(
            session, organization_id, document_id, currency, as_of, include_evidence=include_evidence,
            expected_dimensions=expected_dimensions,
        )

    async def foreign_invoice_cash(self, session, organization_id, user, invoice, buyer_unp, as_of):
        from modules.accounting.fx_invoice_cash import summarize

        await self.source_member(session, organization_id, user)
        if invoice["organization_id"] != organization_id or invoice["currency"] not in ("USD", "EUR"):
            raise HTTPException(409, "The issued invoice does not match the selected book and currency")
        return await summarize(session, invoice, buyer_unp, as_of)

    async def byn_invoice_returns(self, session, organization_id, user, document_id, version, acts, as_of):
        from modules.accounting.return_credit_bank import invoice_return_summary

        await self.source_member(session, organization_id, user)
        return await invoice_return_summary(session, organization_id, document_id, version, acts, as_of)

    async def invoice_bank_basis(self, session, organization_id, user, document_id):
        """Discover exact-invoice bank evidence, including unallocated/corrected entries.

        Caller already holds organization -> deal -> invoice locks. Reacquiring
        the same org lock is safe; never commit here. This is local ledger scope,
        not a claim that all historical bank statements have been imported.
        """
        from modules.accounting.models import Entry, Line

        await self.source_member(session, organization_id, user)
        target = f"sales:document:{document_id}"
        ids = (await session.scalars(select(Entry.id).join(Line, Line.entry_id == Entry.id)
            .where(Entry.organization_id == organization_id,
                   ((Entry.operation == "bank_settlement") | Entry.id.in_(
                       select(Line.entry_id).where(Line.cash.is_(True)))),
                   Line.dimensions["settlement_document"].as_string() == target)
            .distinct().order_by(Entry.id))).all()
        entries = []
        seen = set()
        pending = list(ids)
        while pending:
            batch = [key for key in pending if key not in seen]
            if not batch:
                break
            current = (await session.scalars(select(Entry).where(
                Entry.organization_id == organization_id, Entry.id.in_(batch),
            ).order_by(Entry.id))).all()
            entries.extend(current)
            seen.update(entry.id for entry in current)
            pending = (await session.scalars(select(Entry.id).where(
                Entry.organization_id == organization_id, Entry.correction_of.in_(batch),
            ).order_by(Entry.id))).all()
        result = []
        for entry in sorted(entries, key=lambda entry: entry.id):
            item = {"entry_id": entry.id, "digest": entry.digest,
                    "correction_of": entry.correction_of, "fact": None, "blockers": []}
            try:
                item["fact"] = await self.bank_settlement(session, organization_id, user, entry.id)
                if item["fact"]["settlement_dimensions"].get("settlement_document") != target:
                    item["fact"] = None
                    item["blockers"] = ["bank_invoice_mismatch"]
            except HTTPException as exc:
                if exc.status_code not in {404, 409}:
                    raise
                item["blockers"] = ["bank_evidence_invalid"]
            result.append(item)
        return {"organization_id": organization_id, "document_id": document_id, "entries": result}

    async def bank_settlement(self, session, organization_id, user, entry_id):
        from modules.accounting.documents import bank_settlement_fact
        from modules.accounting.models import Entry, Line

        await self.source_member(session, organization_id, user)
        entry = await session.scalar(select(Entry).where(
            Entry.id == entry_id, Entry.organization_id == organization_id,
        ))
        if entry is None:
            raise HTTPException(404, "Bank entry not found in this organization")
        corrected = await session.scalar(select(Entry.id).where(Entry.correction_of == entry.id).limit(1))
        if entry.operation != "bank_settlement" or entry.rule_version != "bank-byn-v1" or entry.opening or entry.correction_of or corrected:
            raise HTTPException(409, "An uncorrected posted bank settlement is required")
        lines = (await session.scalars(select(Line).where(Line.entry_id == entry.id))).all()
        fact = bank_settlement_fact(entry, lines)
        if fact is None:
            raise HTTPException(409, "Bank entry does not contain supported settlement evidence")
        return fact

    async def return_payout_used(self, session, organization_id, invoice_id, entry_id):
        from modules.accounting.return_credit_bank import used_payment_amount
        from modules.accounting.service import AccountingError

        try:
            return await used_payment_amount(session, organization_id, invoice_id, entry_id)
        except AccountingError as exc:
            raise HTTPException(409, str(exc)) from exc

    async def source_owner_authority(self, session, organization_id, user):
        actor = await self.source_member(session, organization_id, user)
        role = await session.scalar(select(AccessGrant.role).where(
            AccessGrant.organization_id == organization_id, AccessGrant.subject == actor,
        ))
        if role != "chief":
            raise HTTPException(403, "Chief accountant must confirm source ownership")
        return actor

    async def source_write_authority(self, session, organization_id, user):
        actor = await self.source_member(session, organization_id, user)
        role = await session.scalar(select(AccessGrant.role).where(
            AccessGrant.organization_id == organization_id, AccessGrant.subject == actor,
        ))
        if role not in {"accountant", "chief"}:
            raise HTTPException(403, "Accounting source write access required")
        return actor

    async def post_at_confirmed_stock_issue(self, session, organization_id, receipt, *, quantity_return=False):
        from modules.accounting.shipment_auto_post import post_at_confirmed_issue

        await post_at_confirmed_issue(session, organization_id, receipt, self.services, quantity_return=quantity_return)

    async def source_changed(self, session, organization_id, user, source, version, operation_date):
        from modules.accounting.onec_ledger_replay import (
            guard_native_expense,
            guard_native_purchase,
        )

        actor = await self.source_member(session, organization_id, user)
        await guard_native_purchase(session, organization_id, source)
        await guard_native_expense(session, organization_id, source)
        await self.record_source_change(session, organization_id, actor, source, version, operation_date)

    async def record_source_change(self, session, organization_id, actor, source, version, operation_date):
        """Record a verified source change under the caller's book lock."""
        from datetime import date

        from modules.accounting import service

        month = date.fromisoformat(operation_date).strftime("%Y-%m")
        current = await session.scalar(select(SourceControl).where(
            SourceControl.organization_id == organization_id, SourceControl.source == source,
        ))
        if current and current.version == version and current.month == month:
            return
        if current and (current.entry_id is not None or version != current.version + 1):
            raise HTTPException(409, "Source completeness version cannot be changed")
        affected_from = min(month, current.month) if current else month
        closed = await session.scalar(select(Period.id).where(
            Period.organization_id == organization_id, Period.month >= affected_from,
            Period.closed.is_(True),
        ).limit(1))
        if closed:
            raise HTTPException(409, "Source affects a closed period; accountant must reopen it or apply an approved correction workflow")
        if current:
            current.version, current.month = version, month
        else:
            session.add(SourceControl(organization_id=organization_id, source=source,
                                      version=version, month=month))
        await service.period_for(session, organization_id, month)
        affected = (await session.scalars(select(Period).where(
            Period.organization_id == organization_id, Period.month >= affected_from,
        ))).all()
        for period in affected:
            period.generation += 1
            period.evidence = {}
        service.audit(session, organization_id, actor, "source_changed", {
            "source": source, "version": version, "month": month,
        })
        await session.flush()

    async def additional_expense_registered(self, session, organization_id, expense_id, version):
        from modules.accounting.additional_expense_auto_post import enqueue_registration

        await enqueue_registration(session, self.services, organization_id, expense_id, version)

    async def additional_expense_registration_status(self, session, organization_id, expense_id, version):
        from modules.accounting.additional_expense_auto_post import registration_status

        return await registration_status(session, organization_id, expense_id, version,
                                         procurement=getattr(self.services, "procurement_source", None))

    async def receipt_posting(self, session, organization_id, user, document, *,
                              confirm_digest, event_bus=None, verified_counterparty_id=None):
        from modules.accounting import service
        from modules.accounting.onec_ledger_replay import guard_native_purchase
        from modules.accounting.purchases import PurchaseDocument, preview_purchase

        if not is_package_allowed("accounting", user.roles):
            raise HTTPException(403, "Accounting module access required")
        actor = await self.source_member(session, organization_id, user)
        role = await session.scalar(select(AccessGrant.role).where(
            AccessGrant.organization_id == organization_id, AccessGrant.subject == actor,
        ))
        if role not in {"accountant", "chief"}:
            raise HTTPException(403, "Accounting write access required")
        control = await session.scalar(select(SourceControl).where(
            SourceControl.organization_id == organization_id,
            SourceControl.source == document.get("source"),
        ))
        # A preview or first confirmation must use the current physical warehouse
        # identity. Exact replay of an already posted entry keeps its historical snapshot.
        if control is None or control.entry_id is None:
            await guard_native_purchase(session, organization_id, document.get("source"))
        if confirm_digest is None or control is None or control.entry_id is None:
            await self.verify_warehouse_snapshot(session, organization_id, document)
        purchase_document = {key: value for key, value in document.items()
                             if key not in {"warehouse_id", "warehouse_title"}}
        posting, accounts, policy = await preview_purchase(
            session, organization_id, PurchaseDocument.model_validate(purchase_document),
            verified_counterparty_id=verified_counterparty_id,
        )
        if control is None or control.version != posting.source_version:
            raise HTTPException(409, "Source completeness registration is missing or stale")
        if control.month != posting.posting_date.strftime("%Y-%m"):
            raise HTTPException(422, "Posting in a different source period requires an approved correction rule")
        digest = service.digest(posting)
        if confirm_digest is not None:
            if digest != confirm_digest:
                raise HTTPException(409, "Posting preview is stale; calculate it again")
            entry = await service.post(session, organization_id, posting, actor, event_bus,
                                       inventory_purchase=True)
            if control.entry_id is None:
                control.entry_id = entry.id
                service.audit(session, organization_id, actor, "source_posted", {
                    "source": posting.source, "version": posting.source_version, "entry_id": entry.id,
                })
            return {"entry_id": entry.id, "digest": digest, "entry": serialize(entry)}
        return {"digest": digest, "normative_verified": policy.normative_verified,
                "vat_deducted": False,
                "lines": [{**line.model_dump(mode="json"), "title": accounts[line.account].title}
                          for line in posting.lines]}

    async def sale_posting(self, session, organization_id, user, document, *,
                           confirm_digest, basis_digest=None, event_bus=None):
        from modules.accounting import sales, service

        if not is_package_allowed("accounting", user.roles):
            raise HTTPException(403, "Accounting module access required")
        actor = await self.source_member(session, organization_id, user)
        role = await session.scalar(select(AccessGrant.role).where(
            AccessGrant.organization_id == organization_id, AccessGrant.subject == actor,
        ))
        if role not in {"accountant", "chief"}:
            raise HTTPException(403, "Accounting write access required")
        data = sales.SaleDocument.model_validate(document)
        control = await session.scalar(select(SourceControl).where(
            SourceControl.organization_id == organization_id, SourceControl.source == data.source,
        ))
        if control is None or control.version != data.source_version:
            raise HTTPException(409, "Source completeness registration is missing or stale")
        if control.month != data.posting_date.strftime("%Y-%m"):
            raise HTTPException(422, "Posting in a different source period requires an approved correction rule")
        if confirm_digest is None:
            if basis_digest is not None:
                raise HTTPException(422, "A confirmation digest is required with a cost basis")
            return await sales.prepare(session, organization_id, data,
                procurement=getattr(self.services, "procurement_source", None),
                require_current_buyer=True, require_current_sku=True)
        if basis_digest is None:
            raise HTTPException(422, "Confirmed sale requires its cost basis digest")
        entry = await sales.confirm(session, organization_id, data, basis_digest, confirm_digest, actor, event_bus,
            procurement=getattr(self.services, "procurement_source", None), require_current_buyer=True,
            require_current_sku=True)
        if control.entry_id is not None and control.entry_id != entry.id:
            raise HTTPException(409, "Source revision is linked to another entry")
        if control.entry_id is None:
            control.entry_id = entry.id
            service.audit(session, organization_id, actor, "source_posted", {
                "source": data.source, "version": data.source_version, "entry_id": entry.id,
            })
        await session.flush()
        return {"entry_id": entry.id, "digest": confirm_digest, "entry": serialize(entry)}

    async def source_member(self, session, organization_id, user):
        actor = subject(user)
        # Serialize source operations in the same book, including creation of
        # keys that do not exist yet. The caller owns transaction completion.
        await organization_role(session, organization_id, actor)
        return actor

    async def sales_shipment_draft_summaries(self, session, organization_id, verified_keys):
        """Project draft identity for acts already scoped by the CRM document register."""
        from modules.accounting.shipment_document_drafts import registry_summaries

        summaries = {}
        for offset in range(0, len(verified_keys), 100):
            keys = verified_keys[offset:offset + 100]
            try:
                batch = await registry_summaries(session, organization_id, keys)
            except HTTPException as exc:
                if exc.status_code != 409:
                    raise
                summaries.update(dict.fromkeys(keys))
                continue
            summaries.update({
                key: [{field: item[field] for field in ("kind", "number", "revision")} for item in documents]
                for key, documents in batch.items()
            })
        return summaries

    async def document_shipment_member(self, session, organization_id, user):
        """Authorize document-driven stock issues under the book's write lock."""
        actor, role = await current_member(session, organization_id, user)
        if role not in {"accountant", "chief"}:
            raise HTTPException(403, "Accounting write access required")
        return actor

    async def warehouse_mode_admin(self, session, organization_id, user):
        """Changing execution mode requires the book owner's chief membership."""
        actor, role = await current_member(session, organization_id, user)
        if role != "chief":
            raise HTTPException(403, "Chief accounting access required")
        return actor

    async def source_warehouse_options(
        self, session, organization_id, user, query="", cursor=_WAREHOUSE_CURSOR_ABSENT,
        scope=None,
    ):
        """Expose active warehouse pages; omitted cursor preserves the legacy response shape."""
        from modules.wms.models import WarehouseDirectory, WarehouseEmployeeAccess

        if scope is None:
            # Procurement's existing unscoped caller remains an explicit legacy HOLD.
            await self.source_member(session, organization_id, user)
        else:
            from modules.wms.warehouse_access import validate_warehouse_access_scope

            validate_warehouse_access_scope(session, organization_id, scope)
        paged = cursor is not _WAREHOUSE_CURSOR_ABSENT
        statement = select(WarehouseDirectory).where(
            WarehouseDirectory.organization_id == organization_id,
            WarehouseDirectory.is_active.is_(True),
        )
        if scope is not None:
            statement = statement.join(
                WarehouseEmployeeAccess,
                WarehouseEmployeeAccess.warehouse_id == WarehouseDirectory.id,
            ).where(
                WarehouseEmployeeAccess.employee_id == scope.employee_id,
                WarehouseEmployeeAccess.can_read.is_(True),
            )
            if scope.warehouse_ids is not None:
                statement = statement.where(WarehouseDirectory.id.in_(scope.warehouse_ids))
        term = query.strip()
        if term:
            statement = statement.where(or_(
                WarehouseDirectory.name.icontains(term, autoescape=True),
                WarehouseDirectory.title.icontains(term, autoescape=True),
            ))
        if paged and cursor is not None:
            name, warehouse_id = cursor
            statement = statement.where(or_(
                WarehouseDirectory.name > name,
                and_(WarehouseDirectory.name == name, WarehouseDirectory.id > warehouse_id),
            ))
        rows = (await session.scalars(statement.order_by(
            WarehouseDirectory.name, WarehouseDirectory.id,
        ).limit(51))).all()
        items = rows[:50]
        result = {
            "organization_id": organization_id,
            "items": [{"id": row.id, "name": row.name, "title": row.title,
                       "is_active": row.is_active} for row in items],
            "truncated": len(rows) > 50,
        }
        if paged:
            result["next_cursor"] = (
                {"name": items[-1].name, "id": items[-1].id}
                if len(rows) > 50 else None
            )
        return result

    async def verify_warehouse_snapshot(self, session, organization_id, document):
        """Validate the exact active physical warehouse snapshot at a source boundary."""
        from modules.accounting import service
        from modules.accounting.warehouse_snapshot import verified_warehouse_snapshot

        dimensions = dict(document)
        raw_id = dimensions.get("warehouse_id")
        if type(raw_id) is int:
            dimensions["warehouse_id"] = str(raw_id)
        try:
            return await verified_warehouse_snapshot(session, organization_id, dimensions)
        except service.AccountingError as exc:
            raise HTTPException(409, str(exc)) from exc

    async def source_organizations(self, session, user):
        actor = subject(user)
        rows = (await session.scalars(select(Organization).join(AccessGrant).where(
            AccessGrant.subject == actor, AccessGrant.role.in_(["reader", "accountant", "chief"]),
        ).order_by(Organization.id))).all()
        return [{"id": row.id, "name": row.name, "unp": row.unp} for row in rows]
