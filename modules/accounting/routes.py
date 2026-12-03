"""Organization-scoped APIs; application super-roles do not bypass book membership."""
from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response
from pydantic import ValidationError
from sqlalchemy import inspect, or_, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse

from core.db.errors import TRANSACTION_RETRY_DETAIL, is_retryable_transaction_error
from core.domain.models import Counterparty, Sku
from core.runtime.deps import get_core, get_session
from core.services.auth import (
    EffectiveIdentityLookupError,
    get_current_user,
    require_permission,
    resolve_effective_dev_user,
    resolve_effective_oidc_user,
)
from core.services.config import get_settings
from core.services.procurement import (
    ReceiptAccountingConfirmation,
    ReceiptAccountingOptions,
    ReceiptAutomaticOptions,
)
from modules.accounting import (
    automatic_bank_import,
    automatic_receipts,
    automatic_shipments,
    bank_account_mapping,
    bank_import,
    bank_statement,
    bank_statement_csv,
    byn_invoice_bank_receipt,
    closing_controls,
    contract_snapshot,
    employee_snapshot,
    fixed_assets,
    foreign_trade_register,
    fx_bank_settlement_preview,
    fx_receipt_auto_post,
    fx_return_settlement,
    fx_revaluation,
    fx_settlement_preview,
    inbound_vat_evidence,
    input_vat,
    input_vat_correction_workpaper,
    input_vat_register,
    inventory_cost,
    inventory_issues,
    manual_documents,
    opening_import,
    opening_stock,
    order_snapshot,
    output_vat_register,
    payroll_applicability_review,
    payroll_candidate,
    payroll_employment,
    payroll_evidence_files,
    payroll_organization_review,
    payroll_population,
    payroll_rule_set,
    payroll_workpaper,
    payroll_workpaper_review,
    period_expense_correction,
    reconciliation,
    repair_accounting,
    reports,
    sales,
    seller_profiles,
    service,
    settlement_document_snapshot,
    settlement_offsets,
    shipment_document_drafts,
    shipment_drafts,
    shipment_return_basis,
    shipment_return_reconciliation,
    shipment_source_cost,
    shipment_source_valuation,
    specific_zero_value_issue,
    statutory_requirements,
    supplier_expense_calendar,
    trade_settlement_report,
)
from modules.accounting.assembly_estimate import AssemblyEstimateInput
from modules.accounting.documents import BankDocument, preview_bank
from modules.accounting.fixed_assets import (
    FixedAssetDepreciationConfirmInput,
    FixedAssetDepreciationInput,
    FixedAssetRegisterConfirmInput,
    FixedAssetRegisterInput,
)
from modules.accounting.foreign_trade_register import (
    ForeignTradeRegisterConfirmInput,
    ForeignTradeRegisterInput,
)
from modules.accounting.inbound_vat_evidence import (
    InboundVatEvidenceFileInput,
    InboundVatEvidenceKind,
)
from modules.accounting.input_vat_correction_workpaper import (
    InboundVatCorrectionWorkpaperConfirmInput,
    InboundVatCorrectionWorkpaperInput,
)
from modules.accounting.input_vat_register import (
    InputVatRegisterConfirmInput,
    InputVatRegisterInput,
)
from modules.accounting.late_cost_commands import LateCostConfirmation
from modules.accounting.late_cost_receipts import (
    LateCostCommand,
    PoolLateCostCommand,
    physical_fifo_available,
)
from modules.accounting.late_material_cost import MaterialLateCostConfirmation
from modules.accounting.late_pool_cost import PoolLateCostConfirmation
from modules.accounting.models import (
    AccessGrant,
    Account,
    CatalogAdoption,
    Entry,
    Inbox,
    InventoryIssueReceipt,
    Line,
    Organization,
    PayrollEvidenceFile,
    PayrollRuleSet,
    Period,
    Policy,
    SourceBinding,
    SourceControl,
)
from modules.accounting.output_vat_register import (
    OutputVatRegisterConfirmInput,
    OutputVatRegisterInput,
)
from modules.accounting.payroll_applicability_review import PayrollApplicabilityInput
from modules.accounting.payroll_calculation import PayrollComponentPreviewInput
from modules.accounting.payroll_employment import PayrollEmploymentInput
from modules.accounting.payroll_evidence_files import PayrollEvidenceFileInput, PayrollEvidenceKind
from modules.accounting.payroll_import import (
    PayrollAccrualConfirmInput,
    PayrollAccrualInput,
)
from modules.accounting.payroll_organization_review import PayrollOrganizationInput
from modules.accounting.payroll_population import PayrollPopulationInput
from modules.accounting.payroll_rule_set import PayrollRuleSetInput
from modules.accounting.payroll_statutory import (
    PayrollStatutoryConfirmInput,
    PayrollStatutoryInput,
)
from modules.accounting.payroll_workpaper import PayrollWorkpaperInput
from modules.accounting.payroll_workpaper_review import PayrollWorkpaperReviewInput
from modules.accounting.period_expense_correction import CorrectionConfirmInput, CorrectionInput
from modules.accounting.period_expense_reversal import ReversalConfirmInput, ReversalInput
from modules.accounting.production_cost_correction import (
    ProductionOverheadCorrectionConfirm,
    ProductionOverheadCorrectionPreview,
    ProductionOverheadCorrectionWithdraw,
)
from modules.accounting.production_cost_posting import (
    ProductionOverheadConfirm,
    ProductionOverheadWithdraw,
)
from modules.accounting.production_cost_review import ProductionCostReviewInput
from modules.accounting.production_labor_cost import (
    ProductionLaborConfirmInput,
    ProductionLaborInput,
)
from modules.accounting.production_material_cost import (
    ProductionMaterialIssuePostingConfirmInput,
    ProductionMaterialIssuePostingInput,
    ProductionMaterialIssuePreviewInput,
)
from modules.accounting.production_output_cost_workflow import (
    ProductionOutputCostConfirmInput,
    ProductionOutputCostPreviewInput,
)
from modules.accounting.production_output_transfer import (
    ProductionOutputTransferConfirmInput,
    ProductionOutputTransferInput,
)
from modules.accounting.purchases import PurchaseDocument, preview_purchase
from modules.accounting.repair_accounting import (
    RepairAccountingConfirmInput,
    RepairAccountingInput,
)
from modules.accounting.schemas import (
    AccountInput,
    BankAccountMappingCloseInput,
    BankAccountMappingInput,
    CatalogAdoptionInput,
    CloseInput,
    FinancialCloseInput,
    FinancialMonthAutoCloseInput,
    FinancialQuarterCloseInput,
    FinancialReopenConfirmInput,
    FxRevaluationConfirmInput,
    FxRevaluationInput,
    GrantInput,
    ImportInput,
    InventoryIssueConfirm,
    InventoryIssueDocument,
    InventoryIssuePreviewInput,
    InventoryLotQuery,
    LateCostPreviewInput,
    OrganizationInput,
    PolicyInput,
    PostingInput,
    ReconciliationConfirmInput,
    ReconciliationInput,
    ReconciliationIssueInput,
    ReopenInput,
    SellerProfileInput,
    SourceBindingInput,
    StatutoryRequirementInput,
)
from modules.accounting.settlement_offsets import (
    SettlementOffsetConfirmInput,
    SettlementOffsetInput,
)
from modules.accounting.shipment_document_draft import build as build_shipment_document_draft
from modules.accounting.shipment_preview import (
    ShipmentBasisConfirm,
    ShipmentConfirmInput,
    ShipmentPlanInput,
)
from modules.sales.access import get_deal_access
from modules.sales.accounting_ownership import invoice_receipt_context
from modules.wms.models import WarehouseDirectory

router = APIRouter(tags=["Бухгалтерия"])


@router.get("/catalog")
async def get_catalog(user=Depends(get_current_user)):
    from modules.accounting.catalog import catalogue

    subject(user)
    return catalogue()


@router.get("/catalog/accounts")
async def catalog_accounts(user=Depends(get_current_user)):
    data = await get_catalog(user)
    return [{**row, "edition_status": "Доступный официальный текст — до 28.12.2022; первичная сверка применимой редакции продолжается"}
            for row in data["accounts"]]


def serialize(row):
    return {c.key: str(value) if isinstance(value := getattr(row, c.key), Decimal) else value
            for c in inspect(row).mapper.column_attrs}


def subject(user):
    if not user.roles or any(r in user.roles for r in ("Гость", "onboarding")):
        raise HTTPException(403, "Accounting access denied")
    value = user.keycloak_user_id or user.username
    if not value or value == "anonymous":
        raise HTTPException(403, "An identified user is required")
    return value


async def transaction(session=Depends(get_session)):
    try:
        yield session
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise HTTPException(409, "Conflicting accounting record") from exc
    except ValueError as exc:
        await session.rollback()
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        await session.rollback()
        if is_retryable_transaction_error(exc):
            raise HTTPException(409, TRANSACTION_RETRY_DETAIL.copy()) from exc
        raise


async def organization_role(session, org_id, actor):
    """Authorize again after the org lock; membership changes use that lock too."""
    query = select(AccessGrant.role).where(
        AccessGrant.organization_id == org_id, AccessGrant.subject == actor,
    )
    # Reject an unrelated organization without acquiring its transaction lock.
    if await session.scalar(query) not in {"reader", "accountant", "chief"}:
        raise HTTPException(403, "No access to this organization's books")
    await service.lock_organization(session, org_id)
    role = await session.scalar(query)
    if role not in {"reader", "accountant", "chief"}:
        raise HTTPException(403, "No access to this organization's books")
    return role


async def current_member(session, org_id, user):
    """Book membership and effective identity, both checked after the book lock."""
    actor = subject(user)
    role = await organization_role(session, org_id, actor)
    # Middleware identity predates a possible wait on the organization lock.
    # Reuse the same local-status/claim policy against current persisted data.
    from config.access import is_package_allowed

    try:
        if user.keycloak_user_id:
            fresh = await resolve_effective_oidc_user(user, session)
        elif get_settings().auth_mode == "dev":
            fresh = await resolve_effective_dev_user(user, session)
        else:
            fresh = user
    except EffectiveIdentityLookupError as exc:
        raise HTTPException(403, "Current accounting access could not be verified") from exc
    if (subject(fresh) != actor or fresh.local_status not in {None, "active"}
            or fresh.crm_restricted or not is_package_allowed("accounting", fresh.roles)):
        raise HTTPException(403, "Accounting access denied")
    return actor, role


async def member(request: Request, session=Depends(transaction, scope="function"), user=Depends(get_current_user)):
    actor, role = await current_member(session, int(request.path_params["org_id"]), user)
    if request.method != "GET" and role == "reader":
        raise HTTPException(403, "Read-only accounting access")
    return session, actor, role


def chief(ctx):
    if ctx[2] != "chief":
        raise HTTPException(403, "Chief accountant access required")


def valid_month(month):
    try:
        parsed = date.fromisoformat(month + "-01")
        if parsed.strftime("%Y-%m") != month:
            raise ValueError()
    except ValueError as exc:
        raise HTTPException(422, "Month must be YYYY-MM") from exc


@router.get("/organizations")
async def organizations(session=Depends(transaction, scope="function"), user=Depends(get_current_user)):
    actor = subject(user)
    rows = (await session.scalars(select(Organization).join(
        AccessGrant, AccessGrant.organization_id == Organization.id
    ).where(AccessGrant.subject == actor))).all()
    return [serialize(row) for row in rows]


@router.post("/organizations", status_code=201)
async def create_organization(data: OrganizationInput, session=Depends(transaction, scope="function"),
                              user=Depends(get_current_user)):
    actor = subject(user)
    if not set(user.roles) & {"director", "admin", "Админ", "Директор"}:
        raise HTTPException(403, "Organization creation requires director/admin")
    row = Organization(**data.model_dump())
    session.add(row)
    await session.flush()
    session.add(AccessGrant(organization_id=row.id, subject=actor, role="chief"))
    service.audit(session, row.id, actor, "organization_created", {"unp": row.unp})
    return serialize(row)


@router.put("/organizations/{org_id}/members")
async def grant(org_id: int, data: GrantInput, ctx=Depends(member)):
    chief(ctx)
    session, actor, _ = ctx
    await service.lock_organization(session, org_id)
    if data.subject == actor:
        raise HTTPException(422, "Use another chief to change your own membership")
    row = await session.scalar(select(AccessGrant).where(
        AccessGrant.organization_id == org_id, AccessGrant.subject == data.subject,
    ))
    if row is None:
        row = AccessGrant(organization_id=org_id, **data.model_dump())
        session.add(row)
    else:
        row.role = data.role
    service.audit(session, org_id, actor, "membership_changed", data.model_dump())
    await session.flush()
    return serialize(row)


@router.get("/organizations/{org_id}/accounts")
async def accounts(org_id: int, on: date, ctx=Depends(member)):
    return [serialize(row) for row in (await service.accounts_on(ctx[0], org_id, on)).values()]


@router.get("/organizations/{org_id}/catalog-adoptions")
async def catalog_adoptions(org_id: int, ctx=Depends(member)):
    rows = (await ctx[0].scalars(select(CatalogAdoption).where(
        CatalogAdoption.organization_id == org_id,
    ).order_by(CatalogAdoption.effective_from.desc(), CatalogAdoption.id.desc()))).all()
    return [service.catalog_adoption_result(row) for row in rows]


