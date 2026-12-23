"""Opening stock fixtures reproduce the approved layout with generated values."""
from io import BytesIO

from fastapi.testclient import TestClient
from openpyxl import Workbook
import pytest
from sqlalchemy import select, func, text
from sqlalchemy.exc import DBAPIError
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
    from iberbag.transfer import archive_inventory, inventory, read_data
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
    with owner.connect() as conn:
        original_data = read_data(conn)
        assert original_data['cosmo_operations']
        for operation in original_data['cosmo_operations']:
            assert operation.pop('resolved_lot') is None
        original_inventory = inventory(original_data)
        assert archive_inventory(conn, original_inventory) == original_inventory


def test_opening_registration_allocates_ids_and_holds_only_proven_slots(restricted_web, pg_databases, tmp_path):
    from iberbag import physical_locations
    from iberbag.cosmopak import change_pallet, pallets
    from iberbag.receiving import ReceivingError
    from test_cosmopak import scoped
    from test_cosmopak_packings import command, conference, packing, picks

    app, owner, engine, _, accounts, tokens = restricted_web
    admin, operator = accounts['admin'][0], accounts['operador'][0]
    with scoped(owner, 1) as db:
        physical_locations.reconcile_common_catalogue(db, admin, 'Verificação física fictícia', True)
    source = workbook(
        ['A', 'L1', None, 2, 'Q2'],
        ['A', 'L1', 17, 1, 'A101'],
        ['B', None, None, 1, 'A102'],
    )

    def register(db, key):
        data = cosmopak_opening.preview(source)
        return cosmopak_opening.register(db, admin, key, source, 'ficticio.xlsx',
                                        data, data['sha256'], 'Prova física fictícia')

    with TestClient(app) as client:
        token, csrf = tokens['admin']
        client.cookies.set('wms_session', token)
        client.cookies.set('ddn_context', '3')
        form = dict(csrf=csrf, context_id='3', request_key='a'*32, evidence='Prova física fictícia',
                    sha256=cosmopak_opening.preview(source)['sha256'])
        files = {'excel': ('ficticio.xlsx', source)}
        invalid = client.post('/cosmopak/opening-stock/register', data=dict(form, sha256='0'*64), files=files)
        assert invalid.status_code == 409
        response = client.post('/cosmopak/opening-stock/register', data=form, files=files, follow_redirects=False)
        assert response.status_code == 303
        assert 'Q2' in client.get(response.headers['location']).text

    with scoped(engine, 3) as db:
        first = register(db, 'a'*32)
        assert register(db, 'a'*32) == first
        with pytest.raises(ReceivingError, match='Já há'):
            register(db, 'b'*32)
        rows = pallets(db, first)
        assert len({pallet.id for pallet, _ in rows}) == 4
        assert [(pallet.lot, pallet.boxes, state.local) for pallet, state in rows] == [
            ('L1', None, None), ('L1', None, None), ('L1', 17, 'A101'), ('', None, 'A102'),
        ]
        assert db.scalar(select(func.count()).select_from(Stock)) == 0
        floor_pallet = rows[0][0].id
        with pytest.raises(ReceivingError):
            change_pallet(db, admin, 'c'*32, floor_pallet, 0, 'place', 'A103', reason='Fictícia')
        change_pallet(db, admin, 'd'*32, floor_pallet, 0, 'place', 'Q201', reason='Confirmação individual fictícia')
        known_id = rows[2][0].id
        blank_id = rows[3][0].id
        with pytest.raises(ReceivingError, match='lote e caixas'):
            cosmopak_opening.reconcile_unit(db, admin, 'e'*32, blank_id, 1, 'approve', 'Fictícia')
        cosmopak_opening.reconcile_unit(db, admin, 'f'*32, blank_id, 1, 'identify', 'Etiqueta verificável', 'ORIGINAL')
        change_pallet(db, admin, '1'*32, blank_id, 2, 'place', 'A102', 30, reason='Documento de origem')
        first_event = cosmopak_opening.reconcile_unit(db, admin, '2'*32, blank_id, 3, 'approve', 'Verificação completa')
        assert cosmopak_opening.reconcile_unit(db, admin, '2'*32, blank_id, 3, 'approve', 'Verificação completa') == first_event
        cosmopak_opening.reconcile_unit(db, admin, '3'*32, known_id, 1, 'approve', 'Verificação completa')
        assert db.scalar(select(func.count()).select_from(Stock)) == 2
    with scoped(engine, 1) as db:
        for slot in ('A101','A102'):
            assert physical_locations.common_state(db, slot)['state'] == 'occupied'
        assert physical_locations.common_state(db, 'Q201')['state'] == 'pending_putaway'
        assert db.scalar(select(func.count()).select_from(CosmoPallet)) == 0

    with engine.begin() as conn, pytest.raises(DBAPIError):
        conn.execute(text("UPDATE cosmo_pallets SET lot='INVENTADO' WHERE id=:id"), {'id': blank_id})
    with engine.begin() as conn, pytest.raises(DBAPIError, match='not a rack or a direct stock entry'):
        conn.execute(text("""
            INSERT INTO stock (context_id, artigo, lote, carga, local, quantidade, stacked)
            SELECT context_id, artigo, lote, carga, 'Zona de preparação', 1, false FROM stock
            WHERE context_id=3 AND local='A101'
        """))

    shipment = packing(engine, admin, [('DDN', 'A', 'L1', 17, 1)])
    command(engine, admin, shipment, 'confirm', {'accepted': True})
    pick = picks(engine, shipment)[0]
    assert pick[1] == known_id
    command(engine, operator, shipment, 'prepare', conference(17, lot='L1'), pick=pick[0])
    command(engine, operator, shipment, 'finish_prepare')
    command(engine, operator, shipment, 'start_load')
    command(engine, operator, shipment, 'load', conference(17, lot='L1'), pick=pick[0])
    command(engine, operator, shipment, 'finish_load')
    review = command(engine, admin, shipment, 'review_dispatch', {'dispatched_on': '2027-04-05'})
    command(engine, admin, shipment, 'approve', {'review_id': review, 'accepted': True})

    from iberbag import backup
    from conftest import BACKUP_PASSWORD
    from test_transfer import docker_client
    folder = tmp_path / 'opening'
    backup.backup(owner, folder, runner=docker_client, passphrase=BACKUP_PASSWORD)
    target = pg_databases(restricted=True)
    assert backup.restore(target, folder, runner=docker_client, passphrase=BACKUP_PASSWORD)['status'] == 'reconciled'
    with scoped(target, 3) as db:
        assert db.get(CosmoPallet, blank_id).lot == 'ORIGINAL'
        restored = {pallet.id: state.status for pallet, state in pallets(db, first)}
        assert len(restored) == 4 and restored[known_id] == 'shipped'
        assert physical_locations.common_state(db, 'A101')['state'] == 'free'
        assert physical_locations.common_state(db, 'A102')['state'] == 'occupied'
