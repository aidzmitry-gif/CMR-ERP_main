"""Internal atomic late-cost command; public authorization belongs to its caller."""
import json
from uuid import UUID

from pydantic import Field
from sqlalchemy import select, text

from modules.accounting import service
from modules.accounting.expenses import validate_late_cost_articles
from modules.accounting.late_cost_posting import candidate
from modules.accounting.late_cost_preview import preview
from modules.accounting.late_cost_receipts import LateCostCommand, verify_receipt
from modules.accounting.models import LateCostReceipt, SourceControl

FOREIGN_SUPPLIER_ACCOUNT_REQUIRED = "Foreign period expense requires a monetary supplier account in the approved currency policy"


class InvalidLateCostAccountRole(service.AccountingError):
    def __init__(self, code, category, quantity_tracking):
        super().__init__("Late-cost account role or quantity tracking is inconsistent")
        self.code = code
        self.category = category
        self.quantity_tracking = quantity_tracking


class LateCostConfirmation(LateCostCommand):
    request_key: UUID
    expected_basis_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


async def prepare(session, organization_id, expense_id, command, procurement):
    calculated = await preview(session, organization_id, expense_id, command.allocation, procurement)
    posting = candidate(calculated, command.accounts)
    _, policy = await service.validate_posting(
        session, organization_id, posting, late_cost=True, late_cost_account_roles="standard",
    )
    document = calculated["history"]["document"]
    if posting.rule_version == service.FOREIGN_PERIOD_EXPENSE_RULE:
        if (not policy.normative_verified or not policy.currency_revaluation
                or command.accounts.settlement_account not in policy.currency_revaluation.get("monetary_accounts", [])):
            raise service.AccountingError(FOREIGN_SUPPLIER_ACCOUNT_REQUIRED)
        document = {**document, "fx_valued_rows": calculated["expense_lines_byn"]}
    await verify_expense_row_classification(session, organization_id, document, command.accounts, posting.posting_date)
    return calculated, posting


async def verify_expense_row_classification(session, org, document, accounts, posting_on):
    await validate_late_cost_articles(session, org, accounts.excluded_costs)
    if document.get("expense_lines") is None:
        return
    if session.get_bind().dialect.name != "postgresql" or not await session.scalar(text("""
        SELECT to_regprocedure('accounting.period_expense_rows_issue(integer,jsonb,jsonb,date)') IS NOT NULL
    """)):
        raise service.AccountingError("Itemized expenses require the verified accounting schema")
    issue = await session.scalar(text("""
        SELECT accounting.period_expense_rows_issue(:org,CAST(:source AS jsonb),CAST(:costs AS jsonb),:on)
    """), {"org": org, "source": json.dumps(document),
           "costs": json.dumps(accounts.model_dump(mode="json")["excluded_costs"]), "on": posting_on})
    if issue:
        raise service.AccountingError(issue)


def validate_account_roles(posting, accounts, *, material=False):
    """Keep settlement, expense and inventory semantics shared by both writers."""
    asset_roots = {"10", "41", "18", "20"} if material else {"10", "41", "18"}
    for line in posting.lines:
        account = accounts.get(line.account)
        if account is None:
            continue
        root = line.account.split(".")[0]
        category = "asset" if root in asset_roots else "liability" if root == "60" else "expense"
        tracks_quantity = root in {"10", "41"}
        if account.category != category or account.cash or account.quantity_tracking != tracks_quantity:
            raise InvalidLateCostAccountRole(line.account, category, tracks_quantity)


async def confirm(session, organization_id, expense_id, command: LateCostCommand, request_key: UUID,
                  expected_basis_digest, expected_digest, actor, procurement, event_bus=None):
    """Caller owns transaction; all writes roll back together on any failure."""
    await service.lock_organization(session, organization_id)
    saved = await session.scalar(select(LateCostReceipt).where(
        LateCostReceipt.organization_id == organization_id,
        (LateCostReceipt.expense_id == expense_id) | (LateCostReceipt.request_key == str(request_key))))
    if saved is not None:
        if (saved.expense_id != expense_id or saved.request_key != str(request_key) or saved.actor != actor
            or saved.command != command.model_dump(mode="json") or saved.digest != expected_digest
            or saved.calculation["basis_digest"] != expected_basis_digest):
            raise service.AccountingError("Late-cost command conflicts with the saved receipt")
        await verify_receipt(session, organization_id, saved.entry_id, procurement)
        return saved
    calculated, posting = await prepare(session, organization_id, expense_id, command, procurement)
    if calculated["basis_digest"] != expected_basis_digest or service.digest(posting) != expected_digest:
        raise service.AccountingError("Late-cost basis changed; preview again")
    control = await session.scalar(select(SourceControl).where(SourceControl.organization_id == organization_id,
        SourceControl.source == posting.source))
    if control is None or control.version != posting.source_version or control.entry_id is not None:
        raise service.AccountingError("Late-cost primary completeness state is inconsistent")
    entry = await service.post(session, organization_id, posting, actor, event_bus, late_cost=True)
    saved = LateCostReceipt(entry_id=entry.id, organization_id=organization_id, expense_id=expense_id,
        source_version=posting.source_version, request_key=str(request_key), command=command.model_dump(mode="json"),
        calculation=calculated, posting=posting.model_dump(mode="json"), digest=service.digest(posting), actor=actor)
    session.add(saved)
    await session.flush()
    control.entry_id = entry.id
    await session.flush()
    await verify_receipt(session, organization_id, entry.id, procurement)
    return saved
