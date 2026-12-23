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
    token, csrf = tokens['operador']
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
