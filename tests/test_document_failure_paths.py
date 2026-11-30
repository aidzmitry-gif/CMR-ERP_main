"""Failure-path acceptance: originals survive invalid edits and integration retries."""
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update

from core.domain.models import Counterparty, OutboxEvent
from core.services.eventbus import OutboxEventBus
from modules.finance.document_versions import on_original_issued, on_original_superseded
from modules.finance.models import Payment
from modules.sales.documents import (
    capture,
    contract_invoice_reference,
    mark_issued,
    original,
    validate_static,
)
from modules.sales.models import Deal, DealDocument, DocumentPackage, Message
from tests.test_document_versions import make_contract, make_invoice


@pytest.mark.parametrize('html', [
    '<script>document.write(Date.now())</script>', '<p onclick="change()">x</p>',
    '<meta http-equiv="refresh" content="1">', '<style>@import "https://example.com/a.css";</style>',
    '<p style="background:u\\72l(https://example.com/x)">x</p>',
    '<p style="background:url(https://example.com/x)">x</p>',
    '<svg><animate attributeName="fill"/></svg>', '<a href="https://example.com">x</a>',
])
def test_non_static_forms_cannot_become_an_original(html):
    with pytest.raises(HTTPException) as exc:
        validate_static(html)
    assert exc.value.status_code == 422


def test_static_form_keeps_embedded_images_and_arbitrary_customer_text():
    validate_static('<meta charset="utf-8"><style>p {color: black}</style><p style="color:blue">Product url(123)</p><img src="data:image/png;base64,YWJj"><a href="#terms">Terms</a>')


async def test_original_integrity_and_history_deletion_are_enforced(api, session):
    _, body, *_ = await make_invoice(api, session)
    doc = await session.get(DealDocument, body['id'])
    # Deliberate SQL corruption simulates a damaged SQLite backup, bypassing ORM.
    await session.execute(update(DealDocument).where(DealDocument.id == doc.id).values(original_html='corrupted'))
    await session.commit()
    assert (await api.get(f"/sales/documents/{doc.id}/render")).status_code == 409
    assert (await api.get(f"/sales/documents/{doc.id}/snapshot")).status_code == 409
    await session.delete(doc)
    with pytest.raises(ValueError, match='нельзя удалить'):
        await session.flush()
    await session.rollback()


async def test_issue_identity_cannot_be_rewritten(api, session):
    _, body, *_ = await make_invoice(api, session)
    doc = await session.get(DealDocument, body['id'])
    doc.issued_by = 'someone else'
    with pytest.raises(ValueError, match='Историю выпуска'):
        await session.flush()
    await session.rollback()


async def test_package_integrity_and_exact_selected_versions(api, session):
    deal, invoice, *_ = await make_invoice(api, session)
    contract, _ = await make_contract(api, session, deal)
    assert (await api.get(f"/sales/deals/{deal['id']}/package/render")).status_code == 409
    assert (await api.post(f"/sales/documents/{contract['id']}/decide", json={'approved': True})).status_code == 200
    wrong = await api.post(f"/sales/deals/{deal['id']}/send-package", json={'invoice_id': contract['id']})
    assert wrong.status_code == 409
    saved = (await api.post(f"/sales/deals/{deal['id']}/send-package")).json()
    latest = await api.get(f"/sales/deals/{deal['id']}/package/render")
    assert latest.content == (await api.get(saved['render_url'])).content
    row = await session.get(DocumentPackage, saved['package_id'])
    row.original_html = 'changed'
    with pytest.raises(ValueError, match='пакет неизменяем'):
        await session.flush()
    await session.rollback()
    await session.execute(update(DocumentPackage).values(original_html='damaged'))
    await session.commit()
    assert (await api.get(saved['render_url'])).status_code == 409
    assert (await api.get(f"/sales/deals/{deal['id']}/package/render")).status_code == 409


async def test_legacy_contract_package_requires_selection_with_two_active_invoices(api, session):
    await exercise_legacy_package_invoice_selection(api, session)


