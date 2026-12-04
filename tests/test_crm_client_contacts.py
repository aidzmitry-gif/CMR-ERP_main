"""CRM contacts never alias MDM IDs and remain owned before and after a deal."""
from sqlalchemy import func, select

from core.domain.models import Contact, Counterparty, User
from modules.sales.models import CrmClientContact

OWN = {"X-User": "crm-contact-owner", "X-User-Roles": "sales"}
FOREIGN = {"X-User": "crm-contact-foreign", "X-User-Roles": "sales"}


async def setup_client(api, session):
    session.add_all([User(username='crm-contact-owner', full_name='Owner', employee_id=651,
        department='Продажи', role='sales', status='active', deal_visibility='own'),
        User(username='crm-contact-foreign', full_name='Foreign', employee_id=652,
        department='Продажи', role='sales', status='active', deal_visibility='own')])
    await session.commit()
    response = await api.post('/sales/clients', headers=OWN, json={'name':'Contact buyer', 'request_key':'client-key'})
    assert response.status_code == 201, response.text
    return response.json()['id']


async def test_contact_before_deal_replay_scope_and_numeric_link(api, session):
    client_id = await setup_client(api, session)
    path = f'/sales/clients/{client_id}/contacts'
    payload = {'full_name':'  Анна   Иванова ', 'phone':'+375 (29) 111-22-33',
               'email':' ANNA@EXAMPLE.TEST ', 'is_primary':True, 'request_key':'contact-key'}
    assert (await api.post(path, headers=FOREIGN, json=payload)).status_code == 404
    first = await api.post(path, headers=OWN, json=payload)
    assert first.status_code == 201, first.text
    contact = first.json()
    assert contact['phone'] == '+375291112233' and contact['email'] == 'anna@example.test'
    assert (await api.post(path, headers=OWN, json=payload)).json() == contact
    assert (await api.post(path, headers=OWN, json={**payload, 'full_name':'Changed'})).status_code == 409
    assert (await api.post(path, headers=OWN, json={**payload, 'request_key':'duplicate-key'})).status_code == 409
    assert (await api.get(path, headers=FOREIGN)).status_code == 404
    assert (await api.get('/sales/contacts?q=Анна', headers=FOREIGN)).json() == {'rows':[], 'total':0}
    directory = (await api.get('/sales/contacts?q=Анна', headers=OWN)).json()
    assert directory['total'] == 1 and directory['rows'][0]['crm_client_id'] == client_id
    assert directory['rows'][0]['counterparty_id'] is None and directory['rows'][0]['deal_id'] is None
    deal = (await api.post('/sales/deals', headers=OWN, json={'number':'CRM-CONTACT-DEAL',
        'title':'Order', 'counterparty':'Ignored', 'crm_client_id':client_id})).json()
    assert (await api.get(f"/sales/deals/{deal['id']}/contacts", headers=OWN)).json() == [contact]
    assert (await api.get(f'/sales/clients/{client_id}/deals', headers=FOREIGN)).status_code == 404
    assert (await api.get(f'/sales/clients/{client_id}/deals', headers=OWN)).json()[0]['id'] == deal['id']
    second = await api.post(f"/sales/deals/{deal['id']}/contacts", headers=OWN,
        json={'full_name':'Борис', 'request_key':'second-contact'})
    assert second.status_code == 201 and second.json()['crm_client_id'] == client_id, second.text
    assert await session.scalar(select(func.count()).select_from(Contact)) == 0
    assert await session.scalar(select(func.count()).select_from(Counterparty)) == 0


