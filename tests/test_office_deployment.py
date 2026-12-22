"""The production profile closes postponed modules at both HTTP and context boundaries."""
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from iberbag import deployment
from iberbag.database import Client, StorageContext
from test_security_regressions import restricted_web
from test_receiving import warehouse
from test_transfer import pg_databases


def test_production_office_profile_blocks_postponed_contexts(restricted_web, monkeypatch):
    app, owner, _, _, _, tokens = restricted_web
    with Session(owner) as db:
        other = StorageContext(client_id=1, warehouse_id=2, area='Iberbag fora de Ovar', active=True)
        db.add(other)
        db.flush()
        other_id = other.id
        db.commit()

    monkeypatch.setattr(deployment, 'OFFICE_ONLY', True)
    routes = [
        ('GET', '/nkt/stock'), ('GET', '/nkt/documents/1.pdf'),
        ('POST', '/nkt/entries/1/confirm'), ('GET', '/alcobre/stock'),
        ('GET', '/alcobre/entries/1/source.pdf'), ('GET', '/alcobre/dispatch-documents/1.pdf'),
        ('POST', '/alcobre/settings/zones'), ('GET', '/pwa/'),
        ('GET', '/pwa/sw.js'), ('POST', '/pwa/api/commands'),
    ]
    for role, (token, csrf) in tokens.items():
        with TestClient(app, follow_redirects=False) as client:
            client.cookies.set('wms_session', token)
            data = {'context_id': '1', 'csrf': csrf}
            for method, path in routes:
                kwargs = {'data': data} if method == 'POST' else {}
                assert client.request(method, path, **kwargs).status_code == 404, path
            for disabled in (4, 5, other_id):
                assert client.post('/context', data=dict(data, selected_context=disabled)).status_code == 400
            for enabled, path in ((1, '/stock'), (2, '/valmet/stock'), (3, '/cosmopak/stock')):
                assert client.post('/context', data=dict(data, selected_context=enabled)).status_code == 303
                assert client.get(path).status_code == 200
                data['context_id'] = str(enabled)
            if role == 'admin':
                page = client.get('/settings/clients')
                assert page.status_code == 200
                assert all(name not in page.text for name in ('NKT', 'Alcobre', 'Escapães', 'Novo cliente'))
                assert client.post('/settings/clients/4', data=dict(data, name='Inalterado')).status_code == 404
                assert client.post('/settings/contexts', data=dict(data, client='4', warehouse='1')).status_code == 404

        for stale in (4, 5, other_id):
            with TestClient(app, follow_redirects=False) as client:
                client.cookies.set('wms_session', token)
                client.cookies.set('ddn_context', str(stale))
                assert client.get('/stock').status_code == 409
                assert client.post('/settings/capacity', data={'context_id': stale, 'csrf': csrf}).status_code == 409

    with Session(owner) as db:
        assert db.get(Client, 4).name == 'NKT'
        assert db.get(Client, 5).name == 'Alcobre'
        assert len(db.scalars(select(StorageContext)).all()) == 6
