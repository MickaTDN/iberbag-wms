"""Directed reproductions of the independent Iberbag audit, using restricted PostgreSQL."""
from conftest import confirm_reviewed_receipt
from datetime import date
from secrets import token_hex

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from iberbag import commercial, dispatching, inventorying, receipt_corrections as revisions, receiving
from iberbag.database import Receipt, ReceiptCorrection, ReceiptLine, Stock
from test_etapa6 import approve, count, inventory, submit
from test_receipt_corrections import change, pending_order, put, receive
from test_receiving import warehouse
from test_transfer import pg_databases
from test_security_regressions import restricted_web


@pytest.mark.parametrize("warehouse", ["ddn_0031"], indirect=True)
def test_occurrence_excludes_only_affected_stock_from_fifo(restricted_web):
    _, _, engine, _, users, _ = restricted_web
    admin, operator = users['admin'][0], users['operador'][0]
    with Session(engine) as db:
        receipt, (line,) = receive(db, admin)
        stock = put(db, operator, line, units=3)
        order = dispatching.save_preparation(db, admin, token_hex(16), 'Saída A', [('L1','1')])
        dispatching.review_preparation(db, admin, order, 1)
        dispatching.confirm_preparation(db, admin, order)
        ready = dispatching.save_order(db, admin, token_hex(16), 'Reserva anterior', [('ORIGINAL','L1','1')])
        dispatching.review_order(db, admin, ready, 1)
        pick, = dispatching.picks(db, ready)
        ident = change(db, admin, receipt, line, stock_id=stock)
        assert db.get(ReceiptCorrection, ident).kind == 'occurrence'
        with pytest.raises(receiving.ReceivingError, match='reconciliar'):
            dispatching.check_order(db, admin, ready, {pick.id:1})
        assert dispatching.picks(db, ready)[0].actual is None
        dispatching.cancel_order(db, admin, ready, 'Lista sem recolha física', True)
        other, (other_line,) = receive(db, admin, code='OUTRA-CARGA')
        eligible = put(db, operator, other_line)
        new = dispatching.save_preparation(db, admin, token_hex(16), 'Saída B', [('L1','1')])
        dispatching.review_preparation(db, admin, new, 1)
        assert [p.stock_id for p in dispatching.picks(db, new)] == [eligible]
        with pytest.raises(receiving.ReceivingError, match='reconcilia'):
            inventorying.close_preparation(db, admin, order, 'Conferência física fictícia')
        assert db.get(Stock, stock).quantidade == 2


# Build the pre-stabilization surplus to exercise the correction floor itself.
# On head the generic adjustment is already rejected before correction.
@pytest.mark.parametrize("warehouse", ["ddn_0031"], indirect=True)
def test_receipt_floor_includes_prior_allocations_after_inventory(restricted_web):
    _, _, engine, _, users, _ = restricted_web
    admin, operator = users['admin'][0], users['operador'][0]
    with Session(engine) as db:
        pending_order(db, admin, 'Pedido', 'ORIGINAL')
        receipt, (line,) = receive(db, admin)
        allocation, *_ = commercial.allocations(db, receipt)[0]
        commercial.record_collection(db, admin, allocation.id, 'Recolha integral conferida')
        stock = put(db, operator, line)
        line_id = line.id
    ident, places = inventory(engine, operator)
    count(engine, operator, places['Chão'], [('ORIGINAL','L1','ENTRADA-FICT','2')])
    submit(engine, operator, ident)
    approve(engine, admin, ident)
    with Session(engine) as db:
        line = db.get(ReceiptLine, line_id)
        event_id = revisions.correct(db, admin, receipt, line.id, 0, token_hex(16), 'identity', 2,
                                     'Identidade divergente', 'Paletes verificadas', article='NOVA', lot='L2',
                                     stock_id=stock, stock_clock=inventorying.clock(db, 'Chão'))
        assert db.get(ReceiptCorrection, event_id).kind == 'occurrence'
        assert revisions.effective_quantity(db, line) == 3
        assert db.get(Stock, stock).quantidade == 2


