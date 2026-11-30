"""Reproduce a saved late-cost receipt from its original authenticated history."""
from calendar import monthrange
from datetime import date
from decimal import Decimal
from types import MappingProxyType
from typing import Annotated

from pydantic import BeforeValidator, Field, model_validator
from sqlalchemy import select, text

from modules.accounting import service
from modules.accounting.closing_commands import actual_posting, checksum, receipt_checksum
from modules.accounting.late_cost_posting import ExpenseAccounts, candidate, material_candidate
from modules.accounting.late_cost_preview import calculate
from modules.accounting.late_cost_sources import expense_history
from modules.accounting.models import (
    Entry,
    FinancialCloseReceipt,
    FinancialReopenItem,
    FinancialReopenReceipt,
    LateCostReceipt,
    Policy,
)
from modules.accounting.schemas import Input, LateCostPreviewInput, Money, PostingInput, exact


class VerifiedValueLines(frozenset):
    """Authenticated value-only lines with optional immutable V3 origins.

    It remains a ``frozenset`` so legacy callers keep admitting only the exact
    verified entry/line pairs.  V3 pool lines additionally identify the one
    acquisition layer they may adjust; replay must never infer it from
    analytics alone.
    """

    def __new__(cls, lines=(), *, pool_origins=None, shipment_origins=None, split_credits=None):
        result = super().__new__(cls, lines)
        result.pool_origins = MappingProxyType(dict(pool_origins or {}))
        result.shipment_origins = MappingProxyType(dict(shipment_origins or {}))
        result.shipment_destinations_checked = split_credits is not None
        result.split_credits = frozenset(split_credits or ())
        return result


class LateCostCommand(Input):
    allocation: LateCostPreviewInput
    accounts: ExpenseAccounts


class MaterialOutputSelection(Input):
    output_entry_id: int = Field(gt=0, strict=True)
    amount_byn: Money = Field(gt=0)


class MaterialLateCostCommand(LateCostCommand):
    """Versioned opt-in; legacy receipt snapshots never gain these fields."""
    command_version: int = Field(default=2, strict=True, ge=2, le=2)
    material_outputs: list[MaterialOutputSelection] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def unique_outputs(self):
        identities = [row.output_entry_id for row in self.material_outputs]
        if len(set(identities)) != len(identities):
            raise ValueError("Material output selections must be unique")
        return self


SignedMoney = Annotated[Decimal, BeforeValidator(exact), Field(max_digits=20, decimal_places=2)]


class PoolOutputSelection(Input):
    """V3 selection is intentionally distinct from persisted V2 material snapshots."""

    output_entry_id: int = Field(gt=0, strict=True)
    amount_byn: SignedMoney

    @model_validator(mode="after")
    def nonzero_amount(self):
        if self.amount_byn == 0:
            raise ValueError("Pool output selection amount must not be zero")
        return self


class PoolLateCostCommand(LateCostCommand):
    command_version: int = Field(strict=True)
    material_outputs: list[PoolOutputSelection] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def strict_pool_version_and_outputs(self):
        if type(self.command_version) is not int or self.command_version != 3:
            raise ValueError("Pool late-cost command version must be the integer 3")
        ids = [row.output_entry_id for row in self.material_outputs]
        if len(ids) != len(set(ids)):
            raise ValueError("Pool output selections must be unique")
        return self


def parse_command(snapshot):
    if not isinstance(snapshot, dict):
        raise service.AccountingError("Late cost command snapshot is invalid")
    if "command_version" not in snapshot:
        return LateCostCommand.model_validate(snapshot)
    if snapshot.get("command_version") != 2:
        raise service.AccountingError("Late cost command version is unsupported")
    return MaterialLateCostCommand.model_validate(snapshot)


async def physical_fifo_available(session):
    return session.get_bind().dialect.name == "postgresql" and await session.scalar(text(
        "SELECT to_regprocedure('accounting.physical_fifo_origins(integer,integer[])') IS NOT NULL"))