@router.post("/organizations/{org_id}/catalog-adoptions", status_code=201)
async def create_catalog_adoption(org_id: int, data: CatalogAdoptionInput, ctx=Depends(member)):
    chief(ctx)
    try:
        replay = await service.catalog_adoption_replay(ctx[0], org_id, data)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    if replay is not None:
        return replay
    await ensure_future_version(ctx[0], org_id, data.effective_from)
    try:
        row = await service.create_catalog_adoption(ctx[0], org_id, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    service.audit(ctx[0], org_id, ctx[1], "catalog_adoption_created", {
        "catalog_adoption_id": row["catalog_adoption_id"],
        "effective_from": row["effective_from"],
        "catalog_version": row["catalog_version"],
    })
    return row


@router.get("/organizations/{org_id}/seller-profiles")
async def seller_profile_versions(org_id: int, ctx=Depends(member)):
    from modules.accounting.models import SellerProfile
    rows = (await ctx[0].scalars(select(SellerProfile).where(
        SellerProfile.organization_id == org_id,
    ).order_by(SellerProfile.revision.desc()).limit(100))).all()
    return [seller_profiles.result(row) for row in rows]


@router.get("/organizations/{org_id}/seller-profile-access")
async def seller_profile_access(org_id: int, response: Response, ctx=Depends(member)):
    response.headers["Cache-Control"] = "private, no-store"
    return {"organization_id": org_id, "can_confirm": ctx[2] == "chief"}


@router.get("/organizations/{org_id}/seller-profile")
async def seller_profile_on(org_id: int, on: date, currency: str, ctx=Depends(member)):
    return await seller_profiles.current(ctx[0], org_id, on, currency)


@router.post("/organizations/{org_id}/seller-profiles", status_code=201)
async def create_seller_profile(org_id: int, data: SellerProfileInput, ctx=Depends(member)):
    chief(ctx)
    result = await seller_profiles.create(ctx[0], org_id, data, ctx[1])
    return result


async def ensure_future_version(session, org_id, effective):
    await service.lock_organization(session, org_id)
    latest = await session.scalar(select(Entry.posting_date).where(
        Entry.organization_id == org_id
    ).order_by(Entry.posting_date.desc()).limit(1))
    if latest and effective <= latest:
        raise service.AccountingError("New configuration must take effect after posted history")


@router.post("/organizations/{org_id}/accounts", status_code=201)
async def create_account(org_id: int, data: AccountInput, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.additional_expense_auto_post import ACCOUNT_EVENT

    chief(ctx)
    await ensure_future_version(ctx[0], org_id, data.valid_from)
    adoption = await service.catalog_adoption_on(ctx[0], org_id, data.valid_from)
    row = Account(organization_id=org_id,
                  catalog_adoption_id=adoption.id if adoption is not None else None,
                  **data.model_dump())
    ctx[0].add(row)
    service.audit(ctx[0], org_id, ctx[1], "account_version_created", data.model_dump(mode="json"))
    await ctx[0].flush()
    if ctx[0].get_bind().dialect.name == "postgresql":
        core.services.event_bus.emit(ctx[0], ACCOUNT_EVENT, {"organization_id": org_id, "account_id": row.id})
    return serialize(row)


@router.get("/organizations/{org_id}/policies")
async def policies(org_id: int, ctx=Depends(member)):
    rows = (await ctx[0].scalars(select(Policy).where(Policy.organization_id == org_id))).all()
    return [serialize(row) for row in rows]


@router.get("/organizations/{org_id}/purchase-posting-selector")
async def purchase_posting_selector(org_id: int, kind: Literal["sku", "category", "supplier"],
                                    selector_id: int = Query(gt=0, le=2147483647), ctx=Depends(member)):
    chief(ctx)
    from core.domain.reference import NomenclatureCategory
    from modules.procurement.models import Supplier
    model = {"sku": Sku, "category": NomenclatureCategory, "supplier": Supplier}[kind]
    row = await ctx[0].get(model, selector_id)
    if row is None or (row.status != "active" if kind == "supplier" else not row.is_active):
        raise HTTPException(404, "Активная карточка для правила не найдена")
    return {"organization_id": org_id, "kind": kind, "id": row.id,
            "title": row.title if kind == "sku" else row.name}


@router.post("/organizations/{org_id}/policies", status_code=201)
async def create_policy(org_id: int, data: PolicyInput, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting import additional_expense_auto_post

    chief(ctx)
    await ensure_future_version(ctx[0], org_id, data.effective_from)
    if data.financial_closing is not None:
        from modules.accounting.closing_policy import validate_accounts
        await validate_accounts(ctx[0], org_id, data.effective_from, data.financial_closing)
    if data.production_costing is not None:
        from modules.accounting.production_cost_policy import (
            validate_accounts as validate_production_accounts,
        )
        await validate_production_accounts(ctx[0], org_id, data.effective_from, data.production_costing)
    if data.currency_revaluation is not None:
        await fx_revaluation.validate_policy(ctx[0], org_id, data.effective_from, data.currency_revaluation)
    if data.document_posting is not None:
        if data.document_posting.auto_post_shipments and (
            data.inventory_method not in {"specific", "fifo", "weighted_average"} or data.document_posting.sales is None
        ):
            raise HTTPException(422, "Для автопроведения нужны счета реализации и поддерживаемый метод списания запасов.")
        if data.document_posting.auto_post_shipments and data.inventory_method == "fifo":
            if not await physical_fifo_available(ctx[0]):
                raise HTTPException(422, "Для автопроведения FIFO требуется обновление схемы учёта отгрузок.")
        if (data.document_posting.auto_post_shipments and data.inventory_method == "weighted_average"
                and not await shipment_source_cost.weighted_posting_available(ctx[0])):
            raise HTTPException(422, "Для автопроведения по средней стоимости требуется обновление схемы учёта отгрузок.")
        await automatic_receipts.validate_settings(ctx[0], org_id, data.effective_from, data.document_posting)
        try:
            await additional_expense_auto_post.validate_settings(ctx[0], org_id, data.effective_from, data.document_posting)
        except service.AccountingError as exc:
            raise HTTPException(422, str(exc)) from exc
        if data.document_posting.bank is not None:
            await automatic_bank_import.validate_settings(ctx[0], org_id, data.effective_from, data.document_posting.bank)
        if data.document_posting.sales is not None:
            await automatic_shipments.validate_settings(ctx[0], org_id, data.effective_from, data.document_posting.sales)
        trusted_fx = data.document_posting.trusted_fx_statement_mapping_ids
        if trusted_fx:
            if not data.normative_verified or data.currency_revaluation is None:
                raise HTTPException(422, "Автопроведение валютных оплат требует утверждённой валютной политики.")
            try:
                await fx_receipt_auto_post.validate_setting(ctx[0], org_id, data.effective_from, trusted_fx)
            except service.AccountingError as exc:
                raise HTTPException(422, str(exc)) from exc
        trusted_byn = data.document_posting.trusted_byn_statement_mapping_ids
        if trusted_byn:
            bank = data.document_posting.bank
            buyer = bank.rules.get("buyer_receipt") if bank else None
            if (not data.normative_verified or buyer is None or buyer.direction != "receipt"
                    or buyer.cash_activity != "operating" or buyer.settlement_account.split(".", 1)[0] != "62"):
                raise HTTPException(422, "Для автоматического разнесения BYN утвердите правило поступления на счёт 62.")
            try:
                await fx_receipt_auto_post.validate_setting(ctx[0], org_id, data.effective_from, trusted_byn, currencies=("BYN",))
            except service.AccountingError as exc:
                raise HTTPException(422, str(exc)) from exc
    row = Policy(organization_id=org_id, approved_by=ctx[1], **data.model_dump(exclude_none=True))
    ctx[0].add(row)
    service.audit(ctx[0], org_id, ctx[1], "policy_approved", data.model_dump(mode="json"))
    await ctx[0].flush()
    if data.normative_verified and data.document_posting and data.document_posting.auto_post_additional_expenses:
        core.services.event_bus.emit(ctx[0], additional_expense_auto_post.POLICY_EVENT,
                                     {"organization_id": org_id, "policy_id": row.id})
    return serialize(row)


@router.get("/organizations/{org_id}/source-bindings")
async def source_bindings(org_id: int, ctx=Depends(member)):
    return [serialize(row) for row in (await ctx[0].scalars(select(SourceBinding).where(
        SourceBinding.organization_id == org_id,
    ).order_by(SourceBinding.id))).all()]


@router.post("/organizations/{org_id}/source-bindings", status_code=201)
async def bind_source(org_id: int, data: SourceBindingInput, ctx=Depends(member)):
    chief(ctx)
    await service.lock_organization(ctx[0], org_id)
    if data.source_type == "logistics_import":
        # ImportShipment has no inferred legal owner. A chief must bind the
        # exact existing logistics source before accounting may use it.
        from modules.logistics.models import ImportShipment

        if await ctx[0].get(ImportShipment, data.source_id) is None:
            raise HTTPException(404, "Logistics import source was not found; no implicit company assignment is allowed")
    if data.source_type == "finance_bank_transaction":
        # Bank polling has no legal-entity default.  A chief must bind the
        # exact imported row before accounting can use it for this company.
        from modules.finance.models import BankTransaction

        if data.ownership != "own":
            raise HTTPException(422, "A bank transaction can only be bound as an own-company source")
        bank_source = await ctx[0].scalar(select(BankTransaction).where(
            BankTransaction.id == data.source_id,
        ).with_for_update().execution_options(populate_existing=True))
        if bank_source is None:
            raise HTTPException(404, "Imported bank transaction was not found; no implicit company assignment is allowed")
    previous = await ctx[0].scalar(select(SourceBinding).where(
        SourceBinding.source_type == data.source_type, SourceBinding.source_id == data.source_id,
    ))
    if previous is not None:
        if previous.organization_id == org_id and previous.ownership == data.ownership and previous.evidence == data.evidence:
            return serialize(previous)
        raise HTTPException(409, "Source ownership has already been recorded; review the existing decision")
    if data.source_type == "finance_bank_transaction":
        closed_periods = select(Period.id).where(
            Period.organization_id == org_id, Period.closed.is_(True),
        )
        if bank_source.occurred_on is not None:
            closed_periods = closed_periods.where(Period.month >= bank_source.occurred_on.strftime("%Y-%m"))
        if await ctx[0].scalar(closed_periods.limit(1)) is not None:
            raise HTTPException(409, "Bank source affects a closed period; review reopening before binding")
    row = SourceBinding(organization_id=org_id, actor=ctx[1], **data.model_dump())
    ctx[0].add(row)
    await ctx[0].flush()
    service.audit(ctx[0], org_id, ctx[1], "source_ownership_recorded", {"binding_id": row.id, **data.model_dump()})
    return serialize(row)


@router.get("/organizations/{org_id}/bank-account-mappings")
async def bank_account_mappings(org_id: int, provider: str | None = None,
                                external_account: str | None = None, currency: str | None = None,
                                at: date | None = None, include_closed: bool = False, ctx=Depends(member)):
    rows = await bank_account_mapping.list_for(ctx[0], org_id, provider=provider,
                                               external_account=external_account, currency=currency,
                                               on=at, include_closed=include_closed)
    return [bank_account_mapping.result(row) for row in rows]


@router.get("/organizations/{org_id}/bank-account-mappings/{mapping_id}")
async def bank_account_mapping_by_id(org_id: int, mapping_id: int, ctx=Depends(member)):
    return bank_account_mapping.result(await bank_account_mapping.get_one(ctx[0], org_id, mapping_id))


@router.post("/organizations/{org_id}/bank-account-mappings", status_code=201)
async def create_bank_account_mapping(org_id: int, data: BankAccountMappingInput, ctx=Depends(member)):
    chief(ctx)
    await service.lock_organization(ctx[0], org_id)
    row, predecessor_before, predecessor = await bank_account_mapping.create(ctx[0], org_id, data, ctx[1])
    if predecessor_before is not None:
        service.audit(ctx[0], org_id, ctx[1], "bank_account_mapping_closed", {
            "before": predecessor_before,
            "after": bank_account_mapping.result(predecessor),
        })
    service.audit(ctx[0], org_id, ctx[1], "bank_account_mapping_created",
                  {"mapping": bank_account_mapping.result(row)})
    return bank_account_mapping.result(row)


@router.post("/organizations/{org_id}/bank-account-mappings/{mapping_id}/close")
async def close_bank_account_mapping(org_id: int, mapping_id: int, data: BankAccountMappingCloseInput,
                                     ctx=Depends(member)):
    chief(ctx)
    await service.lock_organization(ctx[0], org_id)
    row, before = await bank_account_mapping.close(ctx[0], org_id, mapping_id, data)
    service.audit(ctx[0], org_id, ctx[1], "bank_account_mapping_closed", {
        "before": before,
        "after": {**bank_account_mapping.result(row), "close_evidence": data.evidence},
    })
    return bank_account_mapping.result(row)


@router.get("/organizations/{org_id}/periods/{month}/statutory-requirements")
async def statutory_requirements_for_period(org_id: int, month: str, ctx=Depends(member)):
    valid_month(month)
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    return await statutory_requirements.effective_for(
        ctx[0], org_id, date.fromisoformat(month + "-01"),
    )


@router.post("/organizations/{org_id}/statutory-requirements", status_code=201)
async def create_statutory_requirement(org_id: int, data: StatutoryRequirementInput,
                                        ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    row = await statutory_requirements.create(ctx[0], org_id, data, ctx[1])
    service.audit(ctx[0], org_id, ctx[1], "statutory_requirement_created", {
        "requirement_id": row["requirement_id"], "kind": row["kind"],
        "code": row["code"], "revision": row["revision"],
    })
    return row


@router.post("/organizations/{org_id}/preview")
async def preview(org_id: int, data: PostingInput, ctx=Depends(member)):
    accounts, policy = await service.preview_posting(ctx[0], org_id, data)
    if data.operation == "manual":
        try:
            await manual_documents.verify_new_manual_references(ctx[0], org_id, data)
        except service.AccountingError as exc:
            raise HTTPException(422, str(exc)) from exc
    return {"digest": service.digest(data), "normative_verified": policy.normative_verified,
            "lines": [{**line.model_dump(mode="json"), "title": accounts[line.account].title}
                      for line in data.lines], "explanation": data.explanation}


@router.get("/organizations/{org_id}/manual-employees")
async def manual_employee_options(org_id: int, on: date, response: Response,
                                  q: str = Query(default="", max_length=100), ctx=Depends(member)):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        items = await employee_snapshot.options(ctx[0], org_id, on, q)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"organization_id": org_id, "on": on.isoformat(), "items": items}


@router.get("/organizations/{org_id}/manual-orders")
async def manual_order_options(org_id: int, response: Response,
                               q: str = Query(default="", max_length=100), ctx=Depends(member)):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        items = await order_snapshot.options(ctx[0], org_id, q)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"organization_id": org_id, "items": items}


@router.get("/organizations/{org_id}/manual-documents")
async def manual_document_list(org_id: int, before_id: int | None = Query(default=None, gt=0),
                               ctx=Depends(member)):
    return await manual_documents.list_documents(ctx[0], org_id, before_id)


@router.get("/organizations/{org_id}/manual-documents/{document_id}")
async def manual_document_detail(org_id: int, document_id: int, response: Response,
                                 expected_version: int | None = Query(default=None, ge=1), ctx=Depends(member)):
    result = await manual_documents.detail(ctx[0], org_id, document_id, expected_version=expected_version)
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/manual-documents", status_code=201)
async def manual_document_create(org_id: int, data: manual_documents.ManualDocumentCreate,
                                 ctx=Depends(member)):
    try:
        return await manual_documents.create(ctx[0], org_id, data, ctx[1], ctx[2])
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.put("/organizations/{org_id}/manual-documents/{document_id}")
async def manual_document_edit(org_id: int, document_id: int,
                               data: manual_documents.ManualDocumentEdit,
                               ctx=Depends(member)):
    try:
        return await manual_documents.edit(ctx[0], org_id, document_id, data, ctx[1], ctx[2])
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/organizations/{org_id}/manual-documents/{document_id}/post")
async def manual_document_post(org_id: int, document_id: int,
                               data: manual_documents.ManualDocumentPost,
                               ctx=Depends(member), core=Depends(get_core)):
    try:
        return await manual_documents.post(ctx[0], org_id, document_id, data,
                                           ctx[1], ctx[2], core.services.event_bus)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/organizations/{org_id}/manual-documents/{document_id}/void")
async def manual_document_void(org_id: int, document_id: int,
                               data: manual_documents.ManualDocumentVoidInput,
                               ctx=Depends(member)):
    return await manual_documents.void_document(ctx[0], org_id, document_id, data, ctx[1])


@router.post("/organizations/{org_id}/entries", status_code=201)
async def create_entry(org_id: int, data: PostingInput, ctx=Depends(member), core=Depends(get_core)):
    if data.correction_of or data.opening:
        chief(ctx)
    if data.operation == "manual":
        try:
            await service.lock_organization(ctx[0], org_id)
            await manual_documents.verify_new_manual_references(ctx[0], org_id, data)
        except service.AccountingError as exc:
            raise HTTPException(422, str(exc)) from exc
    return serialize(await service.post(ctx[0], org_id, data, ctx[1], core.services.event_bus))


@router.post("/organizations/{org_id}/bank/preview")
async def bank_preview(org_id: int, data: BankDocument, ctx=Depends(member)):
    posting, accounts, policy = await preview_bank(ctx[0], org_id, data)
    return {"posting": posting.model_dump(mode="json"), "digest": service.digest(posting),
            "normative_verified": policy.normative_verified,
            "lines": [{**line.model_dump(mode="json"), "title": accounts[line.account].title}
                      for line in posting.lines]}


@router.post("/organizations/{org_id}/bank/confirm", status_code=201)
async def bank_confirm(org_id: int, data: BankDocument, ctx=Depends(member), core=Depends(get_core)):
    await service.lock_organization(ctx[0], org_id)
    posting, _, _ = await preview_bank(ctx[0], org_id, data)
    return serialize(await service.post(ctx[0], org_id, posting, ctx[1], core.services.event_bus))


@router.post("/organizations/{org_id}/bank-statement/sources", status_code=201)
async def import_statement_source(org_id: int, data: bank_statement.StatementImportInput,
                                  ctx=Depends(member), core=Depends(get_core), user=Depends(get_current_user)):
    chief(ctx)
    try:
        row = await bank_statement.ingest(ctx[0], org_id, data.line, evidence=data.evidence, actor=ctx[1])
        snapshot = bank_import.source_snapshot(row)
        source_digest = bank_import._digest(snapshot)
        if row.currency == "BYN" and row.direction == "receipt":
            automatic_result = await byn_invoice_bank_receipt.at_attested_intake(ctx[0], core, user, org_id, row.id, ctx[1])
        else:
            automatic_result = await fx_receipt_auto_post.at_attested_intake(
                ctx[0], org_id, row, source_digest, ctx[1], core.services.event_bus,
            )
        return {"organization_id": org_id, "source_transaction_id": row.id,
                "source_snapshot": snapshot, "source_digest": source_digest,
                **({"automatic_result": automatic_result} if automatic_result is not None else {})}
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/organizations/{org_id}/fx-settlement/preview")
async def preview_fx_settlement(org_id: int, data: fx_settlement_preview.SettlementPreviewInput, ctx=Depends(member)):
    try:
        return await fx_settlement_preview.preview(ctx[0], org_id, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/organizations/{org_id}/fx-bank-settlement/preview")
async def preview_fx_bank_settlement(org_id: int, data: fx_bank_settlement_preview.FxBankSettlementPreviewInput,
                                     ctx=Depends(member)):
    try:
        return await fx_bank_settlement_preview.preview(ctx[0], org_id, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/organizations/{org_id}/bank-statement/csv/preview")
async def preview_statement_csv(org_id: int, data: bank_statement_csv.CsvInput, ctx=Depends(member)):
    chief(ctx)
    try:
        return bank_statement_csv.preview(org_id, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/organizations/{org_id}/bank-statement/csv/confirm")
async def confirm_statement_csv(org_id: int, data: bank_statement_csv.CsvConfirmInput, ctx=Depends(member),
                                core=Depends(get_core), user=Depends(get_current_user)):
    chief(ctx)
    async def match_receipt(source_id):
        return await byn_invoice_bank_receipt.at_attested_intake(ctx[0], core, user, org_id, source_id, ctx[1])

    try:
        return await bank_statement_csv.confirm(ctx[0], org_id, data, ctx[1], on_receipt=match_receipt)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/organizations/{org_id}/bank-import/byn-invoice/{source_id}")
async def byn_bank_invoice_options(org_id: int, source_id: int, response: Response,
                                  after_id: int = Query(0, ge=0), ctx=Depends(invoice_receipt_context),
                                  core=Depends(get_core), user=Depends(get_current_user)):
    session, _, access = ctx
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await byn_invoice_bank_receipt.options(session, core, user, org_id, source_id,
                                                     access=access, after_id=after_id)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/organizations/{org_id}/bank-import/byn-invoice/{source_id}", status_code=201)
async def byn_bank_invoice_confirm(org_id: int, source_id: int, data: byn_invoice_bank_receipt.AllocationCommand,
                                  response: Response, ctx=Depends(invoice_receipt_context), core=Depends(get_core),
                                  user=Depends(get_current_user)):
    session, actor, access = ctx
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await byn_invoice_bank_receipt.confirm(session, core, user, org_id, source_id, actor, data, access=access)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/organizations/{org_id}/bank-import/preview")
async def bank_import_preview(org_id: int, data: bank_import.BankImportInput, ctx=Depends(member)):
    try:
        return await bank_import.prepare(ctx[0], org_id, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/organizations/{org_id}/bank-import/confirm", status_code=201)
async def bank_import_confirm(org_id: int, data: bank_import.BankImportConfirmInput,
                              ctx=Depends(member), core=Depends(get_core)):
    try:
        row = await bank_import.confirm(ctx[0], org_id, data, ctx[1], core.services.event_bus)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    return serialize(row)


@router.get("/organizations/{org_id}/bank-import/auto-rules")
async def automatic_bank_rules(org_id: int, on: date, ctx=Depends(member)):
    try:
        return await automatic_bank_import.options(ctx[0], org_id, on)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/organizations/{org_id}/bank-import/auto-preview")
async def automatic_bank_preview(org_id: int, data: automatic_bank_import.BankAutomaticInput, ctx=Depends(member)):
    try:
        return await automatic_bank_import.prepare(ctx[0], org_id, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/organizations/{org_id}/bank-import/auto-confirm", status_code=201)
async def automatic_bank_confirm(org_id: int, data: automatic_bank_import.BankAutomaticConfirmation,
                                 ctx=Depends(member), core=Depends(get_core)):
    try:
        row = await automatic_bank_import.confirm(ctx[0], org_id, data, ctx[1], core.services.event_bus)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    return serialize(row)


@router.get("/organizations/{org_id}/bank-import")
async def bank_import_register(org_id: int, ctx=Depends(member)):
    return [serialize(row) for row in await bank_import.list_imports(ctx[0], org_id)]


@router.get("/organizations/{org_id}/bank-import/candidates")
async def bank_import_candidates(org_id: int, pending_through: date | None = None, ctx=Depends(member)):
    return await bank_import.list_candidates(
        ctx[0], org_id, include_unbound=ctx[2] == "chief", pending_through=pending_through,
    )


@router.post("/organizations/{org_id}/settlement-offsets/preview")
async def settlement_offset_preview(org_id: int, data: SettlementOffsetInput,
                                    ctx=Depends(member), core=Depends(get_core),
                                    user=Depends(get_current_user)):
    try:
        return await settlement_offsets.prepare(ctx[0], org_id, user, data, core.services.accounting)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/organizations/{org_id}/settlement-offsets/confirm", status_code=201)
async def settlement_offset_confirm(org_id: int, data: SettlementOffsetConfirmInput,
                                    ctx=Depends(member), core=Depends(get_core),
                                    user=Depends(get_current_user)):
    try:
        row = await settlement_offsets.confirm(ctx[0], org_id, user, data,
                                               core.services.accounting, ctx[1],
                                               core.services.event_bus)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    return serialize(row)


@router.get("/organizations/{org_id}/settlement-offsets")
async def settlement_offset_register(org_id: int, ctx=Depends(member)):
    return [serialize(row) for row in await settlement_offsets.list_offsets(ctx[0], org_id)]


async def require_existing_direct_purchase(session, org_id: int, data: PurchaseDocument) -> None:
    """Keep exact legacy retries readable; new primary receipts belong to Procurement."""
    existing = await session.scalar(select(Entry.id).where(
        Entry.organization_id == org_id, Entry.source == data.source,
        Entry.source_version == data.source_version,
        Entry.operation == "inventory_purchase",
    ))
    if existing is None:
        raise HTTPException(410, "Save the incoming invoice in Procurement → Receipts")


@router.post("/organizations/{org_id}/purchases/preview")
async def purchase_preview(org_id: int, data: PurchaseDocument, ctx=Depends(member)):
    if any(item.order_id is not None for item in data.items):
        raise HTTPException(422, "Order references require a saved procurement receipt")
    await require_existing_direct_purchase(ctx[0], org_id, data)
    posting, accounts, policy = await preview_purchase(ctx[0], org_id, data)
    return {"posting": posting.model_dump(mode="json"), "digest": service.digest(posting),
            "normative_verified": policy.normative_verified, "vat_deducted": False,
            "lines": [{**line.model_dump(mode="json"), "title": accounts[line.account].title}
                      for line in posting.lines]}


@router.post("/organizations/{org_id}/purchases/confirm", status_code=201)
async def purchase_confirm(org_id: int, data: PurchaseDocument, ctx=Depends(member), core=Depends(get_core)):
    if any(item.order_id is not None for item in data.items):
        raise HTTPException(422, "Order references require a saved procurement receipt")
    await service.lock_organization(ctx[0], org_id)
    await require_existing_direct_purchase(ctx[0], org_id, data)
    posting, _, _ = await preview_purchase(ctx[0], org_id, data)
    return serialize(await service.post(ctx[0], org_id, posting, ctx[1], core.services.event_bus))


@router.get("/organizations/{org_id}/purchases/unlinked-primary")
async def purchases_without_primary(org_id: int, response: Response,
                                    after_id: int | None = Query(default=None, gt=0),
                                    limit: int = Query(default=100, ge=1, le=200),
                                    ctx=Depends(member)):
    """Find posted purchases without a saved procurement primary source."""
    from modules.procurement.receipt_documents import ReceiptDocument, ReceiptPosting

    linked = select(ReceiptPosting.entry_id).join(
        ReceiptDocument, ReceiptDocument.id == ReceiptPosting.receipt_id,
    ).where(
        ReceiptPosting.entry_id == Entry.id,
        ReceiptDocument.organization_id == org_id,
    ).exists()
    query = select(Entry).where(
        Entry.organization_id == org_id,
        Entry.operation == "inventory_purchase",
        ~linked,
    )
    if after_id is not None:
        query = query.where(Entry.id < after_id)
    found = (await ctx[0].scalars(query.order_by(Entry.id.desc()).limit(limit + 1))).all()
    page = found[:limit]
    response.headers["Cache-Control"] = "private, no-store"
    return {
        "organization_id": org_id,
        "rows": [{"entry_id": row.id, "document_date": row.document_date,
                  "posting_date": row.posting_date, "source": row.source,
                  "source_version": row.source_version,
                  "reason": "procurement_primary_not_linked"} for row in page],
        "next_after_id": page[-1].id if len(found) > limit else None,
    }


@router.get("/organizations/{org_id}/entries")
async def entries(org_id: int, start: date, end: date, ctx=Depends(member)):
    rows = (await ctx[0].scalars(select(Entry).where(
        Entry.organization_id == org_id, Entry.posting_date >= start, Entry.posting_date <= end
    ).order_by(Entry.posting_date, Entry.id))).all()
    return [serialize(row) for row in rows]


@router.get("/organizations/{org_id}/entries/{entry_id}")
async def entry_detail(org_id: int, entry_id: int, response: Response, ctx=Depends(member)):
    row = await ctx[0].scalar(select(Entry).where(
        Entry.organization_id == org_id, Entry.id == entry_id,
    ))
    if row is None:
        raise HTTPException(404, "Entry not found")
    lines = (await ctx[0].scalars(select(Line).where(Line.entry_id == row.id).order_by(Line.id))).all()
    corrections = (await ctx[0].scalars(select(Entry).where(
        Entry.organization_id == org_id, Entry.correction_of == row.id,
    ).order_by(Entry.id))).all()
    changes = None
    if row.correction_of is not None:
        previous = await ctx[0].scalar(select(Entry).where(
            Entry.organization_id == org_id, Entry.id == row.correction_of,
        ))
        if previous is not None and previous.source == row.source and previous.operation == row.operation:
            before_lines = (await ctx[0].scalars(select(Line).where(
                Line.entry_id == previous.id,
            ).order_by(Line.id))).all()
            tracked = ("source_version", "document_date", "operation_date", "posting_date",
                       "policy_id", "explanation")
            fields = [{"field": key, "before": getattr(previous, key), "after": getattr(row, key)}
                      for key in tracked if getattr(previous, key) != getattr(row, key)]
            def posting_line(line):
                stored = serialize(line)
                return {key: stored[key] for key in (
                    "account_code", "side", "amount", "quantity", "dimensions", "currency",
                    "original_amount", "rate", "rate_scale", "rate_date", "rate_source",
                )}
            old_posting = [posting_line(line) for line in before_lines]
            new_posting = [posting_line(line) for line in lines]
            changes = {"fields": fields, "posting_changed": old_posting != new_posting,
                       "before_lines": old_posting if old_posting != new_posting else [],
                       "after_lines": new_posting if old_posting != new_posting else []}
    # Explicit decimal string serialization is applied at the HTTP boundary below.
    statement = await bank_import.entry_statement(ctx[0], row)
    response.headers["Cache-Control"] = "private, no-store"
    return {**serialize(row), "lines": [serialize(line) for line in lines],
            "corrections": [{"id": item.id, "source_version": item.source_version,
                             "actor": item.actor, "created_at": item.created_at,
                             "posting_date": item.posting_date} for item in corrections],
            "changes": changes, **({"bank_statement": statement} if statement is not None else {})}


@router.get("/organizations/{org_id}/entries/{entry_id}/shipment-package")
async def shipment_package(org_id: int, entry_id: int, response: Response, ctx=Depends(member)):
    from modules.accounting.models import ShipmentAccountingReceipt
    from modules.accounting.shipment_commands import verify_saved

    entry = await ctx[0].scalar(select(Entry).where(Entry.organization_id == org_id, Entry.id == entry_id))
    if entry is None:
        raise HTTPException(404, "Shipment package not found")
    source = entry.source.partition(":part:")[0]
    receipt = await ctx[0].scalar(select(ShipmentAccountingReceipt).where(
        ShipmentAccountingReceipt.organization_id == org_id, ShipmentAccountingReceipt.source == source,
    ))
    if receipt is None:
        raise HTTPException(404, "Shipment package not found")
    try:
        await verify_saved(ctx[0], receipt)
        if entry_id not in {page["entry_id"] for page in receipt.snapshot["pages"]}:
            raise HTTPException(404, "Shipment package not found")
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(409, "Stored shipment package could not be verified") from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {**serialize(receipt), "status": "recorded", "confirmation_available": False,
            "statutory_certified": False, "vat_treatment_verified": False}


@router.get("/organizations/{org_id}/entries/{entry_id}/additional-expense-source")
async def additional_expense_source_for_entry(
    org_id: int, entry_id: int, response: Response, position_on: date | None = None,
    include_reversal_basis: bool = False,
    ctx=Depends(member), core=Depends(get_core),
):
    """Follow a cost posting to the exact verified source revision."""
    from modules.accounting.late_cost_receipts import verify_receipt
    from modules.accounting.late_pool_cost import load_package
    from modules.accounting.models import LateCostReceipt

    session = ctx[0]
    if include_reversal_basis and position_on is None:
        raise HTTPException(422, "Для расчёта сторно укажите дату.")
    entry = await session.scalar(select(Entry).where(
        Entry.organization_id == org_id, Entry.id == entry_id, Entry.operation == "inventory_late_cost",
    ))
    if entry is None or not entry.source.startswith("procurement:additional-expense:"):
        raise HTTPException(404, "Additional expense posting not found")
    problem = "Stored additional expense source could not be verified"
    try:
        if entry.rule_version == "late-cost-pool-v3":
            package = await load_package(session, org_id, entry_id)
            expense_id, version = package["expense_id"], package["source_version"]
            calculation = package["preview"]["calculation"]
            document = calculation["document"]
            attribution = "valuation_pool"
            allocation = {key: calculation[key] for key in ("source_apportionment", "destinations")}
            if "row_apportionment" in calculation:
                allocation["row_apportionment"] = calculation["row_apportionment"]
            if position_on is not None:
                from modules.accounting.late_pool_position import position

                gateway = getattr(core.services, "procurement_source", None)
                if gateway is None:
                    raise HTTPException(503, "Procurement source service is unavailable")
                try:
                    split_basis = None
                    if include_reversal_basis:
                        from modules.accounting.late_pool_split_basis import SplitReversalBasis

                        split_basis = SplitReversalBasis()
                    allocation["position"] = await position(
                        session, org_id, entry, package, position_on, gateway, split_basis=split_basis)
                    if include_reversal_basis and "reversal_entry_id" not in allocation["position"]:
                        from modules.accounting.late_pool_reversal import reversal_basis

                        allocation["reversal_basis"] = await reversal_basis(
                            session, org_id, entry, package, allocation["position"], split_basis=split_basis)
                except service.AccountingError as exc:
                    raise HTTPException(409, str(exc)) from exc
        else:
            if position_on is not None:
                raise HTTPException(422, "Расчёт на дату доступен для расходов по FIFO.")
            gateway = getattr(core.services, "procurement_source", None)
            if gateway is None:
                raise HTTPException(503, "Procurement source service is unavailable")
            await verify_receipt(session, org_id, entry_id, gateway)
            receipt = await session.get(LateCostReceipt, entry_id)
            expense_id, version = receipt.expense_id, receipt.source_version
            document = receipt.calculation["history"]["document"]
            attribution = "period_expense" if document.get("expense_scope") == "period" else "receipt_line"
            allocation = {"shares": receipt.calculation["shares"]}
        if entry.source != f"procurement:additional-expense:{expense_id}" or entry.source_version != version:
            raise service.AccountingError(problem)
        from modules.accounting.shipment_return_posting import returns_linked_to_expense

        returns = await returns_linked_to_expense(session, org_id, entry.id, on=position_on)
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(409, problem) from exc
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != "P0001":
            raise
        raise HTTPException(409, problem) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {
        "organization_id": org_id, "entry_id": entry_id, "expense_id": expense_id, "source_version": version,
        "attribution": attribution, "document": document, "allocation": allocation,
        **({"recorded_returns": returns} if returns else {}),
    }


@router.get("/organizations/{org_id}/reports")
async def get_report(org_id: int, start: date, end: date, ctx=Depends(member)):
    return await reports.report(ctx[0], org_id, start, end)


@router.get("/organizations/{org_id}/reports/trade-settlements")
async def get_trade_settlements(
    org_id: int, start: date, end: date, response: Response,
    include_customer_terms: bool = False, ctx=Depends(member),
):
    response.headers["Cache-Control"] = "private, no-store"
    report = await trade_settlement_report.report(ctx[0], org_id, start, end)
    if include_customer_terms:
        from modules.finance.customer_debts import open_invoice_terms

        rows = [row for row in report["rows"] if row["account"].split(".", 1)[0] == "62"]
        cutoff = supplier_expense_calendar.day_cutoff(min(end, supplier_expense_calendar.today()))
        report["customer_terms"] = await open_invoice_terms(ctx[0], org_id, rows, end, cutoff)
    return report


@router.get("/organizations/{org_id}/supplier-expense-calendar")
async def get_supplier_expense_calendar(org_id: int, response: Response, as_of: date | None = None, ctx=Depends(member)):
    response.headers["Cache-Control"] = "private, no-store"
    return await supplier_expense_calendar.calendar(
        ctx[0], org_id, as_of or supplier_expense_calendar.today(), include_uncovered=True,
    )


@router.post("/organizations/{org_id}/supplier-expense-calendar/{entry_id}/payment-terms", status_code=201)
async def record_supplier_expense_term(
    org_id: int, entry_id: int, data: supplier_expense_calendar.PaymentTermInput,
    response: Response, ctx=Depends(member),
):
    row = await supplier_expense_calendar.record_term(ctx[0], org_id, entry_id, data, ctx[1])
    response.headers["Cache-Control"] = "private, no-store"
    return supplier_expense_calendar.term_snapshot(row)


@router.get("/organizations/{org_id}/reconciliation/erp-osv.csv")
async def export_erp_osv(org_id: int, start: date, end: date, ctx=Depends(member)):
    try:
        raw = await reconciliation.erp_snapshot(ctx[0], org_id, start, end)
    except (ValueError, csv.Error, service.AccountingError) as exc:
        raise HTTPException(422, str(exc)) from exc
    return Response(content=raw, media_type="text/csv; charset=utf-8", headers={
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Disposition": f'attachment; filename="erp-osv-{org_id}-{start}-{end}.csv"',
    })


@router.post("/organizations/{org_id}/reconciliation")
async def compare_reports(org_id: int, data: ReconciliationInput, ctx=Depends(member)):
    try:
        _, right_raw, protocol = await run_in_threadpool(
            reconciliation.prepare_queue_uploads, org_id, data.left_base64, data.right_base64,
        )
        return await reconciliation.verify_erp_snapshot(ctx[0], org_id, right_raw, protocol)
    except (ValueError, csv.Error, service.AccountingError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/organizations/{org_id}/reconciliation/receipts")
async def reconciliation_receipts(org_id: int, ctx=Depends(member)):
    return {"organization_id": org_id, "rows": await reconciliation.list_receipts(ctx[0], org_id)}


@router.post("/organizations/{org_id}/reconciliation/issues")
async def queue_reconciliation_issue(org_id: int, data: ReconciliationIssueInput, ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Only an accountant may queue an OSV reconciliation issue")
    try:
        prepared = await run_in_threadpool(
            reconciliation.prepare_queue_uploads, org_id, data.left_base64, data.right_base64,
        )
        return await reconciliation.queue_uploads(
            ctx[0], org_id, data.left_base64, data.right_base64, data.request_key,
            data.responsible, data.evidence, ctx[1], prepared,
        )
    except (ValueError, csv.Error, service.AccountingError) as exc:
        raise HTTPException(422, str(exc)) from exc
@router.post("/organizations/{org_id}/assembly-estimate")
async def assembly_estimate(org_id: int, data: AssemblyEstimateInput, response: Response, ctx=Depends(member)):
    from modules.accounting import expenses
    from modules.accounting.assembly_estimate import calculate

    response.headers["Cache-Control"] = "private, no-store"
    article_snapshots = {}
    if data.batch_cost_articles:
        catalog = await expenses.catalog(ctx[0], org_id)
        groups = {row["id"]: row for row in catalog["groups"]}
        articles = {row["id"]: row for row in catalog["articles"]}
        for binding in data.batch_cost_articles:
            article = articles.get(binding.article_id)
            group = groups.get(article["group_id"]) if article else None
            if not article or not article["active"] or not group or not group["active"]:
                raise HTTPException(422, "Выберите активную статью расходов выбранной организации")
            article_snapshots[binding.category] = {
                "id": article["id"], "code": article["code"], "title": article["title"],
                "group_title": group["title"],
            }
    return {"organization_id": org_id, **calculate(data), "cost_article_snapshots": article_snapshots}


@router.get("/organizations/{org_id}/reports/shipment-profit")
async def shipment_profit_report(org_id: int, start: date, end: date, response: Response,
                                 request: Request,
                                 offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
                                 deal_id: int | None = Query(default=None, ge=1),
                                 include_late_costs: bool = False,
                                 include_coverage: bool = False,
                                 ctx=Depends(member), user=Depends(get_current_user)):
    from modules.accounting.shipment_profit import report

    response.headers["Cache-Control"] = "private, no-store"
    try:
        core = None
        if deal_id is not None:
            # The book-membership dependency locks the organization before this
            # second identity check. Re-resolve CRM permissions after that wait,
            # rather than trusting a role captured before the lock.
            from config.access import is_package_allowed
            from core.services.auth import has_permission
            from modules.sales.access import get_deal_access_for_user, visible_deal_or_404
            from modules.sales.accounting_ownership import DealOwnership

            try:
                if user.keycloak_user_id:
                    effective = await resolve_effective_oidc_user(user, ctx[0])
                elif get_settings().auth_mode == "dev":
                    effective = await resolve_effective_dev_user(user, ctx[0])
                else:
                    effective = user
            except EffectiveIdentityLookupError as exc:
                raise HTTPException(403, "Current CRM access could not be verified") from exc
            core = getattr(request.app.state, "core", None)
            if core is None:
                raise HTTPException(503, "Application services are unavailable")
            if (subject(effective) != ctx[1] or effective.local_status not in {None, "active"}
                    or effective.crm_restricted or not is_package_allowed("sales", effective.roles)
                    or not has_permission(core, effective, "sales.deal.read")):
                raise HTTPException(403, "Current CRM access denied")
            access = await get_deal_access_for_user(ctx[0], effective)
            await visible_deal_or_404(ctx[0], deal_id, access)
            ownership = await ctx[0].get(DealOwnership, deal_id, populate_existing=True)
            if (ownership is None or type(ownership.deal_id) is not int
                    or ownership.deal_id != deal_id or type(ownership.organization_id) is not int
                    or ownership.organization_id != org_id):
                raise HTTPException(404, "Сделка не найдена")
        return await report(ctx[0], org_id, start, end, offset=offset, limit=limit,
                            deal_id=deal_id, core=core, include_late_costs=include_late_costs,
                            include_coverage=include_coverage)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc




@router.get("/organizations/{org_id}/reconciliation/issues")
async def reconciliation_issues(org_id: int, after_id: int | None = Query(default=None, ge=1),
                                limit: int = Query(default=20, ge=1, le=100), ctx=Depends(member)):
    return await reconciliation.list_issues(ctx[0], org_id, after_id, limit)


@router.get("/organizations/{org_id}/reconciliation/issues/{issue_id}")
async def reconciliation_issue_detail(org_id: int, issue_id: int,
                                      after_item_id: int | None = Query(default=None, ge=1),
                                      limit: int = Query(default=50, ge=1, le=100), ctx=Depends(member)):
    try:
        return await reconciliation.issue_detail(ctx[0], org_id, issue_id, after_item_id, limit)
    except service.AccountingError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/organizations/{org_id}/reconciliation/confirm")
async def confirm_reconciliation(org_id: int, data: ReconciliationConfirmInput, ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Only an accountant may accept an OSV reconciliation")
    try:
        return await reconciliation.confirm_uploads(
            ctx[0], org_id, data.left_base64, data.right_base64,
            data.request_key, data.evidence, ctx[1],
        )
    except (ValueError, csv.Error, service.AccountingError) as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/organizations/{org_id}/additional-expenses/{expense_id}/source/{version}")
async def additional_expense_closing_source(
    org_id: int, expense_id: Annotated[int, Path(gt=0, le=2_147_483_647)],
    version: Annotated[int, Path(gt=0, le=2_147_483_647)],
    response: Response, ctx=Depends(member), core=Depends(get_core),
):
    """Read the exact source cited by closing readiness under the same book authority."""
    from modules.accounting.additional_expense_auto_post import registration_status

    chief(ctx)
    session = ctx[0]
    await service.lock_organization(session, org_id)
    control = await session.scalar(select(SourceControl).where(
        SourceControl.organization_id == org_id,
        SourceControl.source == f"procurement:additional-expense:{expense_id}",
    ))
    if control is None:
        raise HTTPException(404, "Дополнительный расход не найден.")
    if control.version != version:
        raise HTTPException(409, "Версия расхода изменилась. Обновите проверку закрытия.")

    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Источник документов закупок недоступен.")
    try:
        source = await gateway.additional_expense_source(session, org_id, expense_id, version)
    except ValueError as exc:
        raise HTTPException(409, "Не удалось сверить версию расхода. Обновите проверку закрытия.") from exc

    document = {key: value for key, value in source["document"].items() if key != "onec_origin"}
    if control.entry_id is not None:
        automation = {"state": "posted", "reason": None}
    elif document.get("registration"):
        automation = await registration_status(session, org_id, expense_id, version, source=source)
    else:
        automation = {"state": "draft", "reason": None}
    response.headers["Cache-Control"] = "private, no-store"
    return {
        "organization_id": org_id, "expense_id": expense_id, "version": version, "month": control.month,
        "document": document, "receipt_sources": source["receipt_sources"],
        "automation": automation, "entry_id": control.entry_id,
    }


@router.post("/organizations/{org_id}/additional-expenses/{expense_id}/preview")
async def additional_expense_preview(org_id: int, expense_id: int, data: LateCostPreviewInput,
                                     response: Response, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.late_cost_preview import preview
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    try:
        result = await preview(ctx[0], org_id, expense_id, data, gateway)
    except (ValueError, service.AccountingError) as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/additional-expenses/{expense_id}/posting-preview")
async def additional_expense_posting_preview(org_id: int, expense_id: int, data: LateCostCommand,
        response: Response, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.late_cost_commands import prepare

    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    calculated, posting = await prepare(ctx[0], org_id, expense_id, data, gateway)
    response.headers["Cache-Control"] = "private, no-store"
    return {"organization_id": org_id, "expense_id": expense_id, "principal": ctx[1],
            "calculation": calculated, "posting": posting.model_dump(mode="json"),
            "digest": service.digest(posting), "basis_digest": calculated["basis_digest"], "posted": False}


@router.get("/organizations/{org_id}/additional-expenses/{expense_id}/posting")
async def additional_expense_posting(org_id: int, expense_id: int, response: Response,
                                     include_analytics: bool = False, ctx=Depends(member),
                                     core=Depends(get_core), user=Depends(get_current_user)):
    from modules.accounting import expense_posting_labels
    from modules.accounting.late_cost_receipts import verify_receipt
    from modules.accounting.models import LateCostReceipt

    saved = await ctx[0].scalar(select(LateCostReceipt).where(LateCostReceipt.organization_id == org_id,
        LateCostReceipt.expense_id == expense_id))
    if saved is None:
        raise HTTPException(404, "Additional expense has no posting")
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    posting = await verify_receipt(ctx[0], org_id, saved.entry_id, gateway)
    data = posting.model_dump(mode="json")
    response.headers["Cache-Control"] = "private, no-store"
    result = {"organization_id": org_id, "expense_id": expense_id, "source_version": saved.source_version,
            "entry_id": saved.entry_id, "request_key": saved.request_key, "digest": saved.digest,
            "basis_digest": saved.calculation["basis_digest"], "posted": True,
            "posting": data, "calculation": saved.calculation}
    if include_analytics:
        result["analytics_labels"] = await expense_posting_labels.labels(
            ctx[0], org_id, ctx[1], user, core, data, entry_id=saved.entry_id,
        )
    return result


@router.post("/organizations/{org_id}/additional-expenses/{expense_id}/confirm", status_code=201)
async def additional_expense_confirm(org_id: int, expense_id: int, data: LateCostConfirmation,
        response: Response, expected_principal: str = Header(alias="X-Expected-Principal"),
        ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.late_cost_commands import confirm

    if expected_principal != ctx[1]:
        raise HTTPException(409, "Accounting principal changed; review the command again")
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    command = LateCostCommand(allocation=data.allocation, accounts=data.accounts)
    try:
        saved = await confirm(ctx[0], org_id, expense_id, command, data.request_key,
            data.expected_basis_digest, data.expected_digest, ctx[1], gateway, core.services.event_bus)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {"organization_id": org_id, "expense_id": expense_id, "source_version": saved.source_version,
            "entry_id": saved.entry_id, "request_key": saved.request_key, "digest": saved.digest,
            "basis_digest": saved.calculation["basis_digest"], "posted": True}


@router.post("/organizations/{org_id}/additional-expenses/{expense_id}/reversal-preview")
async def expense_reversal_preview(org_id: int, expense_id: int, data: ReversalInput,
                                    response: Response, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting import late_pool_reversal, period_expense_reversal

    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None or not await period_expense_reversal.schema_ready(ctx[0]):
        raise HTTPException(503, "Expense reversal requires the accounting and procurement schema")
    original = await late_pool_reversal.original_entry_id(ctx[0], org_id, expense_id)
    if original is None:
        basis, posting, digest = await period_expense_reversal.preview(ctx[0], org_id, expense_id, data, gateway)
    else:
        basis, posting, digest = await late_pool_reversal.preview(ctx[0], org_id, original, data, gateway)
    response.headers["Cache-Control"] = "private, no-store"
    return {"principal": ctx[1], "basis": basis, "basis_digest": digest,
            "posting": posting.model_dump(mode="json"), "posted": False}


@router.post("/organizations/{org_id}/additional-expenses/{expense_id}/reversal-confirm", status_code=201)
async def expense_reversal_confirm(org_id: int, expense_id: int, data: ReversalConfirmInput,
                                    response: Response, expected_principal: str = Header(alias="X-Expected-Principal"),
                                    ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting import late_pool_reversal, period_expense_reversal

    chief(ctx)
    if expected_principal != ctx[1]:
        raise HTTPException(409, "Accounting principal changed; review the command again")
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None or not await period_expense_reversal.schema_ready(ctx[0]):
        raise HTTPException(503, "Expense reversal requires the accounting and procurement schema")
    try:
        original = await late_pool_reversal.original_entry_id(ctx[0], org_id, expense_id)
        if original is None:
            saved = await period_expense_reversal.confirm(ctx[0], org_id, expense_id, data, ctx[1],
                                                         gateway, core.services.event_bus)
        else:
            saved = await late_pool_reversal.confirm(ctx[0], org_id, original, data, ctx[1],
                                                    gateway, core.services.event_bus)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return saved


@router.get("/organizations/{org_id}/additional-expenses/{expense_id}/reversal")
async def expense_reversal_status(org_id: int, expense_id: int, response: Response, ctx=Depends(member)):
    from modules.accounting import late_pool_reversal, period_expense_reversal
    from modules.accounting.models import LateCostReceipt, PeriodExpenseReversal

    session = ctx[0]
    if not await period_expense_reversal.schema_ready(session):
        raise HTTPException(503, "Expense reversal requires the accounting schema")
    original = await late_pool_reversal.original_entry_id(session, org_id, expense_id)
    saved = None
    if original is None:
        saved = await session.scalar(select(PeriodExpenseReversal).join(
            LateCostReceipt, LateCostReceipt.entry_id == PeriodExpenseReversal.original_entry_id).where(
            PeriodExpenseReversal.organization_id == org_id, LateCostReceipt.expense_id == expense_id))
        if saved is None:
            raise HTTPException(404, "Expense reversal was not found")
    try:
        if saved is not None:
            status = await period_expense_reversal.result(session, saved)
        else:
            status = await late_pool_reversal.status(session, org_id, original)
    except (service.AccountingError, DBAPIError) as exc:
        if isinstance(exc, DBAPIError) and getattr(exc.orig, "sqlstate", None) != "P0001":
            raise
        raise HTTPException(409, "Не удалось сверить сохранённую квитанцию сторно.",
                            headers={"Cache-Control": "private, no-store"}) from exc
    if status is None:
        raise HTTPException(404, "Expense reversal was not found")
    response.headers["Cache-Control"] = "private, no-store"
    return status


@router.post("/organizations/{org_id}/additional-expenses/{expense_id}/correction-preview")
async def expense_correction_preview(org_id: int, expense_id: int, data: CorrectionInput, response: Response,
                                     ctx=Depends(member), core=Depends(get_core)):
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None or not await period_expense_correction.schema_ready(ctx[0]):
        raise HTTPException(503, "Expense correction requires the accounting and procurement schema")
    candidate = await period_expense_correction.preview(ctx[0], org_id, expense_id, data, gateway)
    response.headers["Cache-Control"] = "private, no-store"
    return {"principal": ctx[1], **period_expense_correction.preview_output(*candidate)}


@router.post("/organizations/{org_id}/additional-expenses/{expense_id}/correction-confirm", status_code=201)
async def expense_correction_confirm(org_id: int, expense_id: int, data: CorrectionConfirmInput,
                                     response: Response, expected_principal: str = Header(alias="X-Expected-Principal"),
                                     ctx=Depends(member), core=Depends(get_core)):
    chief(ctx)
    if expected_principal != ctx[1]:
        raise HTTPException(409, "Accounting principal changed; review the command again")
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None or not await period_expense_correction.schema_ready(ctx[0]):
        raise HTTPException(503, "Expense correction requires the accounting and procurement schema")
    try:
        saved = await period_expense_correction.confirm(ctx[0], org_id, expense_id, data, ctx[1],
                                                        gateway, core.services.event_bus)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return saved


@router.get("/organizations/{org_id}/additional-expenses/{expense_id}/correction")
async def expense_correction_status(org_id: int, expense_id: int, response: Response, ctx=Depends(member),
                                    core=Depends(get_core)):
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None or not await period_expense_correction.schema_ready(ctx[0]):
        raise HTTPException(503, "Expense correction requires the accounting and procurement schema")
    saved = await period_expense_correction.by_expense(ctx[0], org_id, expense_id)
    if saved is None:
        raise HTTPException(404, "Expense correction was not found")
    response.headers["Cache-Control"] = "private, no-store"
    return await period_expense_correction.result(ctx[0], saved, gateway)


@router.post("/organizations/{org_id}/additional-expenses/{expense_id}/material/posting-preview")
async def additional_expense_material_preview(org_id: int, expense_id: int, data: LateCostCommand,
        response: Response, ctx=Depends(member), core=Depends(get_core)):
    from sqlalchemy import text

    from modules.accounting.late_material_cost import prepare

    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    if not await ctx[0].scalar(text("SELECT to_regclass('accounting.late_material_package') IS NOT NULL")):
        raise HTTPException(409, "Atomic late material package requires migration 0151")
    try:
        result = await prepare(ctx[0], org_id, expense_id, data, gateway)
    except (ValueError, service.AccountingError) as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {**result, "principal": ctx[1], "digest": result["posting_digest"], "confirmation_available": True}


@router.post("/organizations/{org_id}/additional-expenses/{expense_id}/material/confirm", status_code=201)
async def additional_expense_material_confirm(org_id: int, expense_id: int, data: MaterialLateCostConfirmation,
        response: Response, expected_principal: str = Header(alias="X-Expected-Principal"),
        ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.late_cost_receipts import MaterialLateCostCommand
    from modules.accounting.late_material_cost import confirm, load_package

    if expected_principal != ctx[1]:
        raise HTTPException(409, "Accounting principal changed; review the command again")
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    command = MaterialLateCostCommand.model_validate(data.model_dump(exclude={
        "request_key", "expected_basis_digest", "expected_digest"}))
    try:
        saved = await confirm(ctx[0], org_id, expense_id, command, data.request_key,
            data.expected_basis_digest, ctx[1], gateway, core.services.event_bus,
            expected_digest=data.expected_digest)
        result = await load_package(ctx[0], org_id, saved.entry_id, gateway)
    except (ValueError, service.AccountingError) as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.get("/organizations/{org_id}/additional-expenses/{expense_id}/material/posting")
async def additional_expense_material_posting(org_id: int, expense_id: int, response: Response,
                                              include_analytics: bool = False, ctx=Depends(member),
                                              core=Depends(get_core), user=Depends(get_current_user)):
    from modules.accounting import expense_posting_labels
    from modules.accounting.late_material_cost import load_package
    from modules.accounting.models import LateCostReceipt

    saved = await ctx[0].scalar(select(LateCostReceipt).where(
        LateCostReceipt.organization_id == org_id, LateCostReceipt.expense_id == expense_id))
    if saved is None or saved.command.get("command_version") != 2:
        raise HTTPException(404, "Additional expense has no material package")
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    try:
        result = await load_package(ctx[0], org_id, saved.entry_id, gateway)
    except (ValueError, service.AccountingError) as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    if include_analytics:
        result["analytics_labels"] = await expense_posting_labels.labels(
            ctx[0], org_id, ctx[1], user, core, result["preview"]["posting"], entry_id=result["entry_id"],
        )
    return result


@router.post("/organizations/{org_id}/additional-expenses/{expense_id}/pool/posting-preview")
async def additional_expense_pool_preview(org_id: int, expense_id: int, data: PoolLateCostCommand,
        response: Response, ctx=Depends(member), core=Depends(get_core)):
    """Preview the isolated V3 full-pool package without writing a ledger entry."""
    from sqlalchemy import text

    from modules.accounting.late_pool_cost import prepare_preview

    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    if not await ctx[0].scalar(text("SELECT to_regclass('accounting.late_pool_inventory_value_link') IS NOT NULL")):
        raise HTTPException(409, "Atomic late pool package requires migration 0155")
    try:
        result = await prepare_preview(ctx[0], org_id, expense_id, data, gateway)
    except (ValueError, service.AccountingError) as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {**result, "principal": ctx[1], "digest": result["posting_digest"],
            "confirmation_available": not result.get("posting_hold")}


@router.post("/organizations/{org_id}/additional-expenses/{expense_id}/pool/confirm", status_code=201)
async def additional_expense_pool_confirm(org_id: int, expense_id: int, data: PoolLateCostConfirmation,
        response: Response, expected_principal: str = Header(alias="X-Expected-Principal"),
        ctx=Depends(member), core=Depends(get_core)):
    """Atomically confirm an exact V3 command or read back its idempotent result."""
    from modules.accounting.late_pool_cost import confirm, load_package

    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accounting write access required")
    if expected_principal != ctx[1]:
        raise HTTPException(409, "Accounting principal changed; review the command again")
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    command = PoolLateCostCommand.model_validate(data.model_dump(exclude={
        "request_key", "expected_basis_digest", "expected_digest"}))
    try:
        saved = await confirm(ctx[0], org_id, expense_id, command, data.request_key,
            data.expected_basis_digest, ctx[1], gateway, core.services.event_bus,
            expected_digest=data.expected_digest)
        result = await load_package(ctx[0], org_id, saved.id)
    except (ValueError, service.AccountingError) as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.get("/organizations/{org_id}/additional-expenses/{expense_id}/pool/posting")
async def additional_expense_pool_posting(org_id: int, expense_id: int, response: Response,
                                          include_analytics: bool = False, ctx=Depends(member),
                                          core=Depends(get_core), user=Depends(get_current_user)):
    """Return the immutable V3 package without recomputing current history."""
    from sqlalchemy import text

    from modules.accounting import expense_posting_labels
    from modules.accounting.late_pool_cost import load_package

    exists = await ctx[0].scalar(text(
        "SELECT to_regclass('accounting.late_pool_inventory_value_link') IS NOT NULL"
    ))
    if exists is not True:
        raise HTTPException(409, "Atomic late pool package requires migration 0155")
    entry_ids = (await ctx[0].execute(text("""
        SELECT late_entry_id
        FROM accounting.late_pool_package
        WHERE organization_id=:org AND preview->>'expense_id'=:expense
        ORDER BY id
    """), {"org": org_id, "expense": str(expense_id)})).scalars().all()
    if not entry_ids:
        raise HTTPException(404, "Additional expense has no V3 pool package")
    if len(entry_ids) != 1:
        raise HTTPException(409, "Additional expense V3 package identity is inconsistent")
    try:
        result = await load_package(ctx[0], org_id, entry_ids[0])
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    if include_analytics:
        result["analytics_labels"] = await expense_posting_labels.labels(
            ctx[0], org_id, ctx[1], user, core, result["preview"]["posting"], entry_id=result["entry_id"],
        )
    return result


@router.get("/organizations/{org_id}/receipts/{receipt_id}/source")
async def accounting_receipt_source(org_id: int, receipt_id: int, response: Response,
                                    expected_version: int | None = Query(default=None, ge=1),
                                    ctx=Depends(member), core=Depends(get_core)):
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    try:
        if expected_version is None:
            result = await gateway.receipt_source(ctx[0], org_id, receipt_id)
        else:
            result = await automatic_receipts.scoped_source(ctx[0], org_id, receipt_id, expected_version, gateway)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "Receipt source not found in this organization")
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.get("/organizations/{org_id}/receipts/{receipt_id}/warehouse-reconciliation")
async def receipt_warehouse_reconciliation(org_id: int, receipt_id: int, response: Response,
                                           ctx=Depends(member), core=Depends(get_core)):
    source_gateway = getattr(core.services, "procurement_source", None)
    warehouse = getattr(core.services, "wms_reservations", None)
    if source_gateway is None or warehouse is None:
        raise HTTPException(503, "Receipt reconciliation services unavailable")
    try:
        source = await source_gateway.receipt_source(ctx[0], org_id, receipt_id)
        if source is None:
            raise HTTPException(404, "Receipt source not found in this organization")
        result = await warehouse.receipt_reconciliation(ctx[0], org_id, source)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/receipts/{receipt_id}/preview")
async def accounting_receipt_preview(org_id: int, receipt_id: int, data: ReceiptAccountingOptions,
                                     ctx=Depends(member), core=Depends(get_core), user=Depends(get_current_user)):
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    # Same organization-before-source lock order as the procurement command.
    await core.services.accounting.source_member(ctx[0], org_id, user)
    prepared = await gateway.prepare_receipt(ctx[0], org_id, receipt_id, data,
                                             require_current_supplier=True)
    result = await core.services.accounting.receipt_posting(ctx[0], org_id, user, prepared.document,
        confirm_digest=None, verified_counterparty_id=prepared.verified_counterparty_id)
    return {**result, "organization_id": org_id, "source": prepared.document["source"],
            "source_version": prepared.document["source_version"], "posted": False}


@router.post("/organizations/{org_id}/receipts/{receipt_id}/confirm", status_code=201)
async def accounting_receipt_confirm(org_id: int, receipt_id: int, data: ReceiptAccountingConfirmation,
                                     ctx=Depends(member), core=Depends(get_core), user=Depends(get_current_user)):
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    result = await gateway.confirm_receipt(ctx[0], org_id, receipt_id, data, user,
                                           core.services.accounting, core.services.event_bus)
    return {**result, "organization_id": org_id, "source": f"procurement:receipt:{receipt_id}",
            "source_version": data.expected_version}


@router.post("/organizations/{org_id}/receipts/{receipt_id}/auto-preview")
async def automatic_receipt_preview(org_id: int, receipt_id: int, data: ReceiptAutomaticOptions,
                                    ctx=Depends(member), core=Depends(get_core), user=Depends(get_current_user)):
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    await core.services.accounting.source_member(ctx[0], org_id, user)
    source = await automatic_receipts.scoped_source(ctx[0], org_id, receipt_id, data.expected_version, gateway)
    if source["entry_id"] is not None:
        raise HTTPException(409, "Поступление уже проведено; исходные проводки сохранены")
    options = await automatic_receipts.resolve_options(ctx[0], org_id, source, data)
    result = await accounting_receipt_preview(org_id, receipt_id, options, ctx, core, user)
    return {**result, "resolved_options": options.model_dump(mode="json")}


@router.post("/organizations/{org_id}/receipts/{receipt_id}/auto-confirm", status_code=201)
async def automatic_receipt_confirm(org_id: int, receipt_id: int, data: ReceiptAccountingConfirmation,
                                    ctx=Depends(member), core=Depends(get_core), user=Depends(get_current_user)):
    gateway = getattr(core.services, "procurement_source", None)
    if gateway is None:
        raise HTTPException(503, "Procurement source service is unavailable")
    await core.services.accounting.source_member(ctx[0], org_id, user)
    source = await automatic_receipts.scoped_source(ctx[0], org_id, receipt_id, data.expected_version, gateway)
    # Posted retries retain the original options and digest, even after a newer
    # policy takes effect. The canonical owner verifies that frozen command.
    if source["entry_id"] is None:
        resolved = await automatic_receipts.resolve_options(ctx[0], org_id, source, data)
        if resolved.model_dump() != data.model_dump(exclude={"digest"}):
            raise HTTPException(409, "Правила проводок изменились. Рассчитайте поступление заново")
    return await accounting_receipt_confirm(org_id, receipt_id, data, ctx, core, user)


async def verified_shipment_source(session, org_id, key, core):
    gateway = getattr(core.services, "wms_reservations", None)
    if gateway is None or not callable(getattr(gateway, "accounting_shipment_source", None)):
        raise HTTPException(503, "Shipment source service unavailable")
    try:
        result = await gateway.accounting_shipment_source(session, org_id, str(key), core.services.sales_source)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "Physical shipment not found")
    return result


async def verified_shipment_document_source(session, org_id, key, core, *, include_batches=False):
    """Connect the verified shipment with its issued invoice for preparation."""
    result = await verified_shipment_source(session, org_id, key, core)
    invoice = await shipment_document_drafts.verified_shipment_invoice(
        session, org_id, result["receipt"], include_contract=include_batches,
    )
    batches = {}
    commercial = None
    if include_batches:
        wms = getattr(core.services, "wms_reservations", None)
        source_batches = getattr(wms, "accounting_shipment_document_batches", None)
        if callable(source_batches):
            batches = await source_batches(session, org_id, result["receipt"])
        prior_lines = getattr(wms, "accounting_shipment_prior_lines", None)
        if callable(prior_lines) and invoice.get("source_invoice_amount") is not None:
            try:
                earlier = await prior_lines(session, org_id, result["receipt"])
                commercial = shipment_source_valuation.calculate({
                    "lines": invoice["source_invoice_lines"].values(),
                    "amount": invoice["source_invoice_amount"], "currency": invoice["source_invoice_currency"],
                }, result["receipt"]["snapshot"]["lines"], earlier)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
    return {
        **result,
        "receipt": {**result["receipt"], **invoice, "source_batches": batches, "source_commercial": commercial},
    }


@router.get("/organizations/{org_id}/shipments/{key}/source")
async def accounting_shipment_source(org_id: int, key: UUID, response: Response, ctx=Depends(member), core=Depends(get_core)):
    result = await verified_shipment_source(ctx[0], org_id, key, core)
    response.headers["Cache-Control"] = "private, no-store"
    return result["receipt"]


async def _shipment_return_context(org_id, key, ctx, core, cost_as_of=None):
    session, _, role = ctx
    if role == "reader":
        raise HTTPException(403, "Accounting editor access required")
    document = await verified_shipment_document_source(session, org_id, key, core, include_batches=True)
    try:
        basis = await shipment_return_basis.original_basis(
            session, org_id, document["receipt"], cost_as_of=cost_as_of, core=core,
        )
        return document, basis
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise HTTPException(409, str(exc) if isinstance(exc, service.AccountingError)
                            else "Не удалось подтвердить исходный акт и его проводки.") from exc


async def _shipment_return_basis(org_id, key, ctx, core, cost_as_of=None):
    _, basis = await _shipment_return_context(org_id, key, ctx, core, cost_as_of)
    return basis


@router.get("/organizations/{org_id}/shipments/{key}/return-basis")
async def shipment_return_source(org_id: int, key: UUID, response: Response, cost_as_of: date | None = None,
                                 ctx=Depends(member), core=Depends(get_core)):
    response.headers["Cache-Control"] = "private, no-store"
    return await _shipment_return_basis(org_id, key, ctx, core, cost_as_of)


@router.post("/organizations/{org_id}/shipments/{key}/return-preview")
async def shipment_return_preview(org_id: int, key: UUID, data: shipment_return_basis.Selection, response: Response,
                                  ctx=Depends(member), core=Depends(get_core)):
    response.headers["Cache-Control"] = "private, no-store"
    basis = await _shipment_return_basis(org_id, key, ctx, core, data.cost_as_of)
    try:
        result = shipment_return_basis.preview(basis, data)
        if data.settlement_on is not None:
            result["settlement"] = await fx_return_settlement.preview(
                ctx[0], org_id, basis, result["totals"], data.settlement_on,
            )
        return result
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise HTTPException(409, "Не удалось сверить валютные расчёты по исходному счёту.") from exc


@router.get("/organizations/{org_id}/shipments/{key}/return-reconciliation")
async def shipment_return_reconciliation_history(
    org_id: int, key: UUID, response: Response, as_of: date | None = None,
    before_id: int | None = Query(default=None, gt=0), limit: int = Query(default=10, ge=1, le=25),
    ctx=Depends(member), core=Depends(get_core),
):
    """Read documentary return history beside return-basis; never implies live availability."""
    response.headers["Cache-Control"] = "private, no-store"
    document, basis = await _shipment_return_context(org_id, key, ctx, core)
    try:
        return await shipment_return_reconciliation.read_history(
            ctx[0], org_id, document["receipt"], basis, as_of=as_of, before_id=before_id, limit=limit,
        )
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/organizations/{org_id}/shipments/{key}/return-reconciliation", status_code=201)
async def attest_shipment_return_reconciliation(
    org_id: int, key: UUID, data: shipment_return_reconciliation.ReconciliationCommand,
    response: Response, ctx=Depends(member), core=Depends(get_core),
):
    """Append a complete documentary snapshot; approval grants no stock or posting action."""
    chief(ctx)
    response.headers["Cache-Control"] = "private, no-store"
    document = None
    try:
        document, basis = await _shipment_return_context(org_id, key, ctx, core)
        result = await shipment_return_reconciliation.append(
            ctx[0], org_id, document["receipt"], basis, data, ctx[1],
        )
        return {"status": "attested", **result,
                "posting_enabled": False, "stock_effect": False, "refund_effect": False}
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        raise HTTPException(409, str(exc) if isinstance(exc, service.AccountingError)
                            else "Не удалось подтвердить исходный акт, ledger anchor и партии.") from exc


@router.get("/organizations/{org_id}/shipments/{key}/source-valuation")
async def accounting_shipment_source_valuation(
    org_id: int, key: UUID, response: Response, ctx=Depends(member), core=Depends(get_core),
):
    """Calculate source amounts and resolve actual lots without posting."""
    session, _, role = ctx
    if role == "reader":
        raise HTTPException(403, "Accounting editor access required")
    wms = getattr(core.services, "wms_reservations", None)
    sales_source = getattr(core.services, "sales_source", None)
    if (not callable(getattr(wms, "accounting_shipment_valuation_facts", None))
            or not callable(getattr(sales_source, "invoice_shipment_valuation_source", None))):
        raise HTTPException(503, "Shipment valuation source service unavailable")
    receipt = (await verified_shipment_source(session, org_id, key, core))["receipt"]
    snapshot = receipt["snapshot"]
    try:
        invoice = await sales_source.invoice_shipment_valuation_source(
            session, snapshot["document_id"], organization_id=org_id,
            expected_version=snapshot["document_version"], expected_content_sha256=snapshot["content_sha256"],
        )
        facts = await wms.accounting_shipment_valuation_facts(session, org_id, receipt)
        valuation = shipment_source_valuation.calculate(invoice, snapshot["lines"], facts["previous_lines"])
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    try:
        cost_basis = await shipment_source_cost.calculate(
            session, org_id, receipt, facts["allocations"], getattr(core.services, "procurement_source", None),
            allow_fifo=invoice["currency"] == "BYN", weighted_average="preview" if invoice["currency"] == "BYN" else None,
        )
    except shipment_source_cost.CostBasisBlocked as exc:
        cost_basis = {"status": "blocked", "code": str(exc)}
        if exc.zero_cost_lot is not None:
            cost_basis["zero_cost_lot"] = exc.zero_cost_lot
    except (ValueError, HTTPException):
        cost_basis = {"status": "blocked", "code": "book_cost_not_verified"}
    if (cost_basis.get("method") == "weighted_average" and invoice["collectible"]
            and invoice["transaction_basis"]["status"] == "verified"):
        from modules.accounting.shipment_auto_post import prepare_weighted_preview

        try:
            cost_basis["posting_plan"] = await prepare_weighted_preview(session, org_id, receipt, invoice, valuation, cost_basis)
        except (service.AccountingError, ValidationError):
            cost_basis["posting_plan_code"] = "weighted_average_posting_plan_unverified"
    response.headers["Cache-Control"] = "private, no-store"
    return {
        "algorithm": "frozen_invoice_cumulative_gross_v1",
        "act_id": receipt["act_id"], "source_key": receipt["source_key"], "act_digest": receipt["digest"],
        "operation_date": snapshot["operation_date"], "document_id": invoice["document_id"],
        "document_version": invoice["version"], "document_sha256": invoice["content_sha256"],
        "transaction_basis": invoice["transaction_basis"], "allocations": facts["allocations"],
        "cost_basis": cost_basis, **valuation,
    }


@router.get("/organizations/{org_id}/shipments/{key}/document", response_class=HTMLResponse)
async def accounting_shipment_document(org_id: int, key: UUID, ctx=Depends(member), core=Depends(get_core)):
    result = await verified_shipment_source(ctx[0], org_id, key, core)
    return HTMLResponse(result["document_html"], headers={"Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"})


@router.get("/organizations/{org_id}/shipments/{key}/tn-ttn-draft")
async def accounting_shipment_tn_ttn_draft(
    org_id: int, key: UUID, response: Response, kind: str | None = Query(default=None),
    expected_revision: int | None = Query(default=None, ge=1),
    expected_number: str | None = Query(default=None, max_length=1000),
    ctx=Depends(member), core=Depends(get_core),
):
    """Prepare a source-bound TN/TTN form without issuing a statutory document."""
    if kind not in {None, "tn", "ttn"}:
        raise HTTPException(422, "kind must be tn or ttn")
    result = await verified_shipment_document_source(ctx[0], org_id, key, core, include_batches=True)
    try:
        operation_date = date.fromisoformat(str(result["receipt"]["snapshot"]["operation_date"]))
        policy = await ctx[0].scalar(select(Policy).where(
            Policy.organization_id == org_id,
            Policy.effective_from <= operation_date,
        ).order_by(Policy.effective_from.desc()).limit(1))
        draft = build_shipment_document_draft(result["receipt"], kind, policy)
        if kind is not None:
            draft = await shipment_document_drafts.attach_history(
                ctx[0], org_id, draft["source"]["source_key"], kind, draft,
            )
    except (KeyError, TypeError, ValueError, service.AccountingError) as exc:
        raise HTTPException(409, str(exc)) from exc
    if (expected_revision is None) != (expected_number is None):
        raise HTTPException(422, "Expected revision and document number must be supplied together")
    if expected_revision is not None:
        saved_number = draft.get("saved_fields", {}).get("document_number")
        saved_identity_number = saved_number.strip() if isinstance(saved_number, str) else None
        expected_identity_number = expected_number.strip() or None
        if (draft.get("saved_revision") != expected_revision or not isinstance(saved_number, str)
                or saved_identity_number != expected_identity_number):
            raise HTTPException(409, "Черновик изменился после загрузки списка; обновите реестр и откройте документ снова")
    response.headers["Cache-Control"] = "private, no-store"
    return draft


@router.get("/organizations/{org_id}/shipment-tn-ttn-drafts")
async def accounting_shipment_tn_ttn_draft_registry(
    org_id: int, response: Response,
    source_key: list[UUID] = Query(default=[]),
    ctx=Depends(member), core=Depends(get_core),
):
    """Batch-read saved draft identities for exact, verified WMS sources in a deal/client register."""
    keys = [str(key) for key in source_key]
    if not keys or len(keys) > 100 or len(set(keys)) != len(keys):
        raise HTTPException(422, "Provide between 1 and 100 unique shipment source keys")

    unavailable: set[str] = set()
    verified: list[str] = []
    for key in keys:
        try:
            await verified_shipment_document_source(ctx[0], org_id, UUID(key), core)
        except HTTPException as exc:
            if exc.status_code >= 500:
                raise
            unavailable.add(key)
        else:
            verified.append(key)

    summaries = await shipment_document_drafts.registry_summaries(ctx[0], org_id, verified)
    response.headers["Cache-Control"] = "private, no-store"
    return {
        "organization_id": org_id,
        "items": [{
            "source_key": key,
            "status": "unavailable" if key in unavailable else "verified",
            "preparation_documents": [] if key in unavailable else summaries[key],
        } for key in keys],
    }


@router.post("/organizations/{org_id}/shipments/{key}/tn-ttn-draft")
async def save_accounting_shipment_tn_ttn_draft(
    org_id: int, key: UUID, data: shipment_document_drafts.ShipmentDocumentDraftInput,
    response: Response, ctx=Depends(member), core=Depends(get_core),
):
    """Save a versioned preparation draft; never issue a statutory document."""
    await service.lock_organization(ctx[0], org_id)
    result = await verified_shipment_document_source(ctx[0], org_id, key, core, include_batches=True)
    try:
        operation_date = date.fromisoformat(str(result["receipt"]["snapshot"]["operation_date"]))
        policy = await ctx[0].scalar(select(Policy).where(
            Policy.organization_id == org_id,
            Policy.effective_from <= operation_date,
        ).order_by(Policy.effective_from.desc()).limit(1))
        draft = build_shipment_document_draft(result["receipt"], data.kind, policy)
        await shipment_document_drafts.save(
            ctx[0], org_id, draft["source"]["source_key"], draft, data, ctx[1],
        )
        saved = await shipment_document_drafts.attach_history(
            ctx[0], org_id, draft["source"]["source_key"], data.kind, draft,
        )
    except (KeyError, TypeError, ValueError, service.AccountingError) as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return saved


@router.post("/organizations/{org_id}/shipments/{key}/preview")
async def accounting_shipment_preview(org_id: int, key: UUID, data: ShipmentPlanInput, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.shipment_preview import prepare

    result = await verified_shipment_source(ctx[0], org_id, key, core)
    return await prepare(ctx[0], org_id, result["receipt"], data, procurement=getattr(core.services, "procurement_source", None))


@router.get("/organizations/{org_id}/shipments/{key}/fx-valuation")
async def foreign_shipment_valuation(org_id: int, key: UUID, response: Response,
                                     ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.fx_shipment_valuation import prepare

    result = await verified_shipment_source(ctx[0], org_id, key, core)
    try:
        plan = await prepare(ctx[0], org_id, result["receipt"], core.services)
    except (ValueError, ArithmeticError) as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return plan


@router.get("/organizations/{org_id}/shipments/{key}/fx-posting-preview")
async def foreign_shipment_posting_preview(org_id: int, key: UUID, response: Response,
                                           ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.fx_shipment_posting import prepare

    result = await verified_shipment_source(ctx[0], org_id, key, core)
    try:
        plan = await prepare(ctx[0], org_id, result["receipt"], core.services)
    except (ValueError, ArithmeticError) as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return plan


@router.post("/organizations/{org_id}/shipments/{key}/fx-confirm", status_code=201)
async def confirm_foreign_shipment(org_id: int, key: UUID, data: ShipmentBasisConfirm, response: Response,
                                   ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.fx_shipment_commands import confirm

    result = await verified_shipment_source(ctx[0], org_id, key, core)
    try:
        saved = await confirm(ctx[0], org_id, result["receipt"], data.expected_basis_digest, ctx[1], core.services)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {"organization_id": org_id, "source": saved.source, "receipt_id": saved.id,
            "basis_digest": saved.basis_digest, "anchor_entry_id": saved.anchor_entry_id,
            "entry_ids": [page["entry_id"] for page in saved.snapshot["pages"]], "posted": True}


@router.get("/organizations/{org_id}/shipments/auto-rules")
async def automatic_shipment_rules(org_id: int, on: date, response: Response, ctx=Depends(member)):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await automatic_shipments.options(ctx[0], org_id, on)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/organizations/{org_id}/shipments/{key}/auto-preview")
async def automatic_shipment_preview(org_id: int, key: UUID, data: automatic_shipments.ShipmentAutomaticInput,
                                     ctx=Depends(member), core=Depends(get_core)):
    result = await verified_shipment_source(ctx[0], org_id, key, core)
    try:
        return await automatic_shipments.prepare(ctx[0], org_id, result["receipt"], data,
            procurement=getattr(core.services, "procurement_source", None))
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/organizations/{org_id}/shipments/{key}/auto-confirm", status_code=201)
async def automatic_shipment_confirm(org_id: int, key: UUID, data: ShipmentConfirmInput,
                                     response: Response, ctx=Depends(member), core=Depends(get_core)):
    result = await verified_shipment_source(ctx[0], org_id, key, core)
    try:
        saved = await automatic_shipments.confirm(ctx[0], org_id, result["receipt"], data,
            ctx[1], core.services.event_bus, procurement=getattr(core.services, "procurement_source", None))
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {"organization_id": org_id, "source": saved.source, "receipt_id": saved.id,
            "basis_digest": saved.basis_digest, "anchor_entry_id": saved.anchor_entry_id,
            "entry_ids": [page["entry_id"] for page in saved.snapshot["pages"]],
            "posted": True, "statutory_certified": False}


@router.post("/organizations/{org_id}/shipments/{key}/confirm", status_code=201)
async def accounting_shipment_confirm(org_id: int, key: UUID, data: ShipmentConfirmInput,
                                      response: Response, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.shipment_commands import confirm

    result = await verified_shipment_source(ctx[0], org_id, key, core)
    document = ShipmentPlanInput(**data.model_dump(exclude={"expected_basis_digest"}))
    try:
        saved = await confirm(ctx[0], org_id, result["receipt"], document,
                              data.expected_basis_digest, ctx[1], core.services.event_bus,
                              procurement=getattr(core.services, "procurement_source", None))
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    # member's function-scoped transaction commits before this response is sent.
    response.headers["Cache-Control"] = "private, no-store"
    return {"organization_id": org_id, "source": saved.source, "receipt_id": saved.id,
            "basis_digest": saved.basis_digest, "anchor_entry_id": saved.anchor_entry_id,
            "entry_ids": [page["entry_id"] for page in saved.snapshot["pages"]],
            "posted": True, "statutory_certified": False}


@router.get("/organizations/{org_id}/shipments/{key}/draft")
async def shipment_draft(org_id: int, key: UUID, response: Response, ctx=Depends(member)):
    row = await shipment_drafts.latest(ctx[0], org_id, f"wms:physical-shipment:{org_id}:{key}")
    response.headers["Cache-Control"] = "private, no-store"
    return {"revision": row.revision if row else 0, "draft": serialize(row) if row else None}


@router.post("/organizations/{org_id}/shipments/{key}/draft")
async def save_shipment_draft(org_id: int, key: UUID, data: shipment_drafts.DraftInput, ctx=Depends(member)):
    row = await shipment_drafts.save(ctx[0], org_id, f"wms:physical-shipment:{org_id}:{key}", data, ctx[1])
    return {"revision": row.revision, "draft": serialize(row)}


@router.get("/organizations/{org_id}/inventory/lots")
async def inventory_lots(org_id: int, response: Response, data: InventoryLotQuery = Depends(), ctx=Depends(member), core=Depends(get_core)):
    response.headers["Cache-Control"] = "private, no-store"
    return await inventory_cost.available_lots(ctx[0], org_id, data, procurement=getattr(core.services, "procurement_source", None))


@router.get("/organizations/{org_id}/inventory/skus")
async def inventory_sku_options(org_id: int, response: Response, q: str = Query("", max_length=100),
                                ctx=Depends(member)):
    response.headers["Cache-Control"] = "private, no-store"
    term = q.strip()
    if not term:
        return {"organization_id": org_id, "items": [], "truncated": False}
    filters = [Sku.code.icontains(term, autoescape=True), Sku.title.icontains(term, autoescape=True)]
    if term.isascii() and term.isdecimal() and int(term) <= 2147483647:
        filters.append(Sku.id == int(term))
    rows = (await ctx[0].scalars(select(Sku).where(Sku.is_active.is_(True), or_(*filters))
            .order_by(Sku.code, Sku.id).limit(51))).all()
    return {"organization_id": org_id, "items": [
        {"id": row.id, "code": row.code, "title": row.title, "unit": row.unit}
        for row in rows[:50]], "truncated": len(rows) > 50}


@router.get("/organizations/{org_id}/inventory/warehouses")
async def inventory_warehouse_options(org_id: int, response: Response,
                                      q: str = Query("", max_length=100), ctx=Depends(member)):
    """Search physical warehouses for a member of this accounting book."""
    response.headers["Cache-Control"] = "private, no-store"
    term = q.strip()
    if not term:
        return {"organization_id": org_id, "items": [], "truncated": False}
    filters = [WarehouseDirectory.name.icontains(term, autoescape=True),
               WarehouseDirectory.title.icontains(term, autoescape=True)]
    if term.isascii() and term.isdecimal() and int(term) <= 2147483647:
        filters.append(WarehouseDirectory.id == int(term))
    rows = (await ctx[0].scalars(select(WarehouseDirectory).where(
        WarehouseDirectory.organization_id == org_id,
        WarehouseDirectory.is_active.is_(True), or_(*filters),
    ).order_by(WarehouseDirectory.name, WarehouseDirectory.id).limit(51))).all()
    return {"organization_id": org_id, "items": [
        {"id": row.id, "name": row.name, "title": row.title}
        for row in rows[:50]], "truncated": len(rows) > 50}


@router.post("/organizations/{org_id}/inventory/issues/preview")
async def preview_inventory_issue(org_id: int, data: InventoryIssuePreviewInput, ctx=Depends(member), core=Depends(get_core)):
    return await inventory_cost.preview_issue(ctx[0], org_id, data, procurement=getattr(core.services, "procurement_source", None))


@router.get("/organizations/{org_id}/sales/buyers")
async def sale_buyer_options(org_id: int, response: Response, q: str = Query("", max_length=100),
                             ctx=Depends(member)):
    """Search active MDM buyers within a book member's accounting session."""
    response.headers["Cache-Control"] = "private, no-store"
    term = q.strip()
    if not term:
        return {"organization_id": org_id, "items": [], "truncated": False}
    filters = [Counterparty.name.icontains(term, autoescape=True),
               Counterparty.display_name.icontains(term, autoescape=True),
               Counterparty.legal_name.icontains(term, autoescape=True),
               Counterparty.unp.icontains(term, autoescape=True)]
    if term.isascii() and term.isdecimal() and int(term) <= 2147483647:
        filters.append(Counterparty.id == int(term))
    rows = (await ctx[0].scalars(select(Counterparty).where(
        Counterparty.is_active.is_(True), Counterparty.merged_into_id.is_(None), or_(*filters))
        .order_by(Counterparty.name, Counterparty.id).limit(51))).all()
    return {"organization_id": org_id, "items": [
        {"id": row.id, "name": row.legal_name or row.name, "unp": row.unp or "",
         "revision": row.revision} for row in rows[:50]], "truncated": len(rows) > 50}


@router.get("/organizations/{org_id}/contracts")
async def contract_options(org_id: int, response: Response,
                           counterparty_id: int = Query(gt=0),
                           q: str = Query("", max_length=100), ctx=Depends(member)):
    """Search current supplier and issued sales contracts for one exact counterparty."""
    response.headers["Cache-Control"] = "private, no-store"
    term = q.strip()
    if not term:
        return {"organization_id": org_id, "counterparty_id": counterparty_id,
                "items": [], "truncated": False}
    counterparty = await ctx[0].scalar(select(Counterparty.id).where(
        Counterparty.id == counterparty_id, Counterparty.is_active.is_(True),
        Counterparty.merged_into_id.is_(None)))
    if counterparty is None:
        raise HTTPException(409, "Select an active counterparty from the directory")
    items, truncated = await contract_snapshot.options(
        ctx[0], org_id, counterparty_id, term)
    return {"organization_id": org_id, "counterparty_id": counterparty_id,
            "items": items, "truncated": truncated}


@router.get("/organizations/{org_id}/settlement-documents")
async def settlement_document_options(org_id: int, response: Response,
                                      counterparty_id: int = Query(gt=0),
                                      q: str = Query("", max_length=100), ctx=Depends(member)):
    """Search saved procurement receipts and issued sales invoices for a counterparty."""
    response.headers["Cache-Control"] = "private, no-store"
    term = q.strip()
    if not term:
        return {"organization_id": org_id, "counterparty_id": counterparty_id,
                "items": [], "truncated": False}
    counterparty = await ctx[0].scalar(select(Counterparty.id).where(
        Counterparty.id == counterparty_id, Counterparty.is_active.is_(True),
        Counterparty.merged_into_id.is_(None)))
    if counterparty is None:
        raise HTTPException(409, "Select an active counterparty from the directory")
    items, truncated = await settlement_document_snapshot.options(
        ctx[0], org_id, counterparty_id, term)
    return {"organization_id": org_id, "counterparty_id": counterparty_id,
            "items": items, "truncated": truncated}


@router.post("/organizations/{org_id}/sales/posting-preview")
async def preview_sale_posting(org_id: int, data: sales.SaleDocument, ctx=Depends(member), core=Depends(get_core)):
    return await sales.prepare(ctx[0], org_id, data, procurement=getattr(core.services, "procurement_source", None),
                               source_allocations=True, require_current_buyer=True, require_current_sku=True)


@router.post("/organizations/{org_id}/sales/confirm", status_code=201)
async def confirm_sale_posting(org_id: int, data: sales.SaleConfirm, ctx=Depends(member), core=Depends(get_core)):
    document = sales.SaleDocument(**data.model_dump(exclude={"basis_digest", "digest"}))
    row = await sales.confirm(ctx[0], org_id, document, data.basis_digest, data.digest, ctx[1], core.services.event_bus,
                              procurement=getattr(core.services, "procurement_source", None), source_allocations=True,
                              require_current_buyer=True, require_current_sku=True)
    return serialize(row)


@router.post("/organizations/{org_id}/inventory/issues/posting-preview")
async def preview_issue_posting(org_id: int, data: InventoryIssueDocument, ctx=Depends(member), core=Depends(get_core)):
    await inventory_issues.require_directory_schema(ctx[0])
    explicit = await specific_zero_value_issue.implicit_document(
        ctx[0], org_id, data, procurement=getattr(core.services, "procurement_source", None),
        require_current_inventory=True)
    if explicit is not None:
        return await specific_zero_value_issue.preview(ctx[0], org_id, explicit, ctx[1],
            procurement=getattr(core.services, "procurement_source", None))
    cost, posting = await inventory_issues.prepare(ctx[0], org_id, data, procurement=getattr(core.services, "procurement_source", None),
                                                 source_allocations=True, require_current_inventory=True)
    return {"cost": cost, "digest": service.digest(posting), "posting": posting.model_dump(mode="json")}


@router.post("/organizations/{org_id}/inventory/issues/confirm", status_code=201)
async def confirm_issue_posting(org_id: int, data: InventoryIssueConfirm, ctx=Depends(member), core=Depends(get_core)):
    document = InventoryIssueDocument(**data.model_dump(exclude={"basis_digest", "digest"}))
    await inventory_issues.require_directory_schema(ctx[0])
    await service.lock_organization(ctx[0], org_id)
    monetary = await ctx[0].scalar(select(Entry.id).where(
        Entry.organization_id == org_id, Entry.source == document.source,
        Entry.source_version == document.source_version, Entry.operation == "inventory_issue",
    ))
    if monetary is not None:
        row = await inventory_issues.confirm(ctx[0], org_id, document, data.basis_digest, data.digest, ctx[1], core.services.event_bus,
                                            procurement=getattr(core.services, "procurement_source", None), source_allocations=True,
                                            require_current_inventory=True)
        return serialize(row)
    zero = await specific_zero_value_issue.implicit_confirm(
        ctx[0], org_id, document, data.basis_digest, data.digest, ctx[1],
        procurement=getattr(core.services, "procurement_source", None), require_current_inventory=True)
    if zero is not None:
        return zero
    row = await inventory_issues.confirm(ctx[0], org_id, document, data.basis_digest, data.digest, ctx[1], core.services.event_bus,
                                        procurement=getattr(core.services, "procurement_source", None), source_allocations=True,
                                        require_current_inventory=True)
    return serialize(row)


@router.get("/organizations/{org_id}/periods")
async def periods(org_id: int, ctx=Depends(member)):
    rows = (await ctx[0].scalars(select(Period).where(
        Period.organization_id == org_id
    ).order_by(Period.month))).all()
    return [serialize(row) for row in rows]


@router.post("/organizations/{org_id}/periods/{month}/close")
async def close(org_id: int, month: str, data: CloseInput, ctx=Depends(member)):
    chief(ctx)
    valid_month(month)
    return serialize(await service.close_period(ctx[0], org_id, month, data, ctx[1]))


@router.get("/organizations/{org_id}/periods/{month}/financial-closing-preview")
async def financial_closing_preview(org_id: int, month: str, response: Response, include_late_cost_review: bool = False,
                                    automatic_evidence: bool = False, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.financial_closing import confirmation_issue, preview

    chief(ctx)
    valid_month(month)
    session = ctx[0]
    sales_source = getattr(core.services, "sales_source", None)
    response.headers["Cache-Control"] = "private, no-store"
    if automatic_evidence:
        from modules.accounting.monthly_closing import readiness

        return await readiness(session, org_id, month, procurement=getattr(core.services, "procurement_source", None),
                               sales_source=sales_source)
    result = await preview(session, org_id, month)
    issue = await confirmation_issue(session, org_id, result, accounting_source_links=True, sales_source=sales_source,
                                     procurement=getattr(core.services, "procurement_source", None),
                                     include_automation_state=True) or {}
    blocker = issue.pop("blocker", None)
    if include_late_cost_review:
        from modules.accounting.late_cost_receipts import review_for_close

        result["late_cost_review"] = await review_for_close(
            session, org_id, month, getattr(core.services, "procurement_source", None),
        )
    return {**result, **issue, "confirmation_available": blocker is None, "confirmation_blocker": blocker}


@router.post("/organizations/{org_id}/periods/{month}/financial-closing-fx-requests")
async def financial_closing_fx_requests(org_id: int, month: str, response: Response,
                                       ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.monthly_closing import request_fx_quotes

    chief(ctx)
    valid_month(month)
    response.headers["Cache-Control"] = "private, no-store"
    return await request_fx_quotes(ctx[0], org_id, month,
                                   procurement=getattr(core.services, "procurement_source", None),
                                   sales_source=getattr(core.services, "sales_source", None))


@router.get("/organizations/{org_id}/quarters/{quarter}/financial-closing-readiness")
async def quarter_closing_readiness(org_id: int, quarter: str, response: Response, automatic_evidence: bool = False,
                                    include_cost_review: bool = False,
                                    ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.quarter_closing import QuarterReceiptIntegrityError, readiness

    chief(ctx)
    response.headers["Cache-Control"] = "private, no-store"
    try:
        result = await readiness(ctx[0], org_id, quarter, automatic_evidence=automatic_evidence,
                                 procurement=getattr(core.services, "procurement_source", None),
                                 sales_source=getattr(core.services, "sales_source", None))
    except QuarterReceiptIntegrityError as exc:
        raise HTTPException(409, str(exc), headers={"Cache-Control": "private, no-store"}) from exc
    result["principal"] = ctx[1]
    if include_cost_review:
        from modules.accounting.cost_review_schedule import status_for_quarter

        result["shipment_cost_review"] = await status_for_quarter(
            ctx[0], org_id, [row["month"] for row in result["months"]],
            schedule=core.services.config.accounting_cost_review_time,
        )
        if automatic_evidence and core.services.config.accounting_onec_cost_intake and result["status"] == "blocked":
            first_blocked = next((row for row in result["months"] if row["status"] == "blocked"), None)
            source = result.get("source_document") or (first_blocked or {}).get("source_document")
            if source and source["kind"] == "onec_sale_cost":
                # Presentation hint for the approved screen's existing refresh loop.
                from modules.accounting.onec_cost_intake import is_fixture

                if await is_fixture(ctx[0]):
                    result["automation_pending"] = True
    return result


async def require_quarter_closing_schema(session):
    if session.get_bind().dialect.name != "postgresql" or not await session.scalar(text("""
        SELECT EXISTS(SELECT 1 FROM pg_trigger
            WHERE tgrelid=to_regclass('accounting.financial_quarter_close_receipt')
              AND tgname='verify_quarter_close_receipt' AND tgdeferrable AND tgenabled IN ('O','A'))
    """)):
        raise HTTPException(503, "Для закрытия квартала обновите схему бухгалтерии.")


@router.post("/organizations/{org_id}/quarters/{quarter}/financial-closing-fx-requests")
async def quarter_closing_fx_requests(org_id: int, quarter: str, response: Response,
                                     ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.quarter_closing import request_fx_quotes

    chief(ctx)
    await require_quarter_closing_schema(ctx[0])
    response.headers["Cache-Control"] = "private, no-store"
    return await request_fx_quotes(ctx[0], org_id, quarter,
                                   procurement=getattr(core.services, "procurement_source", None),
                                   sales_source=getattr(core.services, "sales_source", None))


@router.get("/organizations/{org_id}/quarters/{quarter}/financial-closing-history")
async def quarter_closing_history(org_id: int, quarter: str, response: Response, ctx=Depends(member)):
    from modules.accounting.quarter_closing import QuarterReceiptIntegrityError, history

    chief(ctx)
    await require_quarter_closing_schema(ctx[0])
    headers = {"Cache-Control": "private, no-store"}
    try:
        saved = await history(ctx[0], org_id, quarter)
    except QuarterReceiptIntegrityError as exc:
        raise HTTPException(409, str(exc), headers=headers) from exc
    response.headers.update(headers)
    return saved


@router.get("/organizations/{org_id}/quarters/{quarter}/financial-closing-history/{receipt_id}/report")
async def quarter_closing_saved_report(org_id: int, quarter: str, receipt_id: int, response: Response,
                                       ctx=Depends(member)):
    from modules.accounting.quarter_closing import saved_report

    chief(ctx)
    await require_quarter_closing_schema(ctx[0])
    try:
        report = await saved_report(ctx[0], org_id, quarter, receipt_id)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    if report is None:
        raise HTTPException(404, "Протокол закрытия квартала не найден.")
    response.headers["Cache-Control"] = "private, no-store"
    return report


@router.get("/organizations/{org_id}/quarters/{quarter}/historical-onec-report/{receipt_id}")
async def historical_onec_saved_report(org_id: int, quarter: str, receipt_id: int, response: Response,
                                      view: Literal["full", "summary", "trial"] = "full",
                                      ctx=Depends(member)):
    from modules.accounting.onec_ledger_close import saved_report

    chief(ctx)
    headers = {"Cache-Control": "private, no-store"}
    try:
        report = await saved_report(ctx[0], org_id, quarter, receipt_id)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc), headers=headers) from exc
    if report is None:
        raise HTTPException(404, "Сохранённая ОСВ по книге 1С не найдена.", headers=headers)
    if view != "full":
        saved = report["report"]
        keys = ("from", "to", "status", "pending_documents")
        selected = {key: saved[key] for key in keys}
        if view == "trial":
            selected["trial_balance"] = saved["trial_balance"]
        else:
            selected.update({
                key: saved[key] for key in ("balance", "historical_vat", "historical_account_reconciliation")
                if key in saved
            })
            if "historical_pnl" in saved:
                selected["historical_pnl"] = {"totals": saved["historical_pnl"]["totals"]}
            if "historical_cashflow" in saved:
                selected["historical_cashflow"] = {
                    key: saved["historical_cashflow"][key] for key in ("opening_cents", "closing_cents", "activities")
                }
        report["report"] = selected
    response.headers.update(headers)
    return report


@router.get("/organizations/{org_id}/quarters/{quarter}/historical-onec-report/{receipt_id}/sources")
async def historical_onec_saved_report_sources(
    org_id: int, quarter: str, receipt_id: int, response: Response,
    kind: Literal["cashflow", "vat"], digest: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    group: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
    page: Annotated[int, Query(ge=1, le=10000)] = 1,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ctx=Depends(member), user=Depends(get_current_user), core=Depends(get_core),
):
    from config.access import is_super
    from core.services.auth import has_permission
    from modules.accounting.onec_ledger_close import saved_report_sources
    from modules.accounting.onec_report_documents import archived_line_ids
    from modules.sales.access import get_deal_access_for_user
    from modules.sales.document_registry import (
        ACCOUNTING_OPERATIONS,
        SALES_ENTITIES,
        source_binding,
    )

    chief(ctx)
    headers = {"Cache-Control": "private, no-store"}
    try:
        rows = await saved_report_sources(ctx[0], org_id, quarter, receipt_id, digest, kind, group)
        archived = set()
        if rows and has_permission(core, user, "sales.deal.read"):
            try:
                access = await get_deal_access_for_user(ctx[0], user)
                await source_binding(ctx[0], org_id, access)
            except HTTPException as exc:
                if exc.status_code not in {403, 409}:
                    raise
            else:
                archived = await archived_line_ids(ctx[0], org_id, quarter, receipt_id, digest, kind)
                privileged = is_super(user.roles)
                archived = {row["line_id"] for row in rows if row["line_id"] in archived
                            and row["recorder_type"] not in ACCOUNTING_OPERATIONS
                            and (privileged or row["recorder_type"] in SALES_ENTITIES)}
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc), headers=headers) from exc
    if rows is None:
        raise HTTPException(404, "Строки сохранённого отчёта не найдены.", headers=headers)

    response.headers.update(headers)
    start = (page - 1) * limit
    return {"rows": [{**row, "has_archived_document": row["line_id"] in archived} for row in rows[start:start + limit]],
            "total": len(rows)}


@router.get("/organizations/{org_id}/quarters/{quarter}/historical-onec-report/{receipt_id}/sources/{kind}/{line_id}/document")
async def historical_onec_saved_report_document(
    org_id: int, quarter: str, receipt_id: int, kind: Literal["cashflow", "vat"], line_id: int, response: Response,
    digest: Annotated[str, Query(pattern=r"^[0-9a-f]{64}$")],
    ctx=Depends(member), user=Depends(require_permission("sales.deal.read")), access=Depends(get_deal_access),
):
    from config.access import is_super
    from modules.accounting.onec_report_documents import archived_report_document
    from modules.sales.document_registry import (
        ACCOUNTING_OPERATIONS,
        SALES_ENTITIES,
        parsed_source,
        scalar,
        source_binding,
    )

    chief(ctx)
    session = ctx[0]
    headers = {"Cache-Control": "private, no-store"}
    try:
        guid = await source_binding(session, org_id, access)
        row = await archived_report_document(session, org_id, quarter, receipt_id, digest, kind, line_id, guid)
        if row is None or row.entity in ACCOUNTING_OPERATIONS or (not is_super(user.roles) and row.entity not in SALES_ENTITIES):
            raise HTTPException(404, "Документ для этой строки отчёта не найден.")
        value = parsed_source(row, guid)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc), headers=headers) from exc
    except HTTPException as exc:
        raise HTTPException(exc.status_code, exc.detail, headers={**(exc.headers or {}), **headers}) from exc
    response.headers.update(headers)
    return {"organization_id": org_id, "receipt_id": receipt_id, "report_digest": digest, "line_id": line_id,
            "kind": row.entity, "revision": row.revision_no, "source_guid": row.source_guid,
            "source_sha256": row.source_sha, "number": scalar(value.get("Number")), "date": scalar(value.get("Date")),
            "amount": scalar(value.get("СуммаДокумента")), "currency": scalar(value.get("Валюта"))}


@router.get("/organizations/{org_id}/onec-sale-cost/{document}/source/{month}/{version}")
async def onec_sale_cost_source(org_id: int, document: UUID, month: str, version: int, response: Response,
                               ctx=Depends(member)):
    from modules.accounting.onec_sale_cost import source_evidence

    chief(ctx)
    valid_month(month)
    headers = {"Cache-Control": "private, no-store"}
    try:
        source = await source_evidence(ctx[0], org_id, document, month=month, version=version)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc), headers=headers) from exc
    if source is None:
        raise HTTPException(404, "Реализация 1С для этой редакции не найдена.", headers=headers)
    response.headers.update(headers)
    return source


@router.get("/organizations/{org_id}/quarters/{quarter}/financial-closing-history/{receipt_id}/report/onec-sale-cost/{document}/{entry_id}")
async def quarter_onec_sale_cost_source(org_id: int, quarter: str, receipt_id: int, document: UUID, entry_id: int,
                                       digest: str, response: Response, ctx=Depends(member)):
    from modules.accounting.onec_sale_cost import PREFIX, source_evidence
    from modules.accounting.quarter_closing import saved_report

    chief(ctx)
    await require_quarter_closing_schema(ctx[0])
    headers = {"Cache-Control": "private, no-store"}
    try:
        report = await saved_report(ctx[0], org_id, quarter, receipt_id)
        if report is None:
            raise HTTPException(404, "Протокол закрытия квартала не найден.", headers=headers)
        if report["digest"] != digest:
            raise service.AccountingError("Изменилась контрольная сумма сохранённого отчёта.")
        rows = [row for row in report["report"].get("onec_sales", [])
                if row["source"] == PREFIX + str(document) and row["entry_id"] == entry_id]
        if len(rows) != 1:
            raise HTTPException(404, "Реализация 1С в этом протоколе не найдена.", headers=headers)
        source = await source_evidence(ctx[0], org_id, document, archived=rows[0])
        if source is None:
            raise service.AccountingError("Основание реализации 1С для сохранённого отчёта недоступно.")
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc), headers=headers) from exc
    response.headers.update(headers)
    return {**source, "quarter": report["quarter"], "receipt_id": report["receipt_id"], "digest": report["digest"]}


@router.get("/organizations/{org_id}/quarters/{quarter}/financial-closing-status/{request_key}")
async def quarter_closing_status(org_id: int, quarter: str, request_key: UUID, response: Response, ctx=Depends(member)):
    from modules.accounting.quarter_closing import QuarterReceiptIntegrityError, receipt_by_request

    chief(ctx)
    session, actor, _ = ctx
    await require_quarter_closing_schema(session)
    headers = {"Cache-Control": "private, no-store"}
    try:
        saved = await receipt_by_request(session, org_id, quarter, str(request_key), actor)
    except QuarterReceiptIntegrityError as exc:
        raise HTTPException(409, str(exc), headers=headers) from exc
    if saved is None:
        raise HTTPException(404, "Результат команды закрытия квартала не найден.", headers=headers)
    response.headers.update(headers)
    return saved


@router.post("/organizations/{org_id}/quarters/{quarter}/financial-closing-confirm", status_code=201)
async def quarter_closing_confirm(org_id: int, quarter: str, data: FinancialQuarterCloseInput,
                                  response: Response,
                                  expected_principal: Annotated[str | None, Header(alias="X-Expected-Principal", min_length=1)] = None,
                                  ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.quarter_closing import confirm, receipt_is_active, result

    chief(ctx)
    session, actor, _ = ctx
    headers = {"Cache-Control": "private, no-store"}
    if expected_principal is not None and expected_principal != actor:
        raise HTTPException(409, "Пользователь изменился. Проверьте готовность квартала заново.", headers=headers)
    await require_quarter_closing_schema(session)
    receipt = await confirm(session, org_id, quarter, data, actor, core.services.event_bus,
                            procurement=getattr(core.services, "procurement_source", None),
                            sales_source=getattr(core.services, "sales_source", None))
    response.headers.update(headers)
    return {**result(receipt), "active": await receipt_is_active(session, receipt)}


@router.post("/organizations/{org_id}/periods/{month}/fx-revaluation-preview")
async def fx_revaluation_preview(org_id: int, month: str, data: FxRevaluationInput,
                                 response: Response, ctx=Depends(member)):
    valid_month(month)
    result = await fx_revaluation.preview(ctx[0], org_id, month, data)
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/periods/{month}/fx-revaluation-confirm", status_code=201)
async def fx_revaluation_confirm(org_id: int, month: str, data: FxRevaluationConfirmInput,
                                 response: Response, ctx=Depends(member), core=Depends(get_core)):
    chief(ctx)
    valid_month(month)
    receipt = await fx_revaluation.confirm(ctx[0], org_id, month, data, ctx[1], core.services.event_bus)
    response.headers["Cache-Control"] = "private, no-store"
    return fx_revaluation.serialize(receipt)


@router.get("/organizations/{org_id}/periods/{month}/fx-revaluation/{request_key}")
async def fx_revaluation_status(org_id: int, month: str, request_key: str,
                                response: Response, ctx=Depends(member)):
    valid_month(month)
    row = await ctx[0].scalar(select(fx_revaluation.FxRevaluationReceipt).where(
        fx_revaluation.FxRevaluationReceipt.organization_id == org_id,
        fx_revaluation.FxRevaluationReceipt.month == month,
        fx_revaluation.FxRevaluationReceipt.request_key == request_key,
    ))
    if row is None:
        raise HTTPException(404, "FX revaluation package not found")
    response.headers["Cache-Control"] = "private, no-store"
    return fx_revaluation.serialize(row)


@router.get('/organizations/{org_id}/periods/{month}/production-cost-sources')
async def production_cost_sources(org_id: int, month: str, policy_id: int, response: Response, ctx=Depends(member)):
    from modules.accounting.production_cost_sources import cost_sources

    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    return await cost_sources(ctx[0], org_id, month, policy_id)


@router.post('/organizations/{org_id}/periods/{month}/production-cost-review')
async def production_cost_review(org_id: int, month: str, data: ProductionCostReviewInput, response: Response,
                                 ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.production_cost_review import review_costs

    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    return await review_costs(ctx[0], org_id, month, data, core.services.production_output)


@router.get('/organizations/{org_id}/periods/{month}/production-output-cost-preview')
async def production_output_cost_preview(org_id: int, month: str, policy_id: int, order_id: int,
        order_analytics: str, warehouse: str, response: Response, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.production_output_cost import preview_output_cost_basis

    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        result = await preview_output_cost_basis(
            ctx[0], org_id, month, policy_id, order_id, order_analytics, warehouse,
            getattr(core.services, 'production_output', None),
            getattr(core.services, 'wms_reservations', None),
        )
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return result


@router.post('/organizations/{org_id}/periods/{month}/production-output-cost-revision-preview')
async def production_output_cost_revision_preview(org_id: int, month: str, data: ProductionOutputCostPreviewInput,
        response: Response, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.production_output_cost_workflow import preview_output_cost_correction

    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await preview_output_cost_correction(ctx[0], org_id, month, data,
            procurement=getattr(core.services, "procurement_source", None))
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post('/organizations/{org_id}/periods/{month}/production-output-cost-revision-confirm', status_code=201)
async def production_output_cost_confirm(org_id: int, month: str, data: ProductionOutputCostConfirmInput,
        response: Response, expected_principal: str = Header(alias='X-Expected-Principal'),
        ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.production_output_cost_workflow import confirm_output_cost_correction

    valid_month(month)
    if ctx[2] not in {'accountant', 'chief'}:
        raise HTTPException(403, 'Accounting write access required')
    if expected_principal != ctx[1]:
        raise HTTPException(409, 'Accounting principal changed; review the command again')
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        revision = await confirm_output_cost_correction(ctx[0], org_id, month, data, ctx[1], core.services.event_bus,
            procurement=getattr(core.services, "procurement_source", None))
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {'organization_id': org_id, 'revision_id': revision.id, 'entry_id': revision.entry_id,
            'sequence': revision.sequence, 'month': month, 'actor': ctx[1],
            'original_entry_id': data.original_entry_id, 'request_key': str(data.request_key),
            'basis_digest': data.basis_digest, 'posted': True, 'final_cost_certified': False}


@router.post('/organizations/{org_id}/periods/{month}/production-output-transfer-preview')
async def production_output_transfer_preview(org_id: int, month: str, data: ProductionOutputTransferInput,
        response: Response, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.production_output_transfer import prepare_output_transfer

    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await prepare_output_transfer(
            ctx[0], org_id, month, data,
            getattr(core.services, 'production_output', None),
            getattr(core.services, 'wms_reservations', None),
        )
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post('/organizations/{org_id}/periods/{month}/production-output-transfer-confirm', status_code=201)
async def production_output_transfer_confirm(org_id: int, month: str,
        data: ProductionOutputTransferConfirmInput, response: Response,
        ctx=Depends(member), core=Depends(get_core)):
    valid_month(month)
    if ctx[2] not in {'accountant', 'chief'}:
        raise HTTPException(403, 'Accounting write access required')
    response.headers['Cache-Control'] = 'private, no-store'
    from modules.accounting.production_output_transfer import confirm_output_transfer

    try:
        entry = await confirm_output_transfer(
            ctx[0], org_id, month, data, ctx[1], core.services.event_bus,
            production=getattr(core.services, 'production_output', None),
            warehouse_gateway=getattr(core.services, 'wms_reservations', None),
        )
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {'organization_id': org_id, 'order_id': data.order_id, 'basis_digest': data.basis_digest,
            'digest': data.digest, 'entry': serialize(entry), 'entry_id': entry.id,
            'posted': True, 'final_cost_certified': False}


@router.get('/organizations/{org_id}/periods/{month}/production-output-transfer-status/{order_id}')
async def production_output_transfer_status(org_id: int, month: str, order_id: int,
        response: Response, ctx=Depends(member)):
    from modules.accounting.models import ProductionOutputTransferReceipt

    valid_month(month)
    receipt = await ctx[0].scalar(select(ProductionOutputTransferReceipt).where(
        ProductionOutputTransferReceipt.organization_id == org_id,
        ProductionOutputTransferReceipt.order_id == order_id,
        ProductionOutputTransferReceipt.month == month,
    ))
    if receipt is None:
        raise HTTPException(404, 'Production output transfer outcome not found')
    entry = await ctx[0].get(Entry, receipt.entry_id)
    if entry is None or entry.organization_id != org_id or entry.source != f'production:output-transfer:{org_id}:{order_id}' \
            or entry.operation != 'production_output_transfer' or entry.source_version != 1 or entry.digest != receipt.digest:
        raise HTTPException(409, 'Production output transfer receipt is inconsistent')
    response.headers['Cache-Control'] = 'private, no-store'
    return {'organization_id': org_id, 'month': month, 'actor': receipt.actor, 'order_id': order_id,
            'basis_digest': receipt.basis_digest, 'digest': receipt.digest, 'entry_id': entry.id,
            'entry': serialize(entry), 'posted': True, 'final_cost_certified': False}


@router.post('/organizations/{org_id}/periods/{month}/production-labor-import-preview')
async def production_labor_import_preview(org_id: int, month: str, data: ProductionLaborInput,
        response: Response, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.production_labor_cost import prepare_labor_import

    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await prepare_labor_import(
            ctx[0], org_id, month, data,
            getattr(core.services, 'production_output', None),
        )
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post('/organizations/{org_id}/periods/{month}/production-labor-import-confirm', status_code=201)
async def production_labor_import_confirm(org_id: int, month: str, data: ProductionLaborConfirmInput,
        response: Response, expected_principal: str = Header(alias='X-Expected-Principal'),
        ctx=Depends(member), core=Depends(get_core)):
    valid_month(month)
    if expected_principal != ctx[1]:
        raise HTTPException(409, 'Accounting principal changed; review the command again')
    if ctx[2] not in {'accountant', 'chief'}:
        raise HTTPException(403, 'Accounting write access required')
    response.headers['Cache-Control'] = 'private, no-store'
    from modules.accounting.production_labor_cost import confirm_labor_import

    try:
        entry = await confirm_labor_import(
            ctx[0], org_id, month, data, ctx[1], core.services.event_bus,
            production=getattr(core.services, 'production_output', None),
        )
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {'organization_id': org_id, 'month': month, 'request_key': str(data.request_key),
            'source_digest': data.source_digest, 'digest': data.digest, 'entry': serialize(entry),
            'entry_id': entry.id, 'posted': True, 'final_cost_certified': False}


@router.get('/organizations/{org_id}/production-labor-import-status/{request_key}')
async def production_labor_import_status(org_id: int, request_key: UUID,
        response: Response, ctx=Depends(member)):
    from modules.accounting.production_labor_cost import labor_import_result

    receipt = await labor_import_result(ctx[0], org_id, request_key)
    if receipt is None:
        raise HTTPException(404, 'Production labor import outcome not found')
    entry = await ctx[0].get(Entry, receipt.entry_id)
    if (entry is None or entry.organization_id != org_id
            or entry.operation != 'production_labor_import'
            or entry.digest != receipt.digest
            or entry.source != f'production:labor:{org_id}:{receipt.source_document}'
            or entry.source_version != 1):
        raise HTTPException(409, 'Production labor import receipt is inconsistent')
    response.headers['Cache-Control'] = 'private, no-store'
    return {'organization_id': org_id, 'month': receipt.month, 'actor': receipt.actor,
            'request_key': receipt.request_key, 'source_document': receipt.source_document,
            'source_version': receipt.source_version, 'source_digest': receipt.source_digest,
            'digest': receipt.digest, 'entry_id': entry.id, 'entry': serialize(entry),
            'source': receipt.source, 'posting': receipt.posting, 'posted': True,
            'final_cost_certified': False}


@router.post('/organizations/{org_id}/periods/{month}/payroll-accrual-import-preview')
async def payroll_accrual_import_preview(org_id: int, month: str, data: PayrollAccrualInput,
        response: Response, ctx=Depends(member)):
    from modules.accounting.payroll_import import prepare_payroll_accrual

    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await prepare_payroll_accrual(ctx[0], org_id, month, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post('/organizations/{org_id}/periods/{month}/payroll-component-preview')
async def payroll_component_preview(org_id: int, month: str, data: PayrollComponentPreviewInput,
                                    response: Response, ctx=Depends(member)):
    from modules.accounting.payroll_calculation import preview_component

    valid_month(month)
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await preview_component(ctx[0], org_id, month, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post('/organizations/{org_id}/periods/{month}/payroll-workpaper-preview')
async def payroll_workpaper_preview(org_id: int, month: str, data: PayrollWorkpaperInput,
                                    response: Response, ctx=Depends(member)):
    valid_month(month)
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await payroll_workpaper.preview_workpaper(ctx[0], org_id, month, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post('/organizations/{org_id}/periods/{month}/payroll-workpaper-reviews')
async def create_payroll_workpaper_review(
        org_id: int, month: str, data: PayrollWorkpaperReviewInput,
        response: Response, ctx=Depends(member)):
    valid_month(month)
    chief(ctx)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await payroll_workpaper_review.create(ctx[0], org_id, month, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/organizations/{org_id}/payroll-workpaper-reviews/{request_key}')
async def payroll_workpaper_review_by_request(
        org_id: int, request_key: UUID, response: Response, ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    response.headers['Cache-Control'] = 'private, no-store'
    return await payroll_workpaper_review.by_request(ctx[0], org_id, request_key)


@router.get('/organizations/{org_id}/periods/{month}/payroll-arithmetic-summary')
async def payroll_arithmetic_summary(org_id: int, month: str, response: Response,
                                     ctx=Depends(member)):
    valid_month(month)
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    response.headers['Cache-Control'] = 'private, no-store'
    return await payroll_workpaper_review.monthly_arithmetic_summary(ctx[0], org_id, month)


@router.get('/organizations/{org_id}/periods/{month}/payroll-own-candidate')
async def payroll_own_candidate(org_id: int, month: str, response: Response,
                                ctx=Depends(member)):
    valid_month(month)
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    response.headers['Cache-Control'] = 'private, no-store'
    return await payroll_candidate.preview(ctx[0], org_id, month)


@router.post('/organizations/{org_id}/periods/{month}/payroll-applicability-reviews')
async def create_payroll_applicability_review(
        org_id: int, month: str, data: PayrollApplicabilityInput,
        response: Response, ctx=Depends(member)):
    valid_month(month)
    chief(ctx)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await payroll_applicability_review.create(ctx[0], org_id, month, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/organizations/{org_id}/periods/{month}/payroll-applicability-reviews/{binding_id}')
async def payroll_applicability_review_for_binding(
        org_id: int, month: str, binding_id: int, response: Response,
        ctx=Depends(member)):
    valid_month(month)
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    row = await payroll_applicability_review.latest(ctx[0], org_id, month, binding_id)
    if row is None:
        raise HTTPException(404, "Payroll applicability review was not found")
    current = await payroll_applicability_review.current_for(ctx[0], org_id, month, [binding_id])
    receipt = payroll_applicability_review.result(row)
    response.headers['Cache-Control'] = 'private, no-store'
    return {**receipt, "source_file_bytes_verified_now": bool(current)}


@router.get('/organizations/{org_id}/payroll-applicability-reviews/by-request/{request_key}')
async def payroll_applicability_review_by_request(
        org_id: int, request_key: UUID, response: Response,
        ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    response.headers['Cache-Control'] = 'private, no-store'
    return await payroll_applicability_review.by_request(ctx[0], org_id, request_key)


@router.post('/organizations/{org_id}/periods/{month}/payroll-organization-reviews')
async def create_payroll_organization_review(
        org_id: int, month: str, data: PayrollOrganizationInput,
        response: Response, ctx=Depends(member)):
    valid_month(month)
    chief(ctx)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await payroll_organization_review.create(ctx[0], org_id, month, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/organizations/{org_id}/periods/{month}/payroll-organization-reviews/current')
async def current_payroll_organization_review(
        org_id: int, month: str, response: Response, ctx=Depends(member)):
    valid_month(month)
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    row = await payroll_organization_review.latest(ctx[0], org_id, month)
    if row is None:
        raise HTTPException(404, "Payroll organization review was not found")
    current = await payroll_organization_review.current_for(ctx[0], org_id, month)
    response.headers['Cache-Control'] = 'private, no-store'
    return {**payroll_organization_review.result(row),
            "source_file_bytes_verified_now": current is not None}


@router.get('/organizations/{org_id}/payroll-organization-reviews/by-request/{request_key}')
async def payroll_organization_review_by_request(
        org_id: int, request_key: UUID, response: Response, ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    response.headers['Cache-Control'] = 'private, no-store'
    return await payroll_organization_review.by_request(ctx[0], org_id, request_key)


@router.get('/organizations/{org_id}/periods/{month}/payroll-source-reconciliation')
async def payroll_source_reconciliation(org_id: int, month: str, response: Response,
                                        ctx=Depends(member)):
    valid_month(month)
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    response.headers['Cache-Control'] = 'private, no-store'
    return await payroll_workpaper_review.external_source_reconciliation(ctx[0], org_id, month)


@router.get('/organizations/{org_id}/periods/{month}/payroll-population')
async def payroll_population_state(org_id: int, month: str, response: Response,
                                   ctx=Depends(member)):
    valid_month(month)
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    response.headers['Cache-Control'] = 'private, no-store'
    return await payroll_population.state(ctx[0], org_id, month)


@router.post('/organizations/{org_id}/periods/{month}/payroll-population-reviews')
async def create_payroll_population_review(org_id: int, month: str,
        data: PayrollPopulationInput, response: Response, ctx=Depends(member)):
    valid_month(month)
    chief(ctx)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await payroll_population.create(ctx[0], org_id, month, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post('/organizations/{org_id}/payroll-evidence-files')
async def create_payroll_evidence_file(org_id: int, data: PayrollEvidenceFileInput,
                                       response: Response, ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    if data.kind in {"payroll_zero_activity", "payroll_population", "payroll_zero_individual",
                     "payroll_statutory_zero", "payroll_stat_zero_person", "payroll_applicability",
                     "payroll_organization_rule"}:
        chief(ctx)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await payroll_evidence_files.create(ctx[0], org_id, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post('/organizations/{org_id}/receipt-correction-evidence-files')
async def create_inbound_vat_evidence_file(org_id: int, data: InboundVatEvidenceFileInput,
                                          response: Response, ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await inbound_vat_evidence.create(ctx[0], org_id, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get('/organizations/{org_id}/receipt-correction-evidence-files')
async def list_inbound_vat_evidence_files(org_id: int, response: Response,
                                         receipt_id: int = Query(gt=0),
                                         receipt_version: int = Query(gt=0),
                                         kind: InboundVatEvidenceKind = Query(),
                                         ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    response.headers['Cache-Control'] = 'private, no-store'
    return await inbound_vat_evidence.list_files(
        ctx[0], org_id, receipt_id, receipt_version, kind,
    )


@router.get('/organizations/{org_id}/receipt-correction-evidence-files/current')
async def current_inbound_vat_evidence_files(org_id: int, response: Response,
                                             receipt_id: int = Query(gt=0),
                                             receipt_version: int = Query(gt=0),
                                             kind: InboundVatEvidenceKind = Query(),
                                             ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    response.headers['Cache-Control'] = 'private, no-store'
    return await inbound_vat_evidence.list_files(
        ctx[0], org_id, receipt_id, receipt_version, kind, current_only=True,
    )


@router.get('/organizations/{org_id}/receipt-correction-evidence-files/{file_id}/download')
async def download_inbound_vat_evidence_file(org_id: int, file_id: int,
                                             receipt_id: int = Query(gt=0),
                                             receipt_version: int = Query(gt=0),
                                             kind: InboundVatEvidenceKind = Query(),
                                             ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    try:
        row = await inbound_vat_evidence.file_for(
            ctx[0], org_id, file_id, receipt_id, receipt_version, kind,
        )
    except service.AccountingError as exc:
        raise HTTPException(404, str(exc)) from exc
    raw = await run_in_threadpool(inbound_vat_evidence.verify_bytes, row)
    return Response(raw, media_type=row.content_type, headers={
        'Content-Disposition': inbound_vat_evidence.download_filename(row),
        'X-Content-Type-Options': 'nosniff',
        'Cache-Control': 'private, no-store',
    })


@router.post('/organizations/{org_id}/inbound-vat-correction-workpapers/preview')
async def inbound_vat_correction_workpaper_preview(
        org_id: int, data: InboundVatCorrectionWorkpaperInput,
        response: Response, ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    try:
        result = await input_vat_correction_workpaper.preview(ctx[0], org_id, data)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers['Cache-Control'] = 'private, no-store'
    return result


@router.post('/organizations/{org_id}/inbound-vat-correction-workpapers', status_code=201)
async def create_inbound_vat_correction_workpaper(
        org_id: int, data: InboundVatCorrectionWorkpaperConfirmInput,
        response: Response, ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    try:
        result = await input_vat_correction_workpaper.create(ctx[0], org_id, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers['Cache-Control'] = 'private, no-store'
    return result


@router.get('/organizations/{org_id}/inbound-vat-correction-workpapers/by-request/{request_key}')
async def inbound_vat_correction_workpaper_by_request(
        org_id: int, request_key: UUID, response: Response, ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    result = await input_vat_correction_workpaper.by_request(ctx[0], org_id, request_key)
    response.headers['Cache-Control'] = 'private, no-store'
    return result


@router.get('/organizations/{org_id}/inbound-vat-correction-workpapers')
async def inbound_vat_correction_workpaper_history(
        org_id: int, response: Response, receipt_id: int = Query(gt=0),
        receipt_version: int = Query(gt=0), tax_period: str = Query(),
        ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    try:
        result = await input_vat_correction_workpaper.history(
            ctx[0], org_id, receipt_id, receipt_version, tax_period,
        )
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers['Cache-Control'] = 'private, no-store'
    return result


@router.get('/organizations/{org_id}/payroll-evidence-files')
async def list_payroll_evidence_files(org_id: int, response: Response,
                                      employment_binding_id: int | None = None,
                                      month: str | None = None,
                                      kind: PayrollEvidenceKind | None = None,
                                      ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    query = select(PayrollEvidenceFile).where(PayrollEvidenceFile.organization_id == org_id)
    if employment_binding_id is not None:
        query = query.where(PayrollEvidenceFile.employment_binding_id == employment_binding_id)
    if month is not None:
        valid_month(month)
        query = query.where(PayrollEvidenceFile.month == month)
    if kind is not None:
        query = query.where(PayrollEvidenceFile.kind == kind)
    rows = (await ctx[0].scalars(query.order_by(PayrollEvidenceFile.id.desc()).limit(100))).all()
    response.headers['Cache-Control'] = 'private, no-store'
    return [payroll_evidence_files.result(row) for row in rows]


@router.get('/organizations/{org_id}/payroll-evidence-files/by-request/{request_key}')
async def payroll_evidence_file_by_request(org_id: int, request_key: UUID,
                                           response: Response, ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    row = await ctx[0].scalar(select(PayrollEvidenceFile).where(
        PayrollEvidenceFile.organization_id == org_id,
        PayrollEvidenceFile.request_key == str(request_key),
    ))
    if row is None:
        raise HTTPException(404, "Payroll source file request was not found")
    await payroll_evidence_files.file_for(ctx[0], org_id, row.id)
    response.headers['Cache-Control'] = 'private, no-store'
    return payroll_evidence_files.result(row)


@router.get('/organizations/{org_id}/payroll-evidence-files/{file_id}/download')
async def download_payroll_evidence_file(org_id: int, file_id: int, ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    try:
        row = await payroll_evidence_files.file_for(ctx[0], org_id, file_id)
    except service.AccountingError as exc:
        raise HTTPException(404, str(exc)) from exc
    raw = await run_in_threadpool(payroll_evidence_files.verify_bytes, row)
    return Response(raw, media_type=row.content_type, headers={
        'Content-Disposition': 'attachment; filename="payroll-source"',
        'X-Content-Type-Options': 'nosniff',
        'Cache-Control': 'private, no-store',
    })


@router.get('/organizations/{org_id}/payroll-evidence-files/{file_id}/timesheet-preflight')
async def payroll_timesheet_preflight(org_id: int, file_id: int, response: Response,
                                      ctx=Depends(member)):
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accountant or chief access required")
    try:
        row = await payroll_evidence_files.file_for(
            ctx[0], org_id, file_id, kind="timesheet")
        report = await run_in_threadpool(payroll_evidence_files.timesheet_preflight, row)
    except service.AccountingError as exc:
        raise HTTPException(404, str(exc)) from exc
    response.headers['Cache-Control'] = 'private, no-store'
    return report


@router.post('/organizations/{org_id}/payroll-rule-sets')
async def create_payroll_rule_set(org_id: int, data: PayrollRuleSetInput,
                                  response: Response, ctx=Depends(member)):
    chief(ctx)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await payroll_rule_set.create(ctx[0], org_id, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/organizations/{org_id}/payroll-rule-sets/by-request/{request_key}')
async def payroll_rule_set_by_request(org_id: int, request_key: UUID,
                                      response: Response, ctx=Depends(member)):
    response.headers['Cache-Control'] = 'private, no-store'
    row = await ctx[0].scalar(select(PayrollRuleSet).where(
        PayrollRuleSet.organization_id == org_id,
        PayrollRuleSet.request_key == str(request_key),
    ))
    if row is None:
        raise HTTPException(404, 'Payroll rule set request was not found')
    return payroll_rule_set.result(row)


@router.get('/organizations/{org_id}/payroll-rule-sets/current')
async def current_payroll_rule_set(org_id: int, as_of: date, response: Response,
                                   ctx=Depends(member)):
    response.headers['Cache-Control'] = 'private, no-store'
    row = await payroll_rule_set.current(ctx[0], org_id, as_of)
    if row is None:
        raise HTTPException(404, 'No payroll rule set for this organization and date')
    return payroll_rule_set.result(row)


@router.get('/organizations/{org_id}/payroll-workpaper-access')
async def payroll_workpaper_access(org_id: int, response: Response, ctx=Depends(member)):
    response.headers['Cache-Control'] = 'private, no-store'
    return {
        'organization_id': org_id,
        'can_preview': ctx[2] in {'accountant', 'chief'},
        'can_upload': ctx[2] in {'accountant', 'chief'},
        'can_review': ctx[2] == 'chief',
    }


@router.post('/organizations/{org_id}/payroll-employments')
async def create_payroll_employment(org_id: int, data: PayrollEmploymentInput,
                                    response: Response, ctx=Depends(member)):
    chief(ctx)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await payroll_employment.create(ctx[0], org_id, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get('/organizations/{org_id}/payroll-employments')
async def list_payroll_employments(org_id: int, as_of: date, response: Response,
                                   ctx=Depends(member)):
    response.headers['Cache-Control'] = 'private, no-store'
    return await payroll_employment.effective(ctx[0], org_id, as_of)


@router.get('/organizations/{org_id}/payroll-accrual-access')
async def payroll_accrual_access(org_id: int, response: Response, ctx=Depends(member)):
    response.headers['Cache-Control'] = 'private, no-store'
    return {'organization_id': org_id, 'principal': ctx[1], 'can_confirm': ctx[2] in {'accountant', 'chief'}}


@router.post('/organizations/{org_id}/periods/{month}/payroll-statutory-import-preview')
async def payroll_statutory_import_preview(org_id: int, month: str, data: PayrollStatutoryInput,
        response: Response, ctx=Depends(member)):
    from modules.accounting.payroll_statutory import prepare_payroll_statutory

    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await prepare_payroll_statutory(ctx[0], org_id, month, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get('/organizations/{org_id}/payroll-statutory-access')
async def payroll_statutory_access(org_id: int, response: Response, ctx=Depends(member)):
    response.headers['Cache-Control'] = 'private, no-store'
    return {'organization_id': org_id, 'principal': ctx[1], 'can_confirm': ctx[2] in {'accountant', 'chief'}}


@router.post('/organizations/{org_id}/periods/{month}/payroll-statutory-import-confirm', status_code=201)
async def payroll_statutory_import_confirm(org_id: int, month: str, data: PayrollStatutoryConfirmInput,
        response: Response, expected_principal: str = Header(alias='X-Expected-Principal'),
        ctx=Depends(member), core=Depends(get_core)):
    valid_month(month)
    if expected_principal != ctx[1]:
        raise HTTPException(409, 'Accounting principal changed; review the command again')
    if ctx[2] not in {'accountant', 'chief'}:
        raise HTTPException(403, 'Accounting write access required')
    response.headers['Cache-Control'] = 'private, no-store'
    from modules.accounting.payroll_statutory import confirm_payroll_statutory

    try:
        entry = await confirm_payroll_statutory(
            ctx[0], org_id, month, data, ctx[1], core.services.event_bus,
        )
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {'organization_id': org_id, 'month': month, 'request_key': str(data.request_key),
            'source_digest': data.source_digest, 'digest': data.digest, 'entry': serialize(entry),
            'entry_id': entry.id, 'posted': True, 'statutory_payroll_certified': False,
            'deductions_and_contributions_available': True}


@router.get('/organizations/{org_id}/payroll-statutory-import-status/{request_key}')
async def payroll_statutory_import_status(org_id: int, request_key: UUID,
        response: Response, ctx=Depends(member)):
    from modules.accounting.payroll_statutory import payroll_statutory_result

    receipt = await payroll_statutory_result(ctx[0], org_id, request_key)
    if receipt is None:
        raise HTTPException(404, 'Payroll statutory import outcome not found')
    entry = await ctx[0].get(Entry, receipt.entry_id)
    if (entry is None or entry.organization_id != org_id
            or entry.operation != 'payroll_statutory_import'
            or entry.digest != receipt.digest
            or entry.source != f'payroll:statutory:{org_id}:{receipt.source_document}'
            or entry.source_version != receipt.source_version):
        raise HTTPException(409, 'Payroll statutory receipt is inconsistent')
    response.headers['Cache-Control'] = 'private, no-store'
    return {'organization_id': org_id, 'month': receipt.month, 'actor': receipt.actor,
            'request_key': receipt.request_key, 'source_document': receipt.source_document,
            'source_version': receipt.source_version, 'source_digest': receipt.source_digest,
            'digest': receipt.digest, 'entry_id': entry.id, 'entry': serialize(entry),
            'source': receipt.source, 'posting': receipt.posting, 'posted': True,
            'statutory_payroll_certified': False, 'deductions_and_contributions_available': True}


@router.post('/organizations/{org_id}/periods/{month}/payroll-accrual-import-confirm', status_code=201)
async def payroll_accrual_import_confirm(org_id: int, month: str, data: PayrollAccrualConfirmInput,
        response: Response, expected_principal: str = Header(alias='X-Expected-Principal'),
        ctx=Depends(member), core=Depends(get_core)):
    valid_month(month)
    if expected_principal != ctx[1]:
        raise HTTPException(409, 'Accounting principal changed; review the command again')
    if ctx[2] not in {'accountant', 'chief'}:
        raise HTTPException(403, 'Accounting write access required')
    response.headers['Cache-Control'] = 'private, no-store'
    from modules.accounting.payroll_import import confirm_payroll_accrual

    try:
        entry = await confirm_payroll_accrual(
            ctx[0], org_id, month, data, ctx[1], core.services.event_bus,
        )
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {'organization_id': org_id, 'month': month, 'request_key': str(data.request_key),
            'source_digest': data.source_digest, 'digest': data.digest, 'entry': serialize(entry),
            'entry_id': entry.id, 'posted': True, 'statutory_payroll_certified': False,
            'deductions_and_contributions_available': False}


@router.get('/organizations/{org_id}/payroll-accrual-import-status/{request_key}')
async def payroll_accrual_import_status(org_id: int, request_key: UUID,
        response: Response, ctx=Depends(member)):
    from modules.accounting.payroll_import import payroll_accrual_result

    receipt = await payroll_accrual_result(ctx[0], org_id, request_key)
    if receipt is None:
        raise HTTPException(404, 'Payroll accrual import outcome not found')
    entry = await ctx[0].get(Entry, receipt.entry_id)
    if (entry is None or entry.organization_id != org_id
            or entry.operation != 'payroll_accrual_import'
            or entry.digest != receipt.digest
            or entry.source != f'payroll:accrual:{org_id}:{receipt.source_document}'
            or entry.source_version != receipt.source_version):
        raise HTTPException(409, 'Payroll accrual receipt is inconsistent')
    response.headers['Cache-Control'] = 'private, no-store'
    return {'organization_id': org_id, 'month': receipt.month, 'actor': receipt.actor,
            'request_key': receipt.request_key, 'source_document': receipt.source_document,
            'source_version': receipt.source_version, 'source_digest': receipt.source_digest,
            'digest': receipt.digest, 'entry_id': entry.id, 'entry': serialize(entry),
            'source': receipt.source, 'posting': receipt.posting, 'posted': True,
            'statutory_payroll_certified': False, 'deductions_and_contributions_available': False}


@router.post('/organizations/{org_id}/periods/{month}/production-material-issue-preview')
async def production_material_issue_preview(org_id: int, month: str,
        data: ProductionMaterialIssuePreviewInput, response: Response,
        ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.production_material_cost import preview_material_issue

    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    try:
        return await preview_material_issue(
            ctx[0], org_id, month, data,
            getattr(core.services, 'production_output', None),
            procurement=getattr(core.services, 'procurement_source', None),
        )
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post('/organizations/{org_id}/periods/{month}/production-material-issue-posting-preview')
async def production_material_issue_posting_preview(org_id: int, month: str,
        data: ProductionMaterialIssuePostingInput, response: Response,
        ctx=Depends(member), core=Depends(get_core)):
    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    from modules.accounting.production_material_cost import prepare_material_issue_posting

    try:
        return await prepare_material_issue_posting(
            ctx[0], org_id, month, data,
            getattr(core.services, 'production_output', None),
            procurement=getattr(core.services, 'procurement_source', None),
        )
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post('/organizations/{org_id}/periods/{month}/production-material-issue-confirm', status_code=201)
async def production_material_issue_posting_confirm(org_id: int, month: str,
        data: ProductionMaterialIssuePostingConfirmInput, response: Response,
        ctx=Depends(member), core=Depends(get_core)):
    valid_month(month)
    if ctx[2] not in {'accountant', 'chief'}:
        raise HTTPException(403, 'Accounting write access required')
    response.headers['Cache-Control'] = 'private, no-store'
    from modules.accounting.production_material_cost import confirm_material_issue_posting

    try:
        if data.zero_value:
            from modules.accounting.production_material_cost import confirm_material_zero_issue
            return await confirm_material_zero_issue(
                ctx[0], org_id, month, data, ctx[1],
                getattr(core.services, 'production_output', None),
                procurement=getattr(core.services, 'procurement_source', None),
            )
        entry = await confirm_material_issue_posting(
            ctx[0], org_id, month, data, ctx[1], core.services.event_bus,
            procurement=getattr(core.services, 'procurement_source', None),
        )
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {'organization_id': org_id, 'entry': serialize(entry), 'posted': True,
            'final_cost_certified': False}


@router.get('/organizations/{org_id}/periods/{month}/production-material-issue-posting-status/{movement_id}')
async def production_material_issue_posting_status(org_id: int, month: str, movement_id: int,
        response: Response, ctx=Depends(member), core=Depends(get_core)):
    """Independent receipt used to recover a material posting after a lost response."""
    from modules.accounting.schemas import InventoryIssueDocument
    from modules.wms.production_material_issues import ProductionMaterialIssue

    valid_month(month)
    binding = await ctx[0].scalar(select(ProductionMaterialIssue).where(
        ProductionMaterialIssue.organization_id == org_id,
        ProductionMaterialIssue.movement_id == movement_id,
    ))
    if binding is None:
        raise HTTPException(404, 'Production material source binding not found')
    source = f'production:material:{org_id}:{binding.request_key}'
    entry = await ctx[0].scalar(select(Entry).where(
        Entry.organization_id == org_id, Entry.source == source,
        Entry.source_version == 1, Entry.operation == 'inventory_issue',
    ))
    if entry is None:
        from modules.accounting.production_material_cost import material_zero_status
        try:
            zero = await material_zero_status(ctx[0], org_id, source, month,
                procurement=getattr(core.services, "procurement_source", None))
        except (ValueError, service.AccountingError) as exc:
            raise HTTPException(409, str(exc)) from exc
        if zero is not None:
            response.headers['Cache-Control'] = 'private, no-store'
            return zero
        raise HTTPException(404, 'Production material posting outcome not found')
    receipt = await ctx[0].scalar(select(InventoryIssueReceipt).where(
        InventoryIssueReceipt.organization_id == org_id, InventoryIssueReceipt.entry_id == entry.id,
    ))
    if receipt is None:
        raise HTTPException(409, 'Production material posting has no immutable receipt')
    try:
        document = InventoryIssueDocument.model_validate(receipt.command)
    except ValueError as exc:
        raise HTTPException(409, 'Production material posting receipt is invalid') from exc
    basis_digest = receipt.cost.get('basis_digest') if isinstance(receipt.cost, dict) else None
    if (document.source != source or document.posting_date.strftime('%Y-%m') != month
            or entry.digest != receipt.digest or receipt.digest != entry.digest
            or not isinstance(basis_digest, str) or len(basis_digest) != 64
            or not isinstance(receipt.posting, dict)):
        raise HTTPException(409, 'Production material posting receipt is inconsistent')
    response.headers['Cache-Control'] = 'private, no-store'
    return {
        'organization_id': org_id, 'month': month, 'actor': receipt.actor,
        'order_id': binding.order_id, 'wms_movement_id': binding.movement_id,
        'policy_id': document.policy_id, 'basis_digest': basis_digest, 'digest': receipt.digest,
        'entry_id': entry.id, 'entry': serialize(entry), 'posting': receipt.posting,
        'posted': True, 'final_cost_certified': False,
    }


@router.get('/organizations/{org_id}/production-overhead-access')
async def production_overhead_access(org_id: int, response: Response, ctx=Depends(member)):
    response.headers['Cache-Control'] = 'private, no-store'
    return {'organization_id': org_id, 'principal': ctx[1], 'can_confirm': ctx[2] in {'accountant', 'chief'}}


@router.get('/organizations/{org_id}/periods/{month}/production-overhead-correction-sources')
async def production_overhead_correction_sources(org_id: int, month: str, original_entry_id: int, policy_id: int,
        response: Response, ctx=Depends(member)):
    from modules.accounting.production_cost_sources import cost_sources

    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    return await cost_sources(ctx[0], org_id, month, policy_id, correction_of=original_entry_id)


@router.post('/organizations/{org_id}/periods/{month}/production-overhead-correction-review')
async def production_overhead_correction_review(org_id: int, month: str, original_entry_id: int,
        data: ProductionCostReviewInput, response: Response, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.production_cost_review import review_costs

    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    return await review_costs(ctx[0], org_id, month, data, core.services.production_output, correction_of=original_entry_id)


@router.post('/organizations/{org_id}/periods/{month}/production-overhead-correction-preview')
async def production_overhead_correction_preview(org_id: int, month: str, data: ProductionOverheadCorrectionPreview,
        response: Response, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.production_cost_correction import preview_correction

    valid_month(month)
    response.headers['Cache-Control'] = 'private, no-store'
    return await preview_correction(ctx[0], org_id, month, data, core.services.production_output)


@router.post('/organizations/{org_id}/periods/{month}/production-overhead-correction-confirm', status_code=201)
async def production_overhead_correction_confirm(org_id: int, month: str, data: ProductionOverheadCorrectionConfirm,
        response: Response, expected_principal: str = Header(alias='X-Expected-Principal'), ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.production_cost_correction import confirm_correction

    valid_month(month)
    if expected_principal != ctx[1]:
        raise HTTPException(409, 'Accounting principal changed; review the command again')
    production = getattr(core.services, 'production_output', None)
    if production is None:
        raise HTTPException(503, 'Production order verification service is unavailable')
    try:
        saved = await confirm_correction(ctx[0], org_id, month, data, ctx[1], production)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers['Cache-Control'] = 'private, no-store'
    return {**serialize(saved), 'confirmed': True, 'posted': saved.entry_id is not None, 'final_cost_certified': False}


@router.get('/organizations/{org_id}/production-overhead-corrections/{request_key}')
async def production_overhead_correction_readback(org_id: int, request_key: UUID, response: Response, ctx=Depends(member)):
    from modules.accounting.production_cost_correction import correction_result

    saved = await correction_result(ctx[0], org_id, request_key)
    if saved is None:
        raise HTTPException(404, 'Production correction confirmation not found')
    response.headers['Cache-Control'] = 'private, no-store'
    return {**serialize(saved), 'confirmed': True, 'posted': saved.entry_id is not None, 'final_cost_certified': False}


@router.get('/organizations/{org_id}/production-overhead-correction-requests/{request_key}')
async def production_correction_request_status(org_id: int, request_key: UUID, response: Response, ctx=Depends(member)):
    from modules.accounting.production_cost_correction import correction_request_result

    status, saved = await correction_request_result(ctx[0], org_id, request_key)
    if saved is None:
        raise HTTPException(404, 'Correction request outcome not found')
    response.headers['Cache-Control'] = 'private, no-store'
    return {**serialize(saved), 'confirmed': status == 'confirmed', 'withdrawn': status == 'withdrawn',
        'posted': status == 'confirmed' and saved.entry_id is not None, 'final_cost_certified': False}


@router.post('/organizations/{org_id}/periods/{month}/production-overhead-correction-withdraw')
async def production_correction_withdraw(org_id: int, month: str, data: ProductionOverheadCorrectionWithdraw,
        response: Response, expected_principal: str = Header(alias='X-Expected-Principal'), ctx=Depends(member)):
    from modules.accounting.production_cost_correction import withdraw_correction

    valid_month(month)
    if expected_principal != ctx[1]:
        raise HTTPException(409, 'Accounting principal changed; review the command again')
    try:
        status, saved = await withdraw_correction(ctx[0], org_id, month, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers['Cache-Control'] = 'private, no-store'
    return {**serialize(saved), 'confirmed': status == 'confirmed', 'withdrawn': status == 'withdrawn',
        'posted': status == 'confirmed' and saved.entry_id is not None, 'final_cost_certified': False}


@router.post('/organizations/{org_id}/periods/{month}/production-overhead-confirm', status_code=201)
async def production_overhead_confirm(org_id: int, month: str, data: ProductionOverheadConfirm, response: Response,
        expected_principal: str = Header(alias='X-Expected-Principal'), ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.production_cost_posting import confirm_overhead

    valid_month(month)
    if expected_principal != ctx[1]:
        raise HTTPException(409, 'Accounting principal changed; review the command again')
    production = getattr(core.services, 'production_output', None)
    if production is None:
        raise HTTPException(503, 'Production order verification service is unavailable')
    try:
        saved = await confirm_overhead(ctx[0], org_id, month, data, ctx[1], production)
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers['Cache-Control'] = 'private, no-store'
    return {**serialize(saved), 'posted': True, 'final_cost_certified': False}


@router.get('/organizations/{org_id}/production-overhead-confirmations/{request_key}')
async def production_overhead_readback(org_id: int, request_key: UUID, response: Response, ctx=Depends(member)):
    from modules.accounting.models import ProductionOverheadReceipt

    saved = await ctx[0].scalar(select(ProductionOverheadReceipt).where(
        ProductionOverheadReceipt.organization_id == org_id, ProductionOverheadReceipt.request_key == str(request_key)))
    if saved is None:
        raise HTTPException(404, 'Production overhead confirmation not found')
    response.headers['Cache-Control'] = 'private, no-store'
    return {**serialize(saved), 'posted': True, 'final_cost_certified': False}


@router.get('/organizations/{org_id}/production-overhead-requests/{request_key}')
async def production_overhead_request_status(org_id: int, request_key: UUID, response: Response, ctx=Depends(member)):
    from modules.accounting.production_cost_posting import request_result

    status, row = await request_result(ctx[0], org_id, request_key)
    if row is None:
        raise HTTPException(404, 'Production overhead request outcome not found')
    response.headers['Cache-Control'] = 'private, no-store'
    return {**serialize(row), 'posted': status == 'posted', 'withdrawn': status == 'withdrawn', 'final_cost_certified': False}


@router.post('/organizations/{org_id}/periods/{month}/production-overhead-withdraw')
async def production_overhead_withdraw(org_id: int, month: str, data: ProductionOverheadWithdraw, response: Response,
        expected_principal: str = Header(alias='X-Expected-Principal'), ctx=Depends(member)):
    from modules.accounting.production_cost_posting import withdraw_overhead

    valid_month(month)
    if expected_principal != ctx[1]:
        raise HTTPException(409, 'Accounting principal changed; review the command again')
    try:
        status, row = await withdraw_overhead(ctx[0], org_id, month, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers['Cache-Control'] = 'private, no-store'
    return {**serialize(row), 'posted': status == 'posted', 'withdrawn': status == 'withdrawn', 'final_cost_certified': False}


@router.get('/organizations/{org_id}/periods/{month}/production-overhead-history')
async def production_overhead_history(org_id: int, month: str, response: Response, ctx=Depends(member)):
    from modules.accounting.models import ProductionOverheadRevision
    from modules.accounting.production_cost_posting import overhead_history

    valid_month(month)
    rows = await overhead_history(ctx[0], org_id, month)
    response.headers['Cache-Control'] = 'private, no-store'
    allocations = []
    for row, state in rows:
        item = {**serialize(row), 'source_state': state, 'posted': True, 'final_cost_certified': False}
        revisions = (await ctx[0].scalars(select(ProductionOverheadRevision).where(
            ProductionOverheadRevision.original_entry_id == row.entry_id).order_by(ProductionOverheadRevision.sequence))).all()
        if revisions:
            item['corrections'] = [{'id': rev.id, 'sequence': rev.sequence, 'previous_id': rev.previous_id,
                'organization_id': org_id, 'month': month, 'original_entry_id': row.entry_id, 'entry_id': rev.entry_id,
                'actor': rev.actor, 'posting_date': rev.command['preview']['posting_date'],
                'evidence': rev.command['preview']['evidence'], 'lines': rev.preview['snapshot']['correction_lines']} for rev in revisions]
        allocations.append(item)
    return {'organization_id': org_id, 'month': month, 'allocations': allocations}


@router.get("/organizations/{org_id}/periods/{month}/financial-closing-history")
async def financial_closing_history(org_id: int, month: str, response: Response, ctx=Depends(member)):
    from modules.accounting.closing_history import history

    valid_month(month)
    result = await history(ctx[0], org_id, month)
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.get("/organizations/{org_id}/periods/{month}/closing-controls")
async def closing_controls_snapshot(org_id: int, month: str, response: Response, ctx=Depends(member)):
    valid_month(month)
    try:
        result = await closing_controls.snapshot(
            ctx[0], org_id, month,
            include_private_payroll=ctx[2] in {"accountant", "chief"},
        )
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/periods/{month}/financial-closing-confirm", status_code=201)
async def financial_closing_confirm(org_id: int, month: str, data: FinancialCloseInput | FinancialMonthAutoCloseInput,
                                    response: Response, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting import closing_commands, monthly_closing

    chief(ctx)
    valid_month(month)
    session, actor, _ = ctx
    procurement = getattr(core.services, "procurement_source", None)
    if isinstance(data, FinancialMonthAutoCloseInput):
        receipt = await monthly_closing.confirm(
            session, org_id, month, data, actor, core.services.event_bus,
            procurement=procurement, sales_source=getattr(core.services, "sales_source", None),
        )
    else:
        receipt = await closing_commands.confirm(
            session, org_id, month, data, actor, core.services.event_bus, procurement=procurement,
        )
    period = await service.period_for(ctx[0], org_id, month)
    response.headers["Cache-Control"] = "private, no-store"
    return {"organization_id": org_id, "month": month, "receipt_id": receipt.id,
            "request_key": receipt.request_key, "digest": receipt.digest,
            "monthly_entry_id": receipt.monthly_entry_id, "annual_entry_id": receipt.annual_entry_id,
            "closed": period.closed}


@router.post("/organizations/{org_id}/periods/{month}/reopen")
async def reopen(org_id: int, month: str, data: ReopenInput, ctx=Depends(member)):
    chief(ctx)
    valid_month(month)
    await service.reopen_period(ctx[0], org_id, month, data.reason, ctx[1])
    return {"reopened_from": month}


@router.post("/organizations/{org_id}/periods/{month}/financial-reopening-confirm", status_code=201)
async def financial_reopening_confirm(org_id: int, month: str, data: FinancialReopenConfirmInput,
                                      response: Response, ctx=Depends(member), core=Depends(get_core)):
    from modules.accounting.closing_commands import confirm_reopening

    chief(ctx)
    valid_month(month)
    receipt = await confirm_reopening(ctx[0], org_id, month, data, ctx[1], core.services.event_bus)
    current_periods = (await ctx[0].scalars(select(Period).where(
        Period.organization_id == org_id, Period.month >= month).order_by(Period.month))).all()
    response.headers["Cache-Control"] = "private, no-store"
    return {"organization_id": org_id, "from_month": month, "receipt_id": receipt.id,
            "request_key": receipt.request_key, "digest": receipt.digest,
            "periods": receipt.snapshot["periods_after"], "items": receipt.snapshot["items"],
            "current_periods": [{"month": row.month, "closed": row.closed} for row in current_periods]}


@router.get("/organizations/{org_id}/periods/{month}/financial-reopening-preview")
async def financial_reopening_preview(org_id: int, month: str, response: Response, ctx=Depends(member)):
    from modules.accounting.closing_commands import preview_reopening

    chief(ctx)
    valid_month(month)
    result = await preview_reopening(ctx[0], org_id, month)
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.get("/organizations/{org_id}/inbox")
async def inbox(org_id: int, inbox_id: int | None = Query(default=None, ge=1), ctx=Depends(member)):
    query = select(Inbox).where(
        Inbox.organization_id == org_id, Inbox.entry_id.is_(None)
    )
    if inbox_id is not None:
        query = query.where(Inbox.id == inbox_id)
    rows = (await ctx[0].scalars(query)).all()
    return [serialize(row) for row in rows]


@router.get("/organizations/{org_id}/source-controls")
async def source_controls(org_id: int, ctx=Depends(member)):
    rows = (await ctx[0].scalars(select(SourceControl).where(
        SourceControl.organization_id == org_id, SourceControl.entry_id.is_(None),
    ).order_by(SourceControl.month, SourceControl.id))).all()
    return [serialize(row) for row in rows]


@router.post("/organizations/{org_id}/inbox/{inbox_id}/confirm")
async def confirm(org_id: int, inbox_id: int, ctx=Depends(member), core=Depends(get_core)):
    chief(ctx)
    return serialize(await service.confirm_inbox(
        ctx[0], org_id, inbox_id, ctx[1], core.services.event_bus,
    ))


@router.post("/organizations/{org_id}/imports/preview")
async def import_preview(org_id: int, data: ImportInput, ctx=Depends(member)):
    chief(ctx)
    return await opening_import.preview(ctx[0], org_id, data)


@router.post("/organizations/{org_id}/imports/confirm")
async def import_confirm(org_id: int, data: ImportInput, ctx=Depends(member), core=Depends(get_core)):
    chief(ctx)
    return await opening_import.confirm(ctx[0], org_id, data, ctx[1], core.services.event_bus)


@router.get("/organizations/{org_id}/imports")
async def opening_imports(org_id: int, ctx=Depends(member)):
    return await opening_import.list_receipts(ctx[0], org_id)


@router.get("/organizations/{org_id}/imports/{receipt_id}")
async def opening_import_receipt(org_id: int, receipt_id: int, response: Response, ctx=Depends(member)):
    receipt = await opening_import.read_receipt(ctx[0], org_id, receipt_id)
    if receipt is None:
        raise HTTPException(404, "Квитанция импорта начальных остатков не найдена.")
    response.headers["Cache-Control"] = "private, no-store"
    return receipt


@router.get("/organizations/{org_id}/opening-stock/context")
async def opening_stock_context(org_id: int, on: date, response: Response, ctx=Depends(member)):
    chief(ctx)
    response.headers["Cache-Control"] = "private, no-store"
    return await opening_stock.context(ctx[0], org_id, on)


@router.post("/organizations/{org_id}/opening-stock/preview")
async def opening_stock_preview(org_id: int, data: opening_stock.StockInput,
                                response: Response, ctx=Depends(member)):
    chief(ctx)
    response.headers["Cache-Control"] = "private, no-store"
    return await opening_stock.preview(ctx[0], org_id, data)


@router.post("/organizations/{org_id}/opening-stock/confirm")
async def opening_stock_confirm(org_id: int, data: opening_stock.StockConfirm,
                                response: Response, ctx=Depends(member), core=Depends(get_core)):
    chief(ctx)
    response.headers["Cache-Control"] = "private, no-store"
    return await opening_stock.confirm(ctx[0], org_id, data, ctx[1], core.services.event_bus)


@router.get("/organizations/{org_id}/input-vat-lines")
async def input_vat_lines(org_id: int, start: date, end: date,
                          review: Literal["unregistered", "incomplete"] | None = None,
                          ctx=Depends(member), core=Depends(get_core)):
    return await input_vat.worksheet(ctx[0], org_id, start, end,
                                     getattr(core.services, "procurement_source", None), review=review)


@router.get("/organizations/{org_id}/fixed-assets")
async def fixed_asset_rows(org_id: int, response: Response, ctx=Depends(member)):
    response.headers["Cache-Control"] = "private, no-store"
    return {"organization_id": org_id, "rows": await fixed_assets.assets(ctx[0], org_id),
            "statutory_certified": False}


@router.post("/organizations/{org_id}/fixed-assets/preview")
async def fixed_asset_preview(org_id: int, data: FixedAssetRegisterInput,
                              response: Response, ctx=Depends(member)):
    try:
        result = await fixed_assets.prepare_register(ctx[0], org_id, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/fixed-assets/confirm", status_code=201)
async def fixed_asset_confirm(org_id: int, data: FixedAssetRegisterConfirmInput,
                              response: Response,
                              expected_principal: str = Header(alias="X-Expected-Principal"),
                              ctx=Depends(member)):
    if expected_principal != ctx[1]:
        raise HTTPException(409, "Accounting principal changed; review the fixed asset again")
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accounting write access required")
    try:
        row = await fixed_assets.confirm_register(ctx[0], org_id, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {**fixed_assets.serialize_asset(row), "status": "registered", "register_available": False,
            "statutory_certified": False}


@router.get("/organizations/{org_id}/fixed-assets/depreciation")
async def fixed_asset_depreciation_rows(org_id: int, response: Response,
                                        month: str | None = None, ctx=Depends(member)):
    try:
        rows = await fixed_assets.depreciation_rows(ctx[0], org_id, month)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {"organization_id": org_id, "month": month, "rows": rows,
            "statutory_certified": False, "final_cost_certified": False}


@router.post("/organizations/{org_id}/fixed-assets/depreciation-preview")
async def fixed_asset_depreciation_preview(org_id: int, data: FixedAssetDepreciationInput,
                                           response: Response, ctx=Depends(member)):
    try:
        result = await fixed_assets.prepare_depreciation(ctx[0], org_id, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/fixed-assets/depreciation-confirm", status_code=201)
async def fixed_asset_depreciation_confirm(org_id: int, data: FixedAssetDepreciationConfirmInput,
                                           response: Response,
                                           expected_principal: str = Header(alias="X-Expected-Principal"),
                                           ctx=Depends(member), core=Depends(get_core)):
    if expected_principal != ctx[1]:
        raise HTTPException(409, "Accounting principal changed; review the depreciation again")
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accounting write access required")
    try:
        row = await fixed_assets.confirm_depreciation(
            ctx[0], org_id, data, ctx[1], core.services.event_bus,
        )
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {**fixed_assets.serialize_depreciation(row), "status": "posted"}


@router.get("/organizations/{org_id}/fixed-assets/depreciation-status/{request_key}")
async def fixed_asset_depreciation_status(org_id: int, request_key: UUID,
                                          response: Response, ctx=Depends(member)):
    row = await fixed_assets.depreciation_result(ctx[0], org_id, request_key)
    if row is None:
        raise HTTPException(404, "Fixed-asset depreciation outcome not found")
    response.headers["Cache-Control"] = "private, no-store"
    return {**fixed_assets.serialize_depreciation(row), "status": "posted"}


@router.get("/organizations/{org_id}/fixed-assets/{asset_id}")
async def fixed_asset_status(org_id: int, asset_id: int,
                             response: Response, ctx=Depends(member)):
    row = await fixed_assets.asset_result(ctx[0], org_id, asset_id)
    if row is None:
        raise HTTPException(404, "Fixed asset not found")
    response.headers["Cache-Control"] = "private, no-store"
    return {**fixed_assets.serialize_asset(row), "status": "registered"}


@router.get("/organizations/{org_id}/repairs")
async def repair_rows(org_id: int, response: Response, month: str | None = None,
                      ctx=Depends(member)):
    if month is not None:
        valid_month(month)
    response.headers["Cache-Control"] = "private, no-store"
    return {"organization_id": org_id, "month": month,
            "rows": await repair_accounting.repair_rows(ctx[0], org_id, month),
            "final_cost_certified": False}


@router.post("/organizations/{org_id}/periods/{month}/repair-preview")
async def repair_preview(org_id: int, month: str, data: RepairAccountingInput,
                         response: Response, ctx=Depends(member)):
    valid_month(month)
    try:
        result = await repair_accounting.prepare_repair(ctx[0], org_id, month, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/periods/{month}/repair-confirm", status_code=201)
async def repair_confirm(org_id: int, month: str, data: RepairAccountingConfirmInput,
                         response: Response,
                         expected_principal: str = Header(alias="X-Expected-Principal"),
                         ctx=Depends(member), core=Depends(get_core)):
    valid_month(month)
    if expected_principal != ctx[1]:
        raise HTTPException(409, "Accounting principal changed; review the repair again")
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accounting write access required")
    try:
        entry = await repair_accounting.confirm_repair(
            ctx[0], org_id, month, data, ctx[1], core.services.event_bus,
        )
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {"organization_id": org_id, "service_request_id": data.service_request_id,
            "request_key": str(data.request_key), "source_digest": data.source_digest,
            "digest": data.digest, "entry": serialize(entry), "entry_id": entry.id,
            "posted": True, "final_cost_certified": False}


@router.get("/organizations/{org_id}/repairs/{request_key}")
async def repair_status(org_id: int, request_key: UUID,
                        response: Response, ctx=Depends(member)):
    row = await repair_accounting.repair_result(ctx[0], org_id, request_key)
    if row is None:
        raise HTTPException(404, "Repair accounting outcome not found")
    entry = await ctx[0].get(Entry, row.entry_id)
    if not repair_accounting.receipt_matches_entry(row, entry):
        raise HTTPException(409, "Repair accounting receipt is inconsistent")
    response.headers["Cache-Control"] = "private, no-store"
    return {**repair_accounting.serialize_receipt(row), "posted": True,
            "final_cost_certified": False}


@router.get("/organizations/{org_id}/output-vat-lines")
async def output_vat_lines(org_id: int, start: date, end: date,
                           review: Literal["unregistered", "incomplete"] | None = None,
                           ctx=Depends(member)):
    try:
        return await output_vat_register.worksheet(ctx[0], org_id, start, end, review=review)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/organizations/{org_id}/input-vat-register")
async def input_vat_register_rows(org_id: int, start: date, end: date,
                                  response: Response, ctx=Depends(member)):
    try:
        result = await input_vat_register.register_rows(ctx[0], org_id, start, end)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/input-vat-register/preview")
async def input_vat_register_preview(org_id: int, data: InputVatRegisterInput,
                                     response: Response, ctx=Depends(member)):
    try:
        result = await input_vat_register.prepare_register(ctx[0], org_id, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/input-vat-register/confirm", status_code=201)
async def input_vat_register_confirm(org_id: int, data: InputVatRegisterConfirmInput,
                                     response: Response,
                                     expected_principal: str = Header(alias="X-Expected-Principal"),
                                     ctx=Depends(member)):
    if expected_principal != ctx[1]:
        raise HTTPException(409, "Accounting principal changed; review the register again")
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accounting write access required")
    try:
        row = await input_vat_register.confirm_register(ctx[0], org_id, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {**input_vat_register.serialize_row(row), "status": "registered", "posted": False,
            "deduction_assessed": False}


@router.get("/organizations/{org_id}/input-vat-register/{request_key}")
async def input_vat_register_status(org_id: int, request_key: UUID,
                                    response: Response, ctx=Depends(member)):
    row = await input_vat_register.register_result(ctx[0], org_id, request_key)
    if row is None:
        raise HTTPException(404, "Input-VAT register outcome not found")
    response.headers["Cache-Control"] = "private, no-store"
    return {**input_vat_register.serialize_row(row), "status": "registered", "posted": False,
            "deduction_assessed": False}


@router.get("/organizations/{org_id}/output-vat-register")
async def output_vat_register_rows(org_id: int, start: date, end: date,
                                   response: Response, ctx=Depends(member)):
    try:
        result = await output_vat_register.register_rows(ctx[0], org_id, start, end)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/output-vat-register/preview")
async def output_vat_register_preview(org_id: int, data: OutputVatRegisterInput,
                                      response: Response, ctx=Depends(member)):
    try:
        result = await output_vat_register.prepare_register(ctx[0], org_id, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/output-vat-register/confirm", status_code=201)
async def output_vat_register_confirm(org_id: int, data: OutputVatRegisterConfirmInput,
                                      response: Response,
                                      expected_principal: str = Header(alias="X-Expected-Principal"),
                                      ctx=Depends(member)):
    if expected_principal != ctx[1]:
        raise HTTPException(409, "Accounting principal changed; review the register again")
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accounting write access required")
    try:
        row = await output_vat_register.confirm_register(ctx[0], org_id, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {**output_vat_register.serialize_row(row), "status": "registered", "posted": False,
            "vat_treatment_verified": False}


@router.get("/organizations/{org_id}/output-vat-register/{request_key}")
async def output_vat_register_status(org_id: int, request_key: UUID,
                                     response: Response, ctx=Depends(member)):
    row = await output_vat_register.register_result(ctx[0], org_id, request_key)
    if row is None:
        raise HTTPException(404, "Output-VAT register outcome not found")
    response.headers["Cache-Control"] = "private, no-store"
    return {**output_vat_register.serialize_row(row), "status": "registered", "posted": False,
            "vat_treatment_verified": False}


@router.get("/organizations/{org_id}/foreign-trade-lines")
async def foreign_trade_lines(org_id: int, start: date, end: date, ctx=Depends(member)):
    try:
        return await foreign_trade_register.worksheet(ctx[0], org_id, start, end)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/organizations/{org_id}/foreign-trade-register")
async def foreign_trade_register_rows(org_id: int, start: date, end: date,
                                      response: Response, ctx=Depends(member)):
    try:
        result = await foreign_trade_register.register_rows(ctx[0], org_id, start, end)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/foreign-trade-register/preview")
async def foreign_trade_register_preview(org_id: int, data: ForeignTradeRegisterInput,
                                         response: Response, ctx=Depends(member)):
    try:
        result = await foreign_trade_register.prepare_register(ctx[0], org_id, data)
    except service.AccountingError as exc:
        raise HTTPException(422, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return result


@router.post("/organizations/{org_id}/foreign-trade-register/confirm", status_code=201)
async def foreign_trade_register_confirm(org_id: int, data: ForeignTradeRegisterConfirmInput,
                                         response: Response,
                                         expected_principal: str = Header(alias="X-Expected-Principal"),
                                         ctx=Depends(member)):
    if expected_principal != ctx[1]:
        raise HTTPException(409, "Accounting principal changed; review the trade register again")
    if ctx[2] not in {"accountant", "chief"}:
        raise HTTPException(403, "Accounting write access required")
    try:
        row = await foreign_trade_register.confirm_register(ctx[0], org_id, data, ctx[1])
    except service.AccountingError as exc:
        raise HTTPException(409, str(exc)) from exc
    response.headers["Cache-Control"] = "private, no-store"
    return {**foreign_trade_register.serialize_row(row), "status": "registered", "posted": False}


@router.get("/organizations/{org_id}/foreign-trade-register/{request_key}")
async def foreign_trade_register_status(org_id: int, request_key: UUID,
                                        response: Response, ctx=Depends(member)):
    row = await foreign_trade_register.register_result(ctx[0], org_id, request_key)
    if row is None:
        raise HTTPException(404, "Foreign-trade register outcome not found")
    response.headers["Cache-Control"] = "private, no-store"
    return {**foreign_trade_register.serialize_row(row), "status": "registered", "posted": False}