def test_revision_can_add_to_original_partial_allocation(restricted_web):
    _, _, engine, _, users, _ = restricted_web
    admin = users['admin'][0]
    with Session(engine) as db:
        pending_order(db, admin, 'Parcial', 'ORIGINAL')
        receipt, (line,) = receive(db, admin, [('ORIGINAL','L1','1')])
        original = commercial.allocations(db, receipt)[0][0]
        change(db, admin, receipt, line, kind='increase')
        assert [(a.id, a.quantidade) for a, *_ in commercial.allocations(db, receipt)][:1] == [(original.id, 1)]
        assert [a.quantidade for a, *_ in commercial.allocations(db, receipt)] == [1, 1]


def test_preview_consumes_choices_before_later_receipt_lines(restricted_web):
    _, _, engine, _, users, _ = restricted_web
    admin = users['admin'][0]
    with Session(engine) as db:
        day = date(2027, 4, 9)
        first = pending_order(db, admin, 'Primeiro', 'ART', when=day)
        second = pending_order(db, admin, 'Segundo', 'ART', when=day)
        receipt = receiving.save_receipt(db, admin, token_hex(16), 'DUAS-LINHAS', '2026-03-04',
                                         [('ART','A','2'),('ART','B','2')])
        lines = db.scalars(select(ReceiptLine).where(ReceiptLine.receipt_id == receipt).order_by(ReceiptLine.id)).all()
        plan = commercial.incoming_plan(db, receipt, {lines[0].id:first})
        assert [(row['order'].id,row['quantidade']) for row in plan if row.get('pending')] == [(first,2),(second,2)]
        confirm_reviewed_receipt(db, admin, receipt, 1, {lines[0].id:first})
        assert db.get(Receipt, receipt).status == 'confirmed'


def test_stale_putaway_can_be_reconciled_without_emptying_rack(restricted_web):
    from fastapi.testclient import TestClient
    from test_shared_locations import activate
    app, owner, engine, _, users, tokens = restricted_web
    admin, operator = users['admin'][0], users['operador'][0]
    activate(owner, admin, 'A101')
    with Session(engine) as db:
        receipt, (line,) = receive(db, admin)
        task = receiving.review_putaway(db, operator, token_hex(16), line.id, 'A101', 1)
        change(db, admin, receipt, line, kind='increase')
        with pytest.raises(receiving.ReceivingError, match='corrigida'):
            receiving.confirm_putaway(db, operator, task)
        proof = 'Palete e etiqueta conferidas em A101'
        with pytest.raises(receiving.ReceivingError) as forbidden:
            receiving.reconcile_putaway(db, operator, task, 1, proof)
        assert forbidden.value.status == 403
        with pytest.raises(receiving.ReceivingError, match='atribuição exclusiva'):
            receiving.reconcile_putaway(db, admin, task, 0, proof)
    with TestClient(app) as client:
        token,csrf=tokens['admin']
        client.cookies.set('wms_session',token)
        assert f'href="/putaway/{task}"' in client.get(f'/receipts/{receipt}').text
        fields = {'csrf':csrf, 'context_id':1, 'revision':1, 'evidence':proof}
        path = f'/putaway/{task}/reconcile'
        assert client.post(path,data=fields,follow_redirects=False).status_code == 409
        assert client.post(path,data=dict(fields,physically_present='1'),follow_redirects=False).status_code == 303
    with Session(engine) as db:
        assert receiving.reconcile_putaway(db, admin, task, 1, proof) == task
        from iberbag import physical_locations
        with Session(engine, info={'ddn_context': 3}) as other:
            visible = physical_locations.physical_statuses(other)['A101']
            assert visible['state'] == 'occupied' and visible['stock_id'] is None
        stock = db.scalar(select(Stock).where(Stock.local=='A101'))
        assert stock.quantidade == 1


