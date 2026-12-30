"""Contentor preview preserves one physical pallet per unit."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from iberbag import container_receiving
from iberbag.database import Receipt, Stock
from iberbag.receiving import ReceivingError
from test_receiving import warehouse
from test_security_regressions import restricted_web
from test_transfer import pg_databases


SINGLE = ('MEDIDA A;completa;10\nMEDIDA A;incompleta;1\n'
          'MEDIDA B;completa;8\nMEDIDA C;completa;5')
MIXED = 'MEDIDA A=15;MEDIDA B=20;MEDIDA C=10'


def test_container_preview_keeps_confirmed_counts_and_composition():
    result = container_receiving.preview('FICTÍCIO', SINGLE, MIXED)
    assert result['physical'] == 25
    assert result['totals'] == {'completa': 23, 'incompleta': 1, 'mista': 1}
    mixed = result['pallets'][-1]
    assert [value['boxes'] for value in mixed['components']] == [15, 20, 10]
    assert all(pallet['components'][0]['boxes'] is None for pallet in result['pallets'][:-1])


@pytest.mark.parametrize('bad_mixed', ['MEDIDA=4', 'MEDIDA=4;medida=5', 'A=4;B=0', 'A;B=2'])
def test_container_rejects_ambiguous_mixed_composition(bad_mixed):
    with pytest.raises(ReceivingError):
        container_receiving.preview('FICTÍCIO', '', bad_mixed)


def test_container_preview_context_and_no_stock_writes(restricted_web):
    app, owner, _, _, _, tokens = restricted_web
    token, csrf = tokens['admin']
    data = {'csrf': csrf, 'reference': 'FICTÍCIO', 'single_measure': SINGLE, 'mixed': MIXED}
    for owner_context, status in ((1, 200), (2, 403), (3, 403)):
        with TestClient(app) as client:
            client.cookies.set('wms_session', token)
            client.cookies.set('ddn_context', str(owner_context))
            result = client.post('/receipts/container/preview', data=dict(data, context_id=owner_context))
            assert result.status_code == status
            if status == 200:
                assert '25 paletes físicas' in result.text
    with Session(owner) as db:
        assert db.scalar(select(func.count()).select_from(Receipt)) == 0
        assert db.scalar(select(func.count()).select_from(Stock)) == 0


def test_container_registration_is_once_and_preserves_backup(restricted_web, pg_databases, tmp_path):
    from iberbag import backup
    from iberbag.database import ContainerPallet, ContainerReceipt
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    from conftest import BACKUP_PASSWORD
    from test_transfer import docker_client

    app, owner, engine, _, _, tokens = restricted_web
    token, csrf = tokens['admin']
    report = container_receiving.preview('FICTÍCIO', SINGLE, MIXED)
    input_data = dict(csrf=csrf, context_id='1', reference='FICTÍCIO', single_measure=SINGLE, mixed=MIXED,
                      digest=container_receiving.fingerprint(report), request_key='a'*32)
    with TestClient(app, follow_redirects=False) as client:
        client.cookies.set('wms_session', token)
        first = client.post('/receipts/container/confirm', data=input_data)
        assert first.status_code == 303
        assert client.post('/receipts/container/confirm', data=input_data).headers['location'] == first.headers['location']
        assert client.post('/receipts/container/confirm', data=dict(input_data, request_key='b'*32)).status_code == 409
        assert '25 paletes registadas' in client.get(first.headers['location']).text
    with Session(engine) as db:
        ids = db.scalars(select(ContainerPallet.id)).all()
        assert len(set(ids)) == 25
        assert db.scalar(select(func.count()).select_from(ContainerReceipt)) == 1
        assert db.scalar(select(func.count()).select_from(Stock)) == 0
        with pytest.raises(DBAPIError):
            db.execute(text("UPDATE iberbag_container_pallets SET kind='completa'"))
    folder = tmp_path / 'containers'
    backup.backup(owner, folder, runner=docker_client, passphrase=BACKUP_PASSWORD)
    target = pg_databases(restricted=True)
    assert backup.restore(target, folder, runner=docker_client, passphrase=BACKUP_PASSWORD)['status'] == 'reconciled'
    with Session(target) as db:
        assert set(db.scalars(select(ContainerPallet.id))) == set(ids)


def test_container_places_reserves_counts_and_releases_only_on_shipment(restricted_web, pg_databases, tmp_path):
    from iberbag import physical_locations
    from iberbag.database import ContainerPallet
    from test_shared_locations import activate
    from test_ddn_contexts import scoped

    _, owner, engine, _, accounts, _ = restricted_web
    admin, operator = accounts['admin'][0], accounts['operador'][0]
    for slot in ('A101','A102','A103','A104'):
        activate(owner, admin, slot)
    report = container_receiving.preview('FICTÍCIO', 'A;completa;2\nA;incompleta;1', 'A=4;B=5')
    with scoped(engine, 1) as db:
        digest = container_receiving.fingerprint(report)
        with pytest.raises(ReceivingError) as denied:
            container_receiving.register(db, operator, 'a'*32, report, digest)
        assert denied.value.status == 403
        registered = container_receiving.register(db, admin, 'a'*32, report, digest)
        ids = db.scalars(select(ContainerPallet.id).where(ContainerPallet.receipt_id==registered).order_by(ContainerPallet.id)).all()
        def event(i, key, kind, slot=None, user=operator):
            return container_receiving.move(db, user, key*32, ids[i], kind, 'Confirmação fictícia', slot)
        for i, slot in enumerate(('A101','A102','A103','A104')):
            event(i, str(i+1), 'place', slot)
        with pytest.raises(ReceivingError):
            event(1, '5', 'reserve')
        event(2, '6', 'reserve')
        event(3, '7', 'reserve')
        event(0, '8', 'reserve')
        event(0, '9', 'count_missing')
        with pytest.raises(ReceivingError):
            event(0, 'b', 'ship', user=admin)
        assert physical_locations.common_state(db, 'A101')['state'] == 'pending_putaway'
        event(0, 'c', 'count_seen')
        with pytest.raises(ReceivingError):
            event(0, 'e', 'ship')
        event(0, 'e', 'ship', user=admin)
        assert physical_locations.common_state(db, 'A101')['state'] == 'free'
        assert physical_locations.common_state(db, 'A102')['state'] == 'pending_putaway'
        assert db.scalar(select(func.count()).select_from(Stock)) == 0
    with scoped(engine, 3) as db:
        assert db.scalar(select(func.count()).select_from(ContainerPallet)) == 0
    from iberbag import backup
    from conftest import BACKUP_PASSWORD
    from test_transfer import docker_client
    folder = tmp_path / 'container-circulation'
    backup.backup(owner, folder, runner=docker_client, passphrase=BACKUP_PASSWORD)
    target = pg_databases(restricted=True)
    assert backup.restore(target, folder, runner=docker_client, passphrase=BACKUP_PASSWORD)['status'] == 'reconciled'
    with scoped(target, 1) as db:
        assert physical_locations.common_state(db, 'A101')['state'] == 'free'
        assert physical_locations.common_state(db, 'A102')['state'] == 'pending_putaway'