async def exercise_legacy_package_invoice_selection(api, session):
    core = api._transport.app.state.core
    assert not getattr(core.services.onec, 'outbound_document_source_available', False)
    deal, invoice, *_ = await make_invoice(api, session)
    contract, _ = await make_contract(api, session, deal)
    package_url = f"/sales/deals/{deal['id']}/send-package"
    decision = await api.post(f"/sales/documents/{contract['id']}/decide", json={'approved': True})
    assert decision.status_code == 200, decision.text
    contract_row = await session.get(DealDocument, contract['id'])
    assert contract_invoice_reference(contract_row) is None

    # The single-invoice legacy route may still prepare its original package.
    first = await api.post(package_url)
    assert first.status_code == 200, first.text
    saved = first.json()
    assert saved['invoice_id'] == invoice['id']
    before = await api.get(saved['render_url'])
    assert before.status_code == 200

    # A second persisted legacy original is sufficient to reproduce ambiguity.
    second = DealDocument(deal_id=deal['id'], kind='invoice', number='LEGACY-SECOND', status='draft')
    session.add(second)
    await session.flush()
    await capture(session, core, second)
    await mark_issued(session, core, second, 'legacy-fixture')
    second.status = 'posted'
    await session.commit()

    denied = await api.post(package_url)
    assert denied.status_code == 409, denied.text
    assert 'конкретный счёт' in denied.json()['detail']
    assert (await session.scalars(select(DocumentPackage.id))).all() == [saved['package_id']]
    assert len((await session.scalars(select(Message.id))).all()) == 1
    assert (await api.get(saved['render_url'])).content == before.content

    explicit = await api.post(package_url, json={'contract_id': contract['id'], 'invoice_id': second.id})
    assert explicit.status_code == 200, explicit.text
    assert explicit.json()['invoice_id'] == second.id
    assert explicit.json()['contract_id'] == contract['id']
    again = await api.post(package_url, json={'contract_id': contract['id'], 'invoice_id': second.id})
    assert again.json() == explicit.json()
    assert (await api.get(saved['render_url'])).content == before.content

    other_contract = DealDocument(
        deal_id=deal['id'], kind='contract', number='LEGACY-OTHER-CONTRACT', status='draft',
        template_id=contract_row.template_id, terms_json=deepcopy(contract_row.terms_json),
    )
    session.add(other_contract)
    await session.flush()
    await capture(session, core, other_contract)
    await mark_issued(session, core, other_contract, 'legacy-fixture')
    other_contract.status = 'posted'
    await session.commit()

    denied_contract = await api.post(package_url, json={'invoice_id': second.id})
    assert denied_contract.status_code == 409, denied_contract.text
    assert 'конкретный договор' in denied_contract.json()['detail']
    assert len((await session.scalars(select(DocumentPackage.id))).all()) == 2
    assert len((await session.scalars(select(Message.id))).all()) == 2
    chosen_contract = await api.post(package_url, json={'contract_id': other_contract.id, 'invoice_id': second.id})
    assert chosen_contract.status_code == 200, chosen_contract.text
    assert chosen_contract.json()['contract_id'] == other_contract.id
    assert chosen_contract.json()['package_id'] != explicit.json()['package_id']
    assert (await api.get(saved['render_url'])).content == before.content


async def test_failed_issue_does_not_retire_the_old_document(api, api_no_gateways, session):
    _, old, *_ = await make_invoice(api, session)
    new = (await api.post(f"/sales/documents/{old['id']}/revision", json={'reason': 'Retry gateway', 'request_key': 'gateway-retry'})).json()
    assert (await api_no_gateways.post(f"/sales/documents/{new['id']}/issue")).status_code == 422
    await session.rollback()
    assert (await session.get(DealDocument, old['id'])).superseded_by_id is None
    assert (await session.get(DealDocument, new['id'])).original_html is None
    assert (await api.post(f"/sales/documents/{new['id']}/issue")).status_code == 422