def test_admin_can_intervene_on_historical_operator_draft(restricted_web):
    _, owner, engine, _, users, _ = restricted_web
    admin, operator = users['admin'][0], users['operador'][0]
    with Session(owner) as db:
        draft = Receipt(request_key=token_hex(16), payload_hash='0'*64, code='HISTORICA',
                        received_on=date(2026,3,4), created_by=operator, version=1)
        db.add(draft)
        db.flush()
        receipt = draft.id
        db.add(ReceiptLine(receipt_id=receipt, artigo='ART', lote='LT', quantidade=1))
        db.commit()
    with Session(engine) as db:
        key = db.get(Receipt, receipt).request_key
        receiving.save_receipt(db, admin, key, 'HISTORICA', '2026-03-04', [('ART','LT','2')], receipt, 1,
                               intervention='Guia do operador conferida')
        for _ in range(2):
            confirm_reviewed_receipt(db, admin, receipt, 2, intervention='Receção histórica conferida')
        assert db.get(Receipt, receipt).created_by == operator
        assert db.get(Receipt, receipt).receiver == "admin"
        assert db.scalar(select(ReceiptLine.quantidade).where(ReceiptLine.receipt_id==receipt)) == 2
        from iberbag.database import Audit
        interventions = db.scalars(select(Audit).where(Audit.action=='INTERVIR_RASCUNHO_ENTRADA')).all()
        assert len(interventions) == 2
        assert all(event.username == 'admin' and f'original #{operator}' in event.details for event in interventions)


def test_reviewed_pdf_preserves_proven_legacy_putaway_types(restricted_web):
    from io import BytesIO
    from pypdf import PdfReader
    from iberbag.database import ReceiptCorrectionDocument
    _, _, engine, _, users, _ = restricted_web
    admin, operator = users['admin'][0], users['operador'][0]
    with Session(engine) as db:
        receipt = receiving.save_receipt(db, admin, token_hex(16), 'TIPOS', '2026-03-04', [('ART','L','3')])
        confirm_reviewed_receipt(db, admin, receipt, 1)
        line = db.scalar(select(ReceiptLine).where(ReceiptLine.receipt_id==receipt))
        put(db, operator, line)
        put(db, operator, line, stacked=True)
        event_id = change(db, admin, receipt, line, kind='increase')
        document = db.scalar(select(ReceiptCorrectionDocument).where(ReceiptCorrectionDocument.correction_id==event_id))
        content = ' '.join(page.extract_text() for page in PdfReader(BytesIO(document.pdf)).pages)
        assert 'Conjuntos sobrepostos' in content and 'Stock normal' in content
        assert 'Quantidade original da guia: 3 unidades' in content
        assert 'unidades documentais' in content and '2 PALETES FÍSICAS' in content


def test_receipt_confirmation_and_edits_reject_a_different_administrator(restricted_web):
    from test_dispatching import second_office_actor

    _, owner, engine, _, users, _ = restricted_web
    admin = users['admin'][0]
    other = second_office_actor(owner)
    with Session(engine) as db:
        key = token_hex(16)
        pending = pending_order(db, admin, 'Pedido', 'ART')
        receipt = receiving.save_receipt(db, admin, key, 'ALHEIA', '2026-03-04', [('ART','LT','1')])
        line = db.scalar(select(ReceiptLine.id).where(ReceiptLine.receipt_id==receipt))
        for action in (
            lambda: confirm_reviewed_receipt(db, other, receipt, 1),
            lambda: confirm_reviewed_receipt(db, other, receipt, 1, {line:pending}, intervention='Tentativa'),
            lambda: receiving.save_receipt(db, other, key, 'ALHEIA', '2026-03-04', [('ART','LT','2')],
                                           receipt, 1, intervention='Tentativa'),
        ):
            with pytest.raises(receiving.ReceivingError) as error:
                action()
            assert error.value.status == 403
        assert db.get(Receipt, receipt).status == 'draft'
        assert db.get(ReceiptLine, line).quantidade == 1
        assert not commercial.allocations(db, receipt)


