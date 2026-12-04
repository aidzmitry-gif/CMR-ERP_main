"""Reconcile imported Bitrix contacts attached to CRM cards."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.domain.bitrix_card_contact import BitrixCardContactLink
from modules.leads.models import Lead
from modules.sales.models import Deal

CardKey = tuple[int, int]
ContactLink = tuple[str, int, int, bool]
ExpectedLinks = dict[CardKey, list[ContactLink]]

_READ_BATCH_SIZE = 400


async def _lock_card_rows(session: AsyncSession, keys: Iterable[CardKey]) -> None:
    grouped = {1: [], 2: []}
    for entity_type, card_id in keys:
        grouped[entity_type].append(card_id)

    missing: list[CardKey] = []
    for entity_type, model in ((1, Lead), (2, Deal)):
        card_ids = sorted(grouped[entity_type])
        if not card_ids:
            continue
        found = set()
        for offset in range(0, len(card_ids), _READ_BATCH_SIZE):
            batch = card_ids[offset:offset + _READ_BATCH_SIZE]
            statement = select(model.id).where(model.id.in_(batch)).order_by(model.id)
            if session.get_bind().dialect.name == "postgresql":
                statement = statement.with_for_update(of=model)
            found.update((await session.scalars(statement)).all())
        missing.extend((entity_type, card_id) for card_id in card_ids if card_id not in found)
    if missing:
        raise ValueError("Bitrix contact links refer to missing CRM cards")


async def _read_card_links(
    session: AsyncSession,
    keys: list[CardKey],
) -> dict[CardKey, list[ContactLink]]:
    stored = {key: [] for key in keys}
    for offset in range(0, len(keys), _READ_BATCH_SIZE):
        batch = keys[offset:offset + _READ_BATCH_SIZE]
        deal_ids = [card_id for entity_type, card_id in batch if entity_type == 2]
        lead_ids = [card_id for entity_type, card_id in batch if entity_type == 1]
        predicates = []
        if deal_ids:
            predicates.append(BitrixCardContactLink.deal_id.in_(deal_ids))
        if lead_ids:
            predicates.append(BitrixCardContactLink.lead_id.in_(lead_ids))
        if not predicates:
            continue
        rows = (await session.scalars(
            select(BitrixCardContactLink)
            .where(or_(*predicates))
            .order_by(BitrixCardContactLink.position, BitrixCardContactLink.id)
        )).all()
        for row in rows:
            if row.deal_id is not None and row.lead_id is None:
                key = (2, row.deal_id)
            elif row.lead_id is not None and row.deal_id is None:
                key = (1, row.lead_id)
            else:
                raise ValueError("Stored Bitrix contact link has an invalid CRM card target")
            if key not in stored:
                raise ValueError("Stored Bitrix contact link escaped the requested card scope")
            stored[key].append((
                row.source_contact_id, row.crm_contact_id, row.position, row.is_primary,
            ))
    return stored


async def reconcile_card_contact_links(
    session: AsyncSession,
    expected: ExpectedLinks,
    *,
    write: bool = False,
) -> dict[CardKey, str]:
    """Compare or insert exact source contact links without replacing stored rows.

    A conflicting card prevents all inserts in this call. The caller owns the
    surrounding transaction and its commit or rollback.
    """
    keys = sorted(expected)
    if write:
        await _lock_card_rows(session, keys)
    stored = await _read_card_links(session, keys)

    outcomes: dict[CardKey, str] = {}
    absent: list[CardKey] = []
    for key in keys:
        current = stored[key]
        wanted = expected[key]
        if current == wanted:
            outcomes[key] = "matched"
        elif current:
            outcomes[key] = "conflict"
        elif wanted:
            absent.append(key)
            outcomes[key] = "missing"
        else:
            outcomes[key] = "matched"

    if not write or not absent or "conflict" in outcomes.values():
        return outcomes

    session.add_all(
        BitrixCardContactLink(
            deal_id=card_id if entity_type == 2 else None,
            lead_id=card_id if entity_type == 1 else None,
            source_contact_id=source_id,
            crm_contact_id=contact_id,
            position=position,
            is_primary=is_primary,
        )
        for entity_type, card_id in absent
        for source_id, contact_id, position, is_primary in expected[(entity_type, card_id)]
    )
    await session.flush()
    for key in absent:
        outcomes[key] = "inserted"
    return outcomes