async def verified_value_lines(session, organization_id, rows, procurement):
    """Authenticate every value-only line before allowing it into costing."""
    shipped = {entry.id for entry, line in rows if entry.operation == "inventory_sale" and
               entry.source.startswith("wms:physical-shipment:") and line.side == "credit" and line.quantity is not None}
    shipment_origins = {}
    split_credits = None
    if shipped and await physical_fifo_available(session):
        split_aware = await session.scalar(text(
            "SELECT to_regprocedure('accounting.physical_fifo_expense_origins(integer,integer[])') IS NOT NULL"))
        if split_aware:
            split_credits = set()
        query = ("SELECT * FROM accounting.physical_fifo_expense_origins" if split_aware
                 else "SELECT *,1 FROM accounting.physical_fifo_origins")
        linked = await session.execute(text(query + "(:org, CAST(:entries AS integer[]))"),
                                       {"org": organization_id, "entries": sorted(shipped)})
        for entry_id, line_id, origin_entry, origin_line, destinations in linked:
            if destinations < 1:
                raise service.AccountingError("В проведённой выдаче не найдено назначение себестоимости партии.")
            shipment_origins[entry_id, line_id] = (origin_entry, origin_line)
            if destinations > 1:
                split_credits.add((entry_id, line_id))
    candidates = [(entry, line) for entry, line in rows if line.quantity is None]
    if not candidates:
        return VerifiedValueLines(shipment_origins=shipment_origins, split_credits=split_credits)
    candidate_keys = {(entry.id, line.id) for entry, line in candidates}
    candidate_entries = {entry.id: entry for entry, _ in candidates}
    v3_entries = {entry.id for entry, _ in candidates
                  if entry.operation == "inventory_late_cost"
                  and entry.rule_version == "late-cost-pool-v3"}
    pool_origins = {}
    if v3_entries:
        links_present = await session.scalar(text(
            "SELECT to_regclass('accounting.late_pool_inventory_value_link') IS NOT NULL"))
        if links_present is not True:
            raise service.AccountingError("V3 pool value adjustments require immutable acquisition links")
        link_rows = (await session.execute(text("""
            SELECT p.id AS package_id, p.late_entry_id,
                   link.value_entry_id, link.value_line_id,
                   link.acquisition_entry_id, link.acquisition_line_id
            FROM accounting.late_pool_package p
            LEFT JOIN accounting.late_pool_inventory_value_link link ON link.package_id=p.id
            WHERE p.organization_id=:org
        """), {"org": organization_id})).mappings().all()
        package_by_entry = {}
        for row in link_rows:
            entry_id = row["late_entry_id"]
            if entry_id not in v3_entries:
                continue
            prior = package_by_entry.setdefault(entry_id, row["package_id"])
            if prior != row["package_id"]:
                raise service.AccountingError("V3 pool entry has inconsistent immutable packages")
            if row["value_line_id"] is not None:
                key = (row["value_entry_id"], row["value_line_id"])
                origin = (row["acquisition_entry_id"], row["acquisition_line_id"])
                if key in pool_origins:
                    raise service.AccountingError("V3 pool value line has duplicate immutable origins")
                pool_origins[key] = origin
        if set(package_by_entry) != v3_entries:
            raise service.AccountingError("V3 pool value adjustment has no immutable package")
        for entry_id in sorted(v3_entries):
            await session.execute(text("SELECT accounting.verify_late_pool_package(:package)"),
                                  {"package": package_by_entry[entry_id]})
        missing = {key for key in candidate_keys if key[0] in v3_entries} - set(pool_origins)
        if missing:
            raise service.AccountingError("V3 pool value adjustment has no immutable acquisition origin")
    reversal_entries = {entry.id for entry, _ in candidates if entry.operation == service.POOL_EXPENSE_REVERSAL}
    if reversal_entries:
        origins = await session.execute(text("""
            SELECT * FROM accounting.pool_expense_reversal_origins(:org, CAST(:entries AS integer[]))
        """), {"org": organization_id, "entries": sorted(reversal_entries)})
        verified_reversals = {(entry_id, line_id): (origin_entry, origin_line)
                              for entry_id, line_id, origin_entry, origin_line in origins
                              if (entry_id, line_id) in candidate_keys}
        if {key for key in candidate_keys if key[0] in reversal_entries} != verified_reversals.keys():
            raise service.AccountingError("Строка сторно не содержит подтверждённой партии.")
        pool_origins.update(verified_reversals)
    output_entries = {entry.id for entry, _ in candidates if entry.operation == "production_output_cost_correction"}
    if output_entries:
        from modules.accounting.production_output_revisions import verify_value_entry

        for entry_id in sorted(output_entries):
            await verify_value_entry(session, organization_id, entry_id)
    procurement_entries = set(candidate_entries) - output_entries - v3_entries - reversal_entries
    if procurement_entries and procurement is None:
        raise service.AccountingError("Cost adjustments require the procurement source gateway")
    for entry_id in sorted(procurement_entries):
        await verify_receipt(session, organization_id, entry_id, procurement)
    return VerifiedValueLines(candidate_keys, pool_origins=pool_origins, shipment_origins=shipment_origins,
                              split_credits=split_credits)