@pytest.mark.parametrize("warehouse", ["ddn_0031"], indirect=True)
def test_two_administrators_cannot_confirm_competing_preparations(restricted_web):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from iberbag.database import DispatchDocument, DispatchOrder
    from test_dispatching import second_office_actor

    _, owner, engine, _, users, _ = restricted_web
    admin, other = users['admin'][0], second_office_actor(owner)
    barrier = Barrier(2)
    with Session(engine) as db:
        _, (line,) = receive(db, admin, [('ART','L','1')])
        stock = put(db, admin, line)
        orders = [(actor, dispatching.save_preparation(db, actor, token_hex(16), f'Saída {actor}', [('L','1')]))
                  for actor in (admin, other)]
        for actor, ident in orders:
            dispatching.review_preparation(db, actor, ident, 1)
    def confirm(pair):
        actor, ident = pair
        barrier.wait(timeout=10)
        with Session(engine) as db:
            try:
                dispatching.confirm_preparation(db, actor, ident)
            except receiving.ReceivingError as exc:
                assert 'Stock insuficiente para ART/L' in str(exc)
                return False
            return True
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(confirm, orders)) == [False, True]
    with Session(engine) as db:
        assert db.get(Stock, stock).quantidade == 0
        assert sorted(db.get(DispatchOrder, ident).status for _, ident in orders) == ['confirmed', 'draft']
        assert len(db.scalars(select(DispatchDocument)).all()) == 1


def test_preview_preserves_choices_and_refuses_a_stale_http_confirmation(restricted_web):
    import re
    from fastapi.testclient import TestClient

    app, _, engine, _, users, tokens = restricted_web
    admin = users['admin'][0]
    with Session(engine) as db:
        day = date(2027,4,9)
        first = pending_order(db, admin, 'Primeiro', 'ART', when=day)
        pending_order(db, admin, 'Segundo', 'ART', when=day)
        receipt = receiving.save_receipt(db, admin, token_hex(16), 'HTTP-TAREFA', '2026-03-04',
                                         [('ART','A','2'),('ART','B','2')])
        line_id = db.scalar(select(ReceiptLine.id).where(ReceiptLine.receipt_id==receipt).order_by(ReceiptLine.id).limit(1))
    with TestClient(app) as client:
        token, csrf = tokens['admin']
        client.cookies.set('wms_session', token)
        path = f'/receipts/{receipt}/confirm'
        assert 'Aplicar escolha e rever saldos' in client.get(f'/receipts/{receipt}').text
        fields = {'csrf':csrf, 'context_id':1, 'version':1}
        preview = client.post(path,data=dict(fields, choose_line=line_id, pending_selection=first))
        assert preview.status_code == 200 and 'Confirmar receção' in preview.text
        digest = re.search(r'name="preview_digest" value="([a-f0-9]+)"', preview.text).group(1)
        fields[f'pending_order_{line_id}'] = first
        with Session(engine) as db:
            pending_order(db, admin, 'Surgiu depois', 'ART', when=date(2027,4,8))
        stale = client.post(path, data=dict(fields, preview_digest=digest), follow_redirects=False)
        assert stale.status_code == 409
    with Session(engine) as db:
        assert db.get(Receipt, receipt).status == 'draft' and not commercial.allocations(db, receipt)


