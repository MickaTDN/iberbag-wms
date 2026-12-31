"""Directed residual Iberbag audit cases with restricted PostgreSQL."""
from secrets import token_hex

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from iberbag import commercial, receiving, receipt_corrections as revisions, transferring
from iberbag.database import Putaway, Receipt, ReceiptCorrection, Stock
from test_etapa6 import approve, count, inventory, submit
from test_receipt_corrections import change, pending_order, put, receive
from test_receiving import warehouse
from test_security_regressions import restricted_web
from test_transfer import pg_databases


def test_empty_floor_inventory_cannot_release_allocated_pallet(restricted_web):
    _, _, runtime, _, users, _ = restricted_web
    admin, operator = users['admin'][0], users['operador'][0]
    with Session(runtime) as db:
        pending_order(db, admin, 'Pendente', 'ORIGINAL')
        receipt, (line,) = receive(db, admin, [('ORIGINAL','L1','1')])
        occurrence = change(db, admin, receipt, line)
        assert db.get(ReceiptCorrection, occurrence).kind == 'occurrence'
        allocation = commercial.allocations(db, receipt)[0][0].id
    proof, scopes = inventory(runtime, operator)
    count(runtime, operator, scopes['Chão'], empty=True)
    submit(runtime, operator, proof)
    approve(runtime, admin, proof)
    with Session(runtime) as db:
        with pytest.raises(receiving.ReceivingError, match='prova específica'):
            revisions.resolve_occurrence(db, admin, receipt, occurrence, proof, 'Conferência fictícia')
        with pytest.raises(receiving.ReceivingError, match='reconciliar'):
            commercial.record_collection(db, admin, allocation, 'Recolha fictícia')


@pytest.mark.parametrize('digest',[None,''])
def test_new_draft_requires_reviewed_digest_in_domain(restricted_web, digest):
    _, _, runtime, _, users, _ = restricted_web
    admin = users['admin'][0]
    with Session(runtime) as db:
        receipt = receiving.save_receipt(db, admin, token_hex(16), 'PRÉVIA', '2026-03-04', [('ART','LT','1')])
        with pytest.raises(receiving.ReceivingError, match='pré-visualização'):
            receiving.confirm_receipt(db, admin, receipt, 1, preview_digest=digest)
        assert db.get(Receipt, receipt).status == 'draft'


