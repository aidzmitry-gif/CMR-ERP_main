"""Display references for an already verified expense posting."""

from fastapi import HTTPException
from sqlalchemy import func, select, tuple_

from config.access import is_package_allowed
from core.services.auth import (
    EffectiveIdentityLookupError,
    has_permission,
    resolve_effective_dev_user,
    resolve_effective_oidc_user,
)
from core.services.config import get_settings
from modules.accounting.expense_models import ExpenseArticle
from modules.accounting.expenses import _expense_article_id
from modules.accounting.models import Entry, Line
from modules.sales.access import get_deal_access_for_user, scope_deals
from modules.sales.accounting_ownership import DealOwnership
from modules.sales.models import Deal, DealDocument


def _id(value):
    key = _expense_article_id(value)
    return key if key is not None and key <= 2147483647 else None


async def _crm_access(session, actor, user, core):
    try:
        if user.keycloak_user_id:
            user = await resolve_effective_oidc_user(user, session)
        elif get_settings().auth_mode == "dev":
            user = await resolve_effective_dev_user(user, session)
        if ((user.keycloak_user_id or user.username) != actor or user.local_status not in {None, "active"} or user.crm_restricted
                or not is_package_allowed("sales", user.roles) or not has_permission(core, user, "sales.deal.read")):
            return None
        return await get_deal_access_for_user(session, user)
    except EffectiveIdentityLookupError:
        return None
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        return None


async def labels(session, org_id, actor, user, core, posting, *, entry_id):
    """Keep display labels outside the stored posting facts and their digest."""
    dimensions = [line["dimensions"] for line in posting["lines"]]
    result = {}
    accounts = {line["account"] for line in posting["lines"]}
    if accounts:
        titles = (await session.execute(
            select(Line.account_code, func.min(Line.account_title), func.max(Line.account_title))
            .join(Entry, Entry.id == Line.entry_id)
            .where(Entry.organization_id == org_id, Entry.id == entry_id, Line.account_code.in_(accounts))
            .group_by(Line.account_code)
        )).all()
        if account_titles := {code: first.strip() for code, first, last in titles if first == last and first.strip()}:
            result["account_title"] = account_titles
    if article_ids := {key for row in dimensions if (key := _id(row.get("expense_article_id"))) is not None}:
        rows = (await session.execute(select(ExpenseArticle.id, ExpenseArticle.title).where(
            ExpenseArticle.organization_id == org_id, ExpenseArticle.id.in_(article_ids),
        ))).all()
        result["expense_article_id"] = {str(article_id): title for article_id, title in rows if title.strip()}

    pairs = {
        (document_id, deal_id) for row in dimensions
        if (document_id := _id(row.get("sales_document_id"))) is not None
        and (deal_id := _id(row.get("deal_id"))) is not None
    }
    if not pairs or (access := await _crm_access(session, actor, user, core)) is None:
        return result
    query = select(DealDocument.id, DealDocument.kind, DealDocument.number, Deal.id, Deal.number).join(
        Deal, Deal.id == DealDocument.deal_id,
    ).join(DealOwnership, DealOwnership.deal_id == Deal.id).where(
        DealOwnership.organization_id == org_id,
        tuple_(DealDocument.id, Deal.id).in_(pairs),
        DealDocument.kind.in_(("order", "invoice")), DealDocument.issued_at.is_not(None),
        DealDocument.status.in_(("issued", "posted", "paid", "cancelled")),
    )
    rows = (await session.execute(scope_deals(query, access))).all()
    result["customer_documents"] = {
        f"{document_id}:{deal_id}": {
            "sales_document_id": f"{'Заказ' if kind == 'order' else 'Счёт'} № {number}" if number.strip() else "",
            "deal_id": deal_number,
        }
        for document_id, kind, number, deal_id, deal_number in rows
    }
    return result