def inventory_entries(org_id, first, last):
    period_expense = select(LateCostReceipt.entry_id).where(
        LateCostReceipt.entry_id == Entry.id,
        LateCostReceipt.organization_id == Entry.organization_id,
        LateCostReceipt.calculation["history"]["document"]["expense_scope"].as_string() == "period",
        Entry.rule_version.in_(("late-cost-byn-v1", "period-expense-fx-v1")),
    ).exists()
    return select(Entry).where(
        Entry.organization_id == org_id, Entry.posting_date.between(first, last),
        Entry.operation == "inventory_late_cost", ~period_expense,
    ).order_by(Entry.id)


async def latest_reopening_id(session, org_id, month):
    return await session.scalar(select(FinancialReopenReceipt.id).where(
        FinancialReopenReceipt.organization_id == org_id, FinancialReopenReceipt.from_month <= month,
    ).order_by(FinancialReopenReceipt.id.desc()).limit(1))


async def review_for_close(session, org_id, month, procurement):
    await service.lock_organization(session, org_id)
    first = date.fromisoformat(month + "-01")
    last = first.replace(day=monthrange(first.year, first.month)[1])
    # Transfers in the same quarter can raise a later month's generation.
    # A new reopening invalidates the review even if all source rows are unchanged.
    reopening_receipt_id = await latest_reopening_id(session, org_id, month)
    entries = (await session.scalars(inventory_entries(org_id, first, last))).all()
    sources = []
    for entry in entries:
        if procurement is None and entry.rule_version != "late-cost-pool-v3":
            raise service.AccountingError("Сервис проверки первичных документов расходов недоступен.")
        try:
            posting = await verify_receipt(session, org_id, entry.id, procurement, for_close=True)
            if not entry.source.startswith("procurement:additional-expense:"):
                raise service.AccountingError("Проводка расхода не связана с первичным документом.")
        except ValueError as exc:
            raise service.ClosingSourceBlocked(
                str(exc), f"Не удалось сверить себестоимость по проводке № {entry.id} за {month}. {exc}",
                source_document={
                    "kind": "late_cost_posting", "id": entry.id, "month": month,
                    "source": entry.source, "version": entry.source_version,
                    "detail_path": f"/accounting/organizations/{org_id}/entries/{entry.id}",
                },
            ) from exc
        sources.append({
            "entry_id": entry.id, "entry_digest": entry.digest, "source": entry.source,
            "source_version": entry.source_version, "posting_date": entry.posting_date.isoformat(),
            "lines": [line.model_dump(mode="json") for line in posting.lines],
        })
    basis = {"organization_id": org_id, "month": month,
             "reopening_receipt_id": reopening_receipt_id, "entries": sources}
    return {**basis, "digest": checksum(basis)}