def test_corrected_identity_reconciles_existing_physical_hold(restricted_web, monkeypatch, pg_databases, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from conftest import BACKUP_PASSWORD
    from iberbag import backup, physical_locations, putaway_pdf, transfer
    from test_transfer import docker_client
    from iberbag.database import ReceiptDocument, ReceiptPutawayReplacement
    from test_shared_locations import activate

    _, owner, runtime, _, users, _ = restricted_web
    admin, operator = users['admin'][0], users['operador'][0]
    activate(owner, admin, 'A101')
    with Session(runtime) as db:
        receipt, (line,) = receive(db, admin, [('ORIGINAL','L1','1')])
        stale = receiving.review_putaway(db, operator, token_hex(16), line.id, 'A101', 1)
        original_pdf = db.get(ReceiptDocument,receipt).pdf
        change(db, admin, receipt, line)
        with pytest.raises(receiving.ReceivingError, match='identidade revista'):
            receiving.reconcile_putaway(db, admin, stale, 1, 'Etiqueta conferida', article='INCORRETO', lot='L2')

    def reconcile(db):
        return receiving.reconcile_putaway(db, admin, stale, 1, 'Etiqueta CORRIGIDO/L2 e posição A101 conferidas',
                                          article='CORRIGIDO', lot='L2')

    def fail_pdf(*args):
        raise RuntimeError('Falha fictícia no PDF de arrumação')

    with monkeypatch.context() as patch:
        patch.setattr(putaway_pdf, 'render_pdf', fail_pdf)
        with Session(runtime) as db, pytest.raises(RuntimeError, match='Falha fictícia'):
            reconcile(db)
    with Session(runtime) as db:
        assert db.get(Putaway, stale).status == 'draft'
        assert db.scalar(select(ReceiptPutawayReplacement.id)) is None
        assert physical_locations.common_state(db,'A101')['source_id'] == stale

    barrier = Barrier(2)
    def retry(_):
        barrier.wait(timeout=10)
        with Session(runtime) as db:
            return reconcile(db)

    with ThreadPoolExecutor(2) as pool:
        revised, repeated = pool.map(retry, range(2))
    assert revised == repeated and revised != stale
    with Session(runtime) as db:
        assert db.get(Putaway, stale).status == 'cancelled'
        assert db.get(Putaway, stale).document_pdf is None
        assert db.get(Putaway, revised).status == 'confirmed'
        assert db.get(ReceiptDocument,receipt).pdf == original_pdf
        stock = db.scalar(select(Stock).where(Stock.quantidade>0))
        assert (stock.local, stock.artigo, stock.lote, stock.quantidade) == ('A101','CORRIGIDO','L2',1)
        state = physical_locations.common_state(db,'A101')
        assert state['state'] == 'occupied' and state['stock_id'] == stock.id
    folder = tmp_path / 'arrumacao-revista'
    original = backup.backup(owner,folder,runner=docker_client,passphrase=BACKUP_PASSWORD)
    target = pg_databases(restricted=True)
    assert backup.restore(target,folder,runner=docker_client,passphrase=BACKUP_PASSWORD)['status'] == 'reconciled'
    with target.connect() as conn:
        restored = transfer.read_data(conn)
        assert restored['receipt_putaway_replacements'][0]['new_task_id'] == revised
        assert transfer.inventory(restored) == original['inventory']


def test_single_pallet_keeps_provenance_after_confirmed_transfer(restricted_web):
    _, _, runtime, _, users, _ = restricted_web
    admin, operator = users['admin'][0], users['operador'][0]
    with Session(runtime) as db:
        receipt, (line,) = receive(db, admin, [('ORIGINAL','L1','1')])
        initial = put(db, operator, line, 'A101')
        task = transferring.review_transfer(db, operator, token_hex(16), initial, 'A102', 1)
        from iberbag.database import StockTransfer
        transferring.confirm_transfer(db, operator, task)
        intermediate = db.get(StockTransfer, task).destination_stock_id
        next_task = transferring.review_transfer(db, operator, token_hex(16), intermediate, 'A103', 1)
        transferring.confirm_transfer(db, operator, next_task)
        target = db.get(StockTransfer, next_task).destination_stock_id
        correction = change(db, admin, receipt, line, stock_id=target)
        assert db.get(ReceiptCorrection, correction).kind == 'identity'
        assert db.get(Stock, target).quantidade == 0


def test_http_confirmation_rejects_missing_empty_and_stale_digest(restricted_web):
    import re
    from fastapi.testclient import TestClient

    app, _, runtime, _, users, tokens = restricted_web
    admin = users['admin'][0]
    with Session(runtime) as db:
        receipt = receiving.save_receipt(db, admin, token_hex(16), 'HTTP-DIGEST', '2026-03-04', [('ART','LT','1')])
    with TestClient(app) as client:
        token,csrf=tokens['admin']
        client.cookies.set('wms_session',token)
        path=f'/receipts/{receipt}/confirm'
        fields={'csrf':csrf,'context_id':1,'version':1}

        def read_digest():
            page = client.get(f'/receipts/{receipt}')
            return re.search(r'name="preview_digest" value="([a-f0-9]+)"', page.text).group(1)

        old = read_digest()
        with Session(runtime) as db:
            pending_order(db,admin,'Pedido posterior','ART')
        for submitted in (fields, dict(fields,preview_digest=''), dict(fields,preview_digest=old)):
            failure=client.post(path,data=submitted,follow_redirects=False)
            assert failure.status_code == 409 and 'pré-visualização' in failure.text
        new = read_digest()
        assert old != new
        assert client.post(path,data=dict(fields,preview_digest=new),follow_redirects=False).status_code == 303
        assert client.post(path,data=fields,follow_redirects=False).status_code == 303
    with Session(runtime) as db:
        assert len(commercial.allocations(db,receipt)) == 1


def test_transfer_split_keeps_ambiguous_origin_blocked(restricted_web):
    from iberbag.database import StockTransfer

    _, _, runtime, _, users, _ = restricted_web
    admin, operator = users['admin'][0], users['operador'][0]
    with Session(runtime) as db:
        receipt, (line,) = receive(db, admin, [('ORIGINAL','L1','2')])
        group = put(db, operator, line, units=2)
        task = transferring.review_transfer(db, operator, token_hex(16), group, 'A101', 1)
        transferring.confirm_transfer(db, operator, task)
        target = db.get(StockTransfer,task).destination_stock_id
        event = change(db, admin, receipt, line, stock_id=target)
        assert db.get(ReceiptCorrection,event).kind == 'occurrence'
        assert db.get(Stock,group).quantidade == db.get(Stock,target).quantidade == 1
        assert revisions.version(db,receipt) == 0


def test_pending_identity_correction_with_another_pallet_keeps_original_hold(restricted_web):
    from iberbag import physical_locations
    from test_shared_locations import activate

    _, owner, runtime, _, users, _ = restricted_web
    admin, operator = users['admin'][0], users['operador'][0]
    activate(owner, admin, 'A101')
    with Session(runtime) as db:
        receipt, (line,) = receive(db, admin, [('ORIGINAL','L1','2')])
        task = receiving.review_putaway(db, operator, token_hex(16), line.id, 'A101', 1)
        change(db, admin, receipt, line)
        with pytest.raises(receiving.ReceivingError,match='identidade conferida'):
            receiving.reconcile_putaway(db, admin, task, 1, 'Etiqueta revista e conferida', article='CORRIGIDO', lot='L2')
        state = physical_locations.common_state(db,'A101')
        assert state['state'] == 'pending_putaway' and state['source_id'] == task
        assert db.scalar(select(Stock.id)) is None


def test_upgrade_preserves_legacy_resolution_but_reopens_unproven_allocation(pg_databases, tmp_path):
    from alembic import command
    from conftest import BACKUP_PASSWORD
    from iberbag import backup, transfer
    from iberbag.database import ReceiptOccurrenceResolution, User, now_utc, seed_warehouse_layout
    from iberbag.migrations import config
    from iberbag.schema_upgrade import apply_upgrade
    from iberbag.security import set_password
    from test_transfer import docker_client

    engine = pg_databases(restricted=True)
    with engine.begin() as conn:
        cfg = config()
        cfg.attributes['connection'] = conn
        command.upgrade(cfg,'ddn_0029')
    with Session(engine) as db:
        seed_warehouse_layout(db)
        user = User(username='escritorio',display_name='Escritório',role='admin',active=True)
        set_password(user,token_hex(24))
        db.add(user)
        db.commit()
        admin = user.id
        pending_order(db,admin,'Pedido','ORIGINAL')
        receipt,(line,) = receive(db,admin,[('ORIGINAL','L1','1')])
        occurrence = change(db,admin,receipt,line)
        allocation = commercial.allocations(db,receipt)[0][0].id
    counted, places = inventory(engine,admin)
    count(engine,admin,places['Chão'],empty=True)
    submit(engine,admin,counted)
    approve(engine,admin,counted)
    with Session(engine) as db:
        legacy = ReceiptOccurrenceResolution(occurrence_id=occurrence,inventory_id=counted,actor_id=admin,
                                               evidence='Prova antiga sem a palete atribuída',created_at=now_utc())
        db.add(legacy)
        db.commit()
        ident = legacy.id
        revisions.require_line_clear(db, db.get(ReceiptCorrection,occurrence).line_id)
    folder=tmp_path/'legado'
    before=backup.backup(engine,folder,runner=docker_client,passphrase=BACKUP_PASSWORD)
    target=pg_databases(restricted=True)
    assert backup.restore(target,folder,runner=docker_client,passphrase=BACKUP_PASSWORD)['status']=='reconciled'
    assert apply_upgrade(engine,folder)['revision']=='ddn_0034'
    with engine.connect() as conn:
        assert transfer.archive_inventory(conn,before['inventory']) == before['inventory']
    with Session(engine) as db:
        assert db.get(ReceiptOccurrenceResolution,ident).occurrence_id == occurrence
        with pytest.raises(receiving.ReceivingError,match='reconciliar'):
            commercial.record_collection(db,admin,allocation,'Recolha fictícia')