async def test_no_item_invoice_keeps_exact_agreed_gross_amount(api, session):
    cp = Counterparty(name='Buyer')
    session.add(cp)
    await session.flush()
    deal = Deal(number='ROUND', title='Agreed service', counterparty='Buyer', amount=Decimal('0.03'), counterparty_id=cp.id)
    session.add(deal)
    await session.commit()
    result = await api.post(f'/sales/deals/{deal.id}/documents', json={'kind': 'invoice'})
    # Service-only ERP issue is an explicit guard, not implicit gross/VAT invention.
    assert result.status_code == 422
    assert (await session.execute(select(DealDocument))).scalars().all() == []



async def test_only_drafts_can_preview_and_rejected_candidates_cannot_issue(api, session):
    deal, inv, *_ = await make_invoice(api, session)
    assert (await api.get(f"/sales/documents/{inv['id']}/preview")).status_code == 409
    contract, _ = await make_contract(api, session, deal)
    row = await session.get(DealDocument, contract['id'])
    with pytest.raises(HTTPException) as exc:
        original(row, issued_only=True)
    assert exc.value.status_code == 409
    assert (await api.post(f"/sales/documents/{contract['id']}/revision", json={'reason':'Too early', 'request_key':'too-early'})).status_code == 409
    assert (await api.post(f"/sales/documents/{contract['id']}/decide", json={'approved': False})).status_code == 200
    assert (await api.post(f"/sales/documents/{contract['id']}/issue")).status_code == 409


async def test_missing_document_and_package_ids_cannot_expose_other_records(api):
    for path in ('render', 'snapshot', 'preview'):
        assert (await api.get(f'/sales/documents/999999/{path}')).status_code == 404
    assert (await api.post('/sales/documents/999999/issue')).status_code == 404
    assert (await api.get('/sales/packages/999999/render')).status_code == 404


async def test_finance_retries_out_of_order_replacement_and_keeps_paid_identity(api, session):
    _, doc, *_ = await make_invoice(api, session)
    payload = (await session.execute(select(OutboxEvent).where(OutboxEvent.event_type == 'sales.document.posted'))).scalars().one().payload
    ctx = SimpleNamespace(session=session, services=SimpleNamespace(event_bus=OutboxEventBus()))
    replacement = dict(payload, replacement_document_id=987)
    with pytest.raises(ValueError, match='retry replacement'):
        await on_original_superseded(replacement, ctx)
    await on_original_issued(payload, ctx)
    await session.flush()
    payment = (await session.execute(select(Payment))).scalars().one()
    payment.status = 'paid'
    await on_original_superseded(replacement, ctx)
    await session.commit()
    assert payment.status == 'paid' and payment.entity_ref == f"document:{doc['id']}"
    conflicting = deepcopy(payload)
    conflicting['amount'] = '999.00'
    with pytest.raises(ValueError, match='conflicts'):
        await on_original_issued(conflicting, ctx)
    bad = deepcopy(payload)
    bad['amount'] = 240.0
    with pytest.raises(ValueError, match='exact money'):
        await on_original_issued(bad, ctx)


async def test_legacy_finance_records_require_unambiguous_identity(session):
    ctx = SimpleNamespace(session=session, services=SimpleNamespace(event_bus=OutboxEventBus()))
    legacy = {'document_id': 14, 'kind': 'invoice', 'number': 'OLD', 'amount': '20.00', 'deal_id': 44, 'replacement_document_id': 15}
    await on_original_superseded(legacy, ctx)  # No invented payment for an unknown legacy original.
    await on_original_issued(legacy, ctx)
    await session.flush()
    assert (await session.execute(select(Payment))).scalars().one().entity_ref is None
    await on_original_superseded(legacy, ctx)
    assert (await session.execute(select(Payment))).scalars().one().status == 'superseded'
    session.add(Payment(ref='OLD', amount=20, status='pending', deal_id=44))
    await session.flush()
    with pytest.raises(ValueError, match='ambiguous'):
        await on_original_superseded(legacy, ctx)
    await on_original_issued({'content_sha256': 'h', 'kind': 'contract'}, ctx)
    await on_original_superseded({'kind': 'contract'}, ctx)
    await on_original_issued({'content_sha256': 'h', 'kind': 'invoice'}, None)
    await on_original_superseded({'kind': 'invoice'}, None)