@pytest.mark.parametrize("warehouse", ["ddn_0031"], indirect=True)
def test_resolution_is_proven_idempotent_and_restored_with_remaining_hold(restricted_web, pg_databases, tmp_path):
    from conftest import BACKUP_PASSWORD
    from iberbag import backup, transfer
    from iberbag.database import ReceiptOccurrenceProof
    from sqlalchemy.exc import DBAPIError
    from test_transfer import docker_client

    _, owner, engine, _, users, _ = restricted_web
    admin, operator = users['admin'][0], users['operador'][0]
    with Session(engine) as db:
        safe, (safe_line,) = receive(db, admin, code='RECONCILIAR-0')
        safe_stock = put(db, operator, safe_line, units=3)
        blocked, (blocked_line,) = receive(db, admin, [('OUTRO','L3','3')], code='RECONCILIAR-1')
        blocked_stock = put(db, operator, blocked_line, units=3)
        order = dispatching.save_preparation(db, admin, token_hex(16), 'Saída', [('L3','1')])
        dispatching.review_preparation(db, admin, order, 1)
        dispatching.confirm_preparation(db, admin, order)
        inventorying.close_preparation(db, admin, order, 'Palete conferida e recolhida')
        blocked_occurrence = change(db, admin, blocked, blocked_line, stock_id=blocked_stock)

    def verify_floor(units, extra=()):
        inv, places = inventory(engine, operator)
        count(engine, operator, places['Chão'], [('ORIGINAL','L1','RECONCILIAR-0',str(units)),
                                                ('OUTRO','L3','RECONCILIAR-1','2'), *extra])
        submit(engine, operator, inv)
        approve(engine, admin, inv)
        return inv

    verify_floor(4)  # Proven mixed origin creates a stock-specific occurrence.
    with Session(engine) as db:
        safe_line = db.scalar(select(ReceiptLine).where(ReceiptLine.receipt_id==safe))
        occurrence = change(db, admin, safe, safe_line, stock_id=safe_stock)
        with pytest.raises(receiving.ReceivingError, match='inventário aprovado'):
            revisions.resolve_occurrence(db, admin, safe, occurrence, 999, 'Documento fictício')
        with pytest.raises(receiving.ReceivingError) as denied:
            revisions.resolve_occurrence(db, operator, safe, occurrence, 999, 'Documento fictício')
        assert denied.value.status == 403
    inv = verify_floor(4)
    with Session(engine) as db:
        _, (other,) = receive(db, admin, [('TERCEIRO','L4','1')], code='OUTRA')
        put(db, operator, other)
        with pytest.raises(receiving.ReceivingError, match='movimentos após'):
            revisions.resolve_occurrence(db, admin, safe, occurrence, inv, 'Guia e etiqueta conferidas')
        with pytest.raises(receiving.ReceivingError, match='prova específica'):
            revisions.resolve_occurrence(db, admin, blocked, blocked_occurrence, inv, 'Guia e etiqueta conferidas')
    inv = verify_floor(4, [('TERCEIRO','L4','OUTRA','1')])
    with Session(engine) as db:
        args = (db, admin, safe, occurrence, inv, 'Guia e etiquetas conferidas documental e fisicamente')
        resolution = revisions.resolve_occurrence(*args)
        assert revisions.resolve_occurrence(*args) == resolution
        assert dispatching.availability(db, 'ORIGINAL','L1')['total'] == 4
        with pytest.raises(receiving.ReceivingError, match='reconciliar'):
            revisions.require_stock_clear(db, blocked_stock)
    with engine.begin() as conn, pytest.raises(DBAPIError):
        conn.execute(ReceiptOccurrenceProof.__table__.delete())
    folder = tmp_path / 'reconciliacao'
    original = backup.backup(owner, folder, runner=docker_client, passphrase=BACKUP_PASSWORD)
    target = pg_databases(restricted=True)
    assert backup.restore(target, folder, runner=docker_client, passphrase=BACKUP_PASSWORD)['status'] == 'reconciled'
    with target.connect() as conn:
        restored = transfer.read_data(conn)
        assert transfer.inventory(restored) == original['inventory']
        restored['receipt_occurrence_proofs'][0]['quantity'] += 1
        with pytest.raises(ValueError,match='Prova específica divergente'):
            revisions.validate_snapshot(restored)
    with Session(target) as db:
        assert db.get(ReceiptOccurrenceProof, resolution).occurrence_id == occurrence
        revisions.require_stock_clear(db, safe_stock)
        with pytest.raises(receiving.ReceivingError, match='reconciliar'):
            revisions.require_stock_clear(db, blocked_stock)