async def active_closing_review(session, org_id, month, closed_generation, sources):
    receipts = (await session.scalars(select(FinancialCloseReceipt).where(
        FinancialCloseReceipt.organization_id == org_id, FinancialCloseReceipt.month == month,
        ~select(FinancialReopenItem.id).where(FinancialReopenItem.close_receipt_id == FinancialCloseReceipt.id).exists(),
    ))).all()
    if len(receipts) != 1 or closed_generation is None:
        return None
    receipt = receipts[0]
    proof = receipt.snapshot.get("late_cost_review")
    if not isinstance(proof, dict) or receipt.snapshot.get("closed_generation") != closed_generation:
        return None
    if ("reopening_receipt_id" in proof
            and proof["reopening_receipt_id"] != await latest_reopening_id(session, org_id, month)):
        return None
    rows = proof.get("entries")
    expected_review = receipt.command.get("expected_late_cost_review_digest")
    automatic_review = receipt.command.get("automatic_late_cost_review_digest")
    if (not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
        or proof.get("organization_id") != org_id or proof.get("month") != month
        or [(row.get("entry_id"), row.get("entry_digest")) for row in rows] != [tuple(row) for row in sources]
        or proof.get("digest") != checksum({key: value for key, value in proof.items() if key != "digest"})
        or (expected_review is not None and automatic_review is not None)
        or proof["digest"] != (expected_review or automatic_review)
        or receipt.command_digest != checksum(receipt.command)
        or receipt.digest != receipt_checksum(receipt)):
        return None
    return {"receipt_id": receipt.id, "receipt_digest": receipt.digest, "digest": proof["digest"],
            "reviewed_by": receipt.actor, "posting_count": len(rows)}


async def verify_receipt(session, organization_id, entry_id, procurement, *, for_close=False):
    """Caller authorizes organization access; no current-period recalculation."""
    await service.lock_organization(session, organization_id)
    entry = await session.get(Entry, entry_id)
    if entry is None or entry.organization_id != organization_id:
        raise service.AccountingError("Late cost has no matching source receipt")
    if entry.operation == "inventory_late_cost" and entry.rule_version == "late-cost-pool-v3":
        # V3 has no LateCostReceipt: its immutable package is the receipt.
        # Read it without replaying today's pools so later expenses can verify
        # the historical value movement that already belongs to this lot.
        from modules.accounting.late_pool_cost import load_package

        package = await load_package(session, organization_id, entry_id, for_close=for_close)
        if package.get("entry_id") != entry_id or package.get("organization_id") != organization_id:
            raise service.AccountingError("V3 late cost immutable package identity is inconsistent")
        preview = package.get("preview")
        if not isinstance(preview, dict):
            raise service.AccountingError("V3 late cost immutable package is incomplete")
        try:
            return PostingInput.model_validate(preview["posting"])
        except (KeyError, ValueError) as exc:
            raise service.AccountingError("V3 late cost immutable posting is invalid") from exc
    saved = await session.get(LateCostReceipt, entry_id)
    if saved is None or saved.organization_id != organization_id:
        raise service.AccountingError("Late cost has no matching source receipt")
    command = parse_command(saved.command)
    policy = await session.get(Policy, command.allocation.policy_id)
    if (policy is None or policy.organization_id != organization_id
        or policy.inventory_method not in {"specific", "fifo", "weighted_average"}
        or policy.effective_from > entry.posting_date or command.allocation.expected_version != saved.source_version):
        raise service.AccountingError("Late cost policy or source version is inconsistent")
    history = await expense_history(session, organization_id, saved.expense_id, saved.source_version,
        command.allocation.posting_date, procurement, before_entry_id=entry_id)
    # Verify the saved conversion independently of later currency directory changes.
    calculated = calculate(organization_id, saved.expense_id, command.allocation, policy, history)
    expected = (material_candidate if isinstance(command, MaterialLateCostCommand) else candidate)(calculated, command.accounts)
    if (calculated != saved.calculation or PostingInput.model_validate(saved.posting).model_dump() != expected.model_dump()
        or service.digest(expected) != saved.digest or entry.digest != saved.digest or entry.actor != saved.actor
        or (await actual_posting(session, entry)).model_dump() != expected.model_dump()):
        raise service.AccountingError("Late cost source, calculation or ledger package changed")
    return expected