async def test_deal_contacts_expose_only_allowed_per_card_headers(api, session):
    client_id = await setup_client(api, session)
    client_contacts_path = f'/sales/clients/{client_id}/contacts'

    async def create_contact(full_name, *, is_primary, request_key):
        response = await api.post(client_contacts_path, headers=OWN, json={
            'full_name': full_name,
            'is_primary': is_primary,
            'request_key': request_key,
        })
        assert response.status_code == 201, response.text
        return response.json()

    first_contact = await create_contact('Card one primary', is_primary=True, request_key='card-one-primary')
    shared_contact = await create_contact('Shared contact', is_primary=False, request_key='shared-contact')
    manual_contact = await create_contact('Manual deal contact', is_primary=False, request_key='manual-contact')

    async def create_deal(owner_headers, number, deal_client_id):
        response = await api.post('/sales/deals', headers=owner_headers, json={
            'number': number,
            'title': number,
            'counterparty': 'Contact buyer',
            'crm_client_id': deal_client_id,
        })
        assert response.is_success, response.text
        return response.json()

    first_deal = await create_deal(OWN, 'CRM-CARD-ONE', client_id)
    second_deal = await create_deal(OWN, 'CRM-CARD-TWO', client_id)
    legacy_deal = await create_deal(OWN, 'CRM-CARD-LEGACY', client_id)

    foreign_client_response = await api.post('/sales/clients', headers=FOREIGN, json={
        'name': 'Foreign buyer',
        'request_key': 'foreign-client-key',
    })
    assert foreign_client_response.is_success, foreign_client_response.text
    foreign_client_id = foreign_client_response.json()['id']
    foreign_contact_response = await api.post(
        f'/sales/clients/{foreign_client_id}/contacts', headers=FOREIGN,
        json={'full_name': 'Foreign company contact', 'request_key': 'foreign-contact-key'},
    )
    assert foreign_contact_response.is_success, foreign_contact_response.text
    foreign_contact = foreign_contact_response.json()
    foreign_deal = await create_deal(FOREIGN, 'CRM-CARD-FOREIGN', foreign_client_id)

    from core.domain.bitrix_card_contact import BitrixCardContactLink
    from modules.sales.models import Deal

    first_row = await session.get(Deal, first_deal['id'])
    assert first_row is not None
    # Keep the manually selected legacy contact separate from the captured Bitrix links.
    first_row.crm_contact_id = manual_contact['id']
    session.add_all([
        BitrixCardContactLink(
            deal_id=first_deal['id'], crm_contact_id=first_contact['id'],
            source_contact_id='8101', position=0, is_primary=True,
        ),
        BitrixCardContactLink(
            deal_id=first_deal['id'], crm_contact_id=shared_contact['id'],
            source_contact_id='8102', position=1, is_primary=False,
        ),
        BitrixCardContactLink(
            deal_id=second_deal['id'], crm_contact_id=shared_contact['id'],
            source_contact_id='8102', position=0, is_primary=True,
        ),
        # A stale cross-company source link must never leak the foreign contact.
        BitrixCardContactLink(
            deal_id=first_deal['id'], crm_contact_id=foreign_contact['id'],
            source_contact_id='8199', position=2, is_primary=False,
        ),
    ])
    await session.commit()

    contacts_before = (await api.get(client_contacts_path, headers=OWN)).json()
    legacy_response = await api.get(f"/sales/deals/{legacy_deal['id']}/contacts", headers=OWN)
    assert legacy_response.status_code == 200, legacy_response.text
    assert legacy_response.json() == contacts_before
    assert all('deal_position' not in row and 'deal_is_primary' not in row for row in legacy_response.json())

    first_response = await api.get(f"/sales/deals/{first_deal['id']}/contacts", headers=OWN)
    second_response = await api.get(f"/sales/deals/{second_deal['id']}/contacts", headers=OWN)
    assert first_response.status_code == second_response.status_code == 200
    first_by_id = {row['id']: row for row in first_response.json()}
    second_by_id = {row['id']: row for row in second_response.json()}

    assert first_contact['id'] in first_by_id and shared_contact['id'] in first_by_id
    assert shared_contact['id'] in second_by_id
    assert foreign_contact['id'] not in first_by_id and foreign_contact['id'] not in second_by_id

    first_primary = first_by_id[first_contact['id']]
    first_shared = first_by_id[shared_contact['id']]
    second_shared = second_by_id[shared_contact['id']]
    assert type(first_primary['deal_position']) is int and first_primary['deal_position'] == 0
    assert type(first_primary['deal_is_primary']) is bool and first_primary['deal_is_primary'] is True
    assert type(first_shared['deal_position']) is int and first_shared['deal_position'] == 1
    assert type(first_shared['deal_is_primary']) is bool and first_shared['deal_is_primary'] is False
    assert type(second_shared['deal_position']) is int and second_shared['deal_position'] == 0
    assert type(second_shared['deal_is_primary']) is bool and second_shared['deal_is_primary'] is True
    # Per-deal primary selection must not rewrite the contact's client-wide primary flag.
    assert first_primary['is_primary'] is True
    assert first_shared['is_primary'] is second_shared['is_primary'] is False
    for contact_id, row in first_by_id.items():
        if contact_id not in {first_contact['id'], shared_contact['id']}:
            assert 'deal_position' not in row and 'deal_is_primary' not in row
    for contact_id, row in second_by_id.items():
        if contact_id != shared_contact['id']:
            assert 'deal_position' not in row and 'deal_is_primary' not in row

    contacts_after = (await api.get(client_contacts_path, headers=OWN)).json()
    assert {row['id']: row['is_primary'] for row in contacts_after} == {
        row['id']: row['is_primary'] for row in contacts_before
    }

    assert (await api.get(f"/sales/deals/{first_deal['id']}/contacts", headers=FOREIGN)).status_code == 404
    assert (await api.get(f"/sales/deals/{foreign_deal['id']}/contacts", headers=OWN)).status_code == 404
    assert (await api.get(f"/sales/deals/{foreign_deal['id']}/contacts", headers=FOREIGN)).status_code == 200


async def test_primary_collision_and_rejected_duplicate_leave_mdm_and_primary_unchanged(api, session):
    client_id = await setup_client(api, session)
    path = f'/sales/clients/{client_id}/contacts'
    a = (await api.post(path, headers=OWN, json={'full_name':'First','is_primary':True,'request_key':'first-key'})).json()
    b = (await api.post(path, headers=OWN, json={'full_name':'Second','request_key':'second-key'})).json()
    cp = Counterparty(name='Unrelated master data')
    session.add(cp)
    await session.flush()
    legacy = Contact(id=b['id'], counterparty_id=cp.id, full_name='Legacy same ID', is_primary=False)
    session.add(legacy)
    await session.commit()
    assert (await api.patch(f"{path}/{b['id']}/primary", headers=FOREIGN)).status_code == 404
    assert (await api.post(path, headers=OWN, json={'full_name':'Second','is_primary':True,'request_key':'another-key'})).status_code == 409
    assert (await api.get(path, headers=OWN)).json()[0]['id'] == a['id']
    assert (await api.patch(f"{path}/{b['id']}/primary", headers=OWN)).status_code == 200
    assert (await api.get(path, headers=OWN)).json()[0]['id'] == b['id']
    await session.refresh(legacy)
    assert legacy.is_primary is False
    assert await session.scalar(select(func.count()).select_from(CrmClientContact).where(CrmClientContact.is_primary.is_(True))) == 1
    assert (await api.patch(f'{path}/9999/primary', headers=OWN)).status_code == 404
