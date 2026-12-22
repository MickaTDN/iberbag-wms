"""Opening stock fixtures reproduce the approved layout with generated values."""
from io import BytesIO

from fastapi.testclient import TestClient
from openpyxl import Workbook
import pytest
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from iberbag import cosmopak_opening
from iberbag.database import CosmoPallet, Stock
from test_receiving import warehouse
from test_security_regressions import restricted_web
from test_transfer import pg_databases


def workbook(*rows):
    book = Workbook()
    sheet = book.active
    sheet.title = 'STOCK'
    sheet['I2'] = '=SUM(D6:D160)'
    sheet.append([])
    sheet.append([])
    sheet.append(['Artigo', 'LOTE', 'Quantidade de caixas', 'Quantidade Paletes', 'LOCALIZAÇÃO'])
    for row in rows:
        sheet.append(row)
    sheet['B6'].number_format = '0000'
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_opening_stock_keeps_missing_values_and_duplicate_positions_explicit():
    data = workbook(
        ['A', 1, None, 2, 'Z101', 'Z102'],
        ['A', '0010', 0, 1, 'Z103'],
        ['B', None, 5, 2, 'G1'],
        ['B', 'L2', 4, 1, 'z103'],
        ['C', 'L3', '=3+1', 1, 'Z105'],
    )
    report = cosmopak_opening.preview(data)
    assert report['rows'][0]['lot'] == '0001'
    assert report['rows'][0]['boxes'] is None and not report['rows'][0]['incomplete']
    assert report['rows'][1]['incomplete']
    assert [unit['source_location'] for unit in report['units'] if unit['row']==8] == ['G1','G1']
    assert report['rows'][1]['boxes'] == 0
    assert report['rows'][2]['places'] == ['G1']
    assert {'INVALID_B', 'RACK_FLOOR', 'DUPLICATE_POSITION', 'FORMULA_OR_ERROR'} == {
        issue['code'] for issue in report['issues']}
    cosmopak_opening.reconcile_positions(report, {'Z101': {'state': 'free'}, 'Z102': {'state': 'stored'}})
    assert any(issue['code'] == 'CATALOGUE_CONFLICT' for issue in report['issues'])


@pytest.mark.parametrize('role,context_id,status', [('admin', 3, 200), ('operador', 3, 403), ('admin', 1, 403)])
def test_opening_stock_preview_never_creates_pallets(restricted_web, role, context_id, status):
    app, owner, _, _, _, tokens = restricted_web
    token, csrf = tokens[role]
    data = workbook(['A', 'L1', 40, 1, 'S101'])
    with TestClient(app) as client:
        client.cookies.set('wms_session', token)
        client.cookies.set('ddn_context', str(context_id))
        response = client.post('/cosmopak/opening-stock/preview',
                               data={'csrf': csrf, 'context_id': context_id, 'request_key': 'a'*32},
                               files={'excel': ('fiction.xlsx', data)})
        assert response.status_code == status
        if status == 200:
            assert 'posição indisponível' in response.text
    with Session(owner, info={'ddn_context': 3}) as db:
        assert db.scalar(select(func.count()).select_from(CosmoPallet)) == 0
        assert db.scalar(select(func.count()).select_from(Stock)) == 0


def test_opening_box_suggestions_use_confirmed_same_type_history(restricted_web):
    from test_cosmopak import activate, confirm, place, plan, review, scoped, units

    _, owner, engine, _, accounts, _ = restricted_web
    admin, operator = accounts['admin'][0], accounts['operador'][0]
    for slot in ('A101','A102','A103'):
        activate(owner, admin, slot)
    reception = plan(engine, admin, [
        ('ART', 'Fictício', 'L1', 1, 40, ''),
        ('ART', 'Fictício', 'L2', 1, 50, ''),
        ('ART', 'Fictício', 'L1', 1, 13, 'X'),
    ])
    for pallet, slot in zip(units(engine, reception), ('A101','A102','A103')):
        place(engine, operator, pallet[0], slot)
    confirm(engine, admin, reception, review(engine, admin, operator, reception))
    report = cosmopak_opening.preview(workbook(['ART', 'L1', None, 2, 'Q2']))
    with scoped(engine, 3) as db:
        cosmopak_opening.suggest_boxes(db, report)
    assert len(report['units']) == 2
    for pallet in report['units']:
        assert pallet['boxes'] is None and pallet['slot'] is None
        assert {(item['lot'], item['boxes'], item['reception']) for item in pallet['suggestions']} == {
            ('L1', 40, reception), ('L2', 50, reception),
        }