def test_revision_allocation_is_idempotent_under_concurrent_runtime_retries(restricted_web, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from sqlalchemy.exc import DBAPIError
    from iberbag.database import PendingAllocation

    _, _, runtime, _, users, _ = restricted_web
    admin = users['admin'][0]
    with Session(runtime) as db:
        pending_order(db, admin, 'Parcial', 'ORIGINAL')
        receipt, (line,) = receive(db, admin, [('ORIGINAL','L1','1')])
        line_id = line.id
    barrier = Barrier(2)
    key = token_hex(16)

    def fail_revision_pdf(*_):
        raise RuntimeError('Falha fictícia do documento revisto')

    with monkeypatch.context() as patch:
        patch.setattr(revisions, 'render_revision', fail_revision_pdf)
        with Session(runtime) as db:
            with pytest.raises(RuntimeError, match='Falha fictícia'):
                change(db, admin, receipt, db.get(ReceiptLine, line_id), kind='increase', key=key)
            assert revisions.version(db, receipt) == 0
            assert commercial.allocated(db, line_id) == 1

    def revise(_):
        barrier.wait(timeout=10)
        with Session(runtime) as db:
            return change(db, admin, receipt, db.get(ReceiptLine, line_id), kind='increase', key=key)

    with ThreadPoolExecutor(2) as pool:
        first, retry = pool.map(revise, range(2))
    assert first == retry
    with Session(runtime) as db:
        alloc = [row for row,*_ in commercial.allocations(db, receipt)]
        assert [(a.quantidade,a.correction_id) for a in alloc] == [(1,None),(1,first)]
        pending_id = alloc[0].pending_id
        for revision in (None, first):
            with pytest.raises(DBAPIError):
                db.execute(PendingAllocation.__table__.insert().values(
                    receipt_line_id=line_id, pending_id=pending_id, quantidade=1, actor='admin',
                    correction_id=revision))
                db.commit()
            db.rollback()
        assert commercial.allocated(db, line_id) == 2


def test_migration_0028_reapplies_least_privilege_and_existing_holds(pg_databases, tmp_path):
    import os
    from alembic import command
    from psycopg import sql
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import DBAPIError
    from conftest import BACKUP_PASSWORD
    from iberbag import backup, transfer
    from iberbag.database import ReceiptOccurrenceResolution, User, seed_warehouse_layout
    from iberbag.migrations import config
    from iberbag.privileges import grant_runtime, validate_runtime
    from iberbag.schema_upgrade import apply_upgrade
    from iberbag.security import set_password
    from test_transfer import docker_client

    owner = pg_databases(restricted=True)
    with owner.begin() as conn:
        cfg = config()
        cfg.attributes['connection'] = conn
        command.upgrade(cfg, 'ddn_0028')
    with Session(owner) as db:
        seed_warehouse_layout(db)
        user = User(username='escritorio', display_name='Escritório', role='admin', active=True)
        set_password(user, token_hex(24))
        db.add(user)
        db.commit()
        admin = user.id
        receipt, (line,) = receive(db, admin)
        stock = put(db, admin, line, units=3)
        order = dispatching.save_preparation(db, admin, token_hex(16), 'Saída A', [('L1','1')])
        dispatching.review_preparation(db, admin, order, 1)
        dispatching.confirm_preparation(db, admin, order)
        change(db, admin, receipt, line, stock_id=stock)
        assert dispatching.availability(db, 'ORIGINAL','L1')['total'] == 2
    folder = tmp_path / 'anterior'
    original = backup.backup(owner, folder, runner=docker_client, passphrase=BACKUP_PASSWORD)
    target = pg_databases(restricted=True)
    assert backup.restore(target, folder, runner=docker_client, passphrase=BACKUP_PASSWORD)['status'] == 'reconciled'
    role, password = 'runtime_'+token_hex(6), token_hex(24)
    maintenance = create_engine(make_url(os.environ['WMS_TEST_POSTGRES_URL']).set(database=owner.url.database))
    with maintenance.begin() as conn:
        conn.exec_driver_sql(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}').format(
            sql.Identifier(role), sql.Literal(password)).as_string())
    runtime = create_engine(owner.url.set(username=role, password=password))
    try:
        assert apply_upgrade(owner, folder)['revision'] == 'ddn_0035'
        with owner.begin() as conn:
            assert transfer.archive_inventory(conn, original['inventory']) == original['inventory']
            grant_runtime(conn, role, True)
        with runtime.connect() as conn:
            assert conn.scalar(text('SELECT current_user')) == role
            validate_runtime(conn)
        with Session(runtime) as db:
            assert dispatching.availability(db, 'ORIGINAL','L1')['total'] == 0
            with pytest.raises(receiving.ReceivingError, match='reconciliar'):
                revisions.require_stock_clear(db, stock)
        with runtime.begin() as conn, pytest.raises(DBAPIError):
            conn.execute(ReceiptOccurrenceResolution.__table__.delete())
    finally:
        runtime.dispose()
        with maintenance.begin() as conn:
            conn.exec_driver_sql(sql.SQL('DROP OWNED BY {} CASCADE').format(sql.Identifier(role)).as_string())
            conn.exec_driver_sql(sql.SQL('DROP ROLE {}').format(sql.Identifier(role)).as_string())
        maintenance.dispose()
