"""Synthetic PostgreSQL phase-one Iberbag contract tests."""
from conftest import confirm_reviewed_receipt
from conftest import confirm_reviewed_preparation

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import hashlib
from io import BytesIO
from secrets import token_hex
from threading import Barrier

from fastapi.testclient import TestClient
from pypdf import PdfReader
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.orm import Session

from iberbag import commercial, dispatching, inventorying, physical_locations, receipt_corrections as revisions, receiving
from iberbag.database import (Audit, Carga, CommercialPreparation, PendingAllocation, PhysicalInventory, Putaway,
                              Receipt, ReceiptCorrection, ReceiptCorrectionDocument, ReceiptDocument, ReceiptLine, Stock)
from test_receiving import warehouse
from test_security_regressions import restricted_web
from test_transfer import pg_databases


def receive(db, admin, rows=(('ORIGINAL','L1','3'),), code='ENTRADA-FICT'):
    ident = receiving.save_receipt(db,admin,token_hex(16),code,'2026-03-04',list(rows))
    confirm_reviewed_receipt(db,admin,ident,1)
    return ident, db.scalars(select(ReceiptLine).where(ReceiptLine.receipt_id==ident).order_by(ReceiptLine.id)).all()


def put(db, operator, line, local='Chão', units=1, stacked=False, revision=0):
    ident=receiving.review_putaway(db,operator,token_hex(16),line.id,local,units,stacked,revision=revision)
    receiving.confirm_putaway(db,operator,ident)
    return db.get(Putaway,ident).stock_id


def change(db, admin, receipt, line, *, kind='identity', stock_id=None, revision=0, key=None, **options):
    if kind=='identity':
        options.setdefault('article','CORRIGIDO'); options.setdefault('lot','L2')
    if stock_id:
        options.setdefault('stock_clock',inventorying.clock(db,db.get(Stock,stock_id).local))
    return revisions.correct(db,admin,receipt,line.id,revision,key or token_hex(16),kind,1,
                             'Conferência fictícia','Prova física fictícia',stock_id=stock_id,**options)


@pytest.mark.parametrize('placed',[0,1,3])
def test_receipt_correct_one_with_original_and_effective_balances(restricted_web, placed):
    _, owner, engine, _, users, _ = restricted_web
    admin, operator = users['admin'][0], users['operador'][0]
    with Session(engine) as db:
        receipt, (original,) = receive(db,admin)
        receipt_doc=db.get(ReceiptDocument,receipt)
        original_pdf=receipt_doc.pdf
        stock_id=put(db,operator,original,units=placed) if placed else None
        key=token_hex(16)
        args=dict(stock_id=stock_id,key=key,stock_clock=inventorying.clock(db,'Chão')) if stock_id else dict(key=key)
        ident=change(db,admin,receipt,original,**args)
        assert change(db,admin,receipt,original,**args)==ident
        correction=db.get(ReceiptCorrection,ident)
        target=db.get(ReceiptLine,correction.target_line_id)
        assert (original.artigo,original.lote,original.quantidade)==('ORIGINAL','L1',3)
        assert (target.artigo,target.lote)==('CORRIGIDO','L2')
        assert [revisions.effective_quantity(db,line) for line in (original,target)]==[2,1]
        assert [receiving.remaining(db,line) for line in (original,target)]==([3-placed,0] if placed else [2,1])
        assert db.get(ReceiptDocument,receipt).pdf==original_pdf
        doc=db.scalar(select(ReceiptCorrectionDocument).where(ReceiptCorrectionDocument.correction_id==ident))
        assert doc.sha256==hashlib.sha256(doc.pdf).hexdigest()
        report=' '.join(page.extract_text() for page in PdfReader(BytesIO(doc.pdf)).pages)
        assert all(value in report for value in ('ENTRADA-FICT','Revisão 01','ORIGINAL','CORRIGIDO','Conferência fictícia'))
        if placed:
            changed=db.scalar(select(Stock).where(Stock.lote=='L2'))
            assert (changed.local,changed.quantidade)==('Chão',1)
            assert db.get(Stock,stock_id).quantidade==placed-1
        else:
            put(db,operator,target,revision=1)
            assert receiving.remaining(db,target)==0
        assert db.scalar(select(Carga.codigo))=='ENTRADA-FICT'
        assert db.scalar(select(Receipt.code))=='ENTRADA-FICT'


def test_shared_rack_identity_replaced_in_place_and_proven_decrease_releases(restricted_web):
    _, owner, engine, _, users, _ = restricted_web
    admin, operator=users['admin'][0],users['operador'][0]
    from test_shared_locations import activate
    activate(owner,admin,'A101')
    with Session(engine) as db:
        receipt,(line,)=receive(db,admin,(('ORIGINAL','L1','1'),))
        first=put(db,operator,line,'A101')
        ident=change(db,admin,receipt,line,stock_id=first)
        correction=db.get(ReceiptCorrection,ident)
        target=db.get(ReceiptLine,correction.target_line_id)
        position=physical_locations.common_state(db,'A101')
        assert position['state']=='occupied' and position['stock_id']!=first
        assert db.get(Stock,first).quantidade==0
        assert db.get(Stock,position['stock_id']).local=='A101'
        with Session(engine,info={'ddn_context':3}) as other:
            status=physical_locations.physical_statuses(other)['A101']
            assert status['state']=='occupied' and status['stock_id'] is None
        with pytest.raises(receiving.ReceivingError,match='fisicamente vazia'):
            change(db,admin,receipt,target,stock_id=position['stock_id'],kind='decrease',revision=1)
        change(db,admin,receipt,target,stock_id=position['stock_id'],kind='decrease',revision=1,rack_empty=True)
        assert physical_locations.common_state(db,'A101')['state']=='free'
        assert revisions.effective_quantity(db,target)==0


def test_quantity_split_types_and_stale_arrumacao(restricted_web):
    _, _, engine, _, users, _ = restricted_web
    admin, operator=users['admin'][0],users['operador'][0]
    with Session(engine) as db:
        receipt,(normal,stacked)=receive(db,admin,(('ART','L','2',False),('ART','L','1',True)))
        stale=receiving.review_putaway(db,operator,token_hex(16),normal.id,'Chão',1)
        change(db,admin,receipt,normal,kind='decrease')
        with pytest.raises(receiving.ReceivingError,match='corrigida'):
            receiving.confirm_putaway(db,operator,stale)
        with pytest.raises(receiving.ReceivingError,match='corrigida'):
            put(db,operator,normal)
        put(db,operator,normal,revision=1)
        put(db,operator,stacked,stacked=True,revision=1)
        change(db,admin,receipt,stacked,kind='increase',revision=1)
        assert [receiving.remaining(db,line) for line in (normal,stacked)]==[0,1]
        assert [revisions.effective_quantity(db,line) for line in (normal,stacked)]==[1,2]
        assert normal.quantidade==2 and stacked.quantidade==1
        assert db.scalars(select(Stock.stacked).order_by(Stock.stacked)).all()==[False,True]


def pending_order(db, admin, ref, article, *, lot='', when=date(2027,3,4)):
    row = (lot,'2','','0',article if not lot else '')
    ident = commercial.save_preparation(db,admin,token_hex(16),ref,'Cliente fictício','normal',[row],loading_date=when,review=True)
    confirm_reviewed_preparation(db,admin,ident)
    return ident


@pytest.mark.parametrize("warehouse", ["ddn_0031"], indirect=True)
def test_pending_priority_and_manual_conflicts(restricted_web):
    _, owner, engine, _, users, _ = restricted_web
    admin=users['admin'][0]
    from test_dispatching import add_stock
    add_stock(owner,'BASE-EXACTA',qty=0,artigo='ART',lote='LOTE')
    with Session(engine) as db:
        late=pending_order(db,admin,'TARDIA','ART',when=date(2027,4,10))
        early=pending_order(db,admin,'PRÓXIMA','ART',when=date(2027,4,9))
        first,(line,)=receive(db,admin,(('ART','MATERIAL','1'),))
        assert commercial.allocations(db,first)[0][3].id==early
        tied=pending_order(db,admin,'EMPATE','ART',when=date(2027,4,9))
        # Reproduce an order confirmed by the historical commercial workflow.
        from unittest.mock import patch
        with patch('iberbag.iberbag_loading.available', return_value=False):
            historical=pending_order(db,admin,'SEM-DATA','ART',when=None)
        specific=pending_order(db,admin,'ESPECÍFICA','ART',lot='LOTE',when=date(2027,4,7))
        receipt=receiving.save_receipt(db,admin,token_hex(16),'CONFLITO','2026-03-04',[('ART','LOTE','1')])
        line=db.scalar(select(ReceiptLine).where(ReceiptLine.receipt_id==receipt))
        options=commercial.incoming_plan(db,receipt)[0]['choices']
        assert {o['id'] for o in options}=={late,early,tied,historical,specific}
        assert next(o for o in options if o['id']==historical)['date'] is None
        assert next(o for o in options if o['id']==specific)['lot']=='LOTE'
        for choices in (None,{line.id:999999}):
            with pytest.raises(receiving.ReceivingError,match='selecionar'):
                confirm_reviewed_receipt(db,admin,receipt,1,choices)
            assert db.get(Receipt,receipt).status=='draft'
            assert not commercial.allocations(db,receipt)
        confirm_reviewed_receipt(db,admin,receipt,1,{line.id:tied})
        assert commercial.allocations(db,receipt)[0][3].id==tied
        assert commercial.allocations(db,first)[0][3].id==early


def test_correction_respects_allocations_and_can_match_only_new_balance(restricted_web):
    _, _, engine, _, users, _ = restricted_web
    admin=users['admin'][0]
    with Session(engine) as db:
        first=pending_order(db,admin,'ORIGINAL','ORIGINAL')
        order=pending_order(db,admin,'CORRIGIDO','CORRIGIDO')
        receipt,(line,)=receive(db,admin)
        original_pdf=db.get(ReceiptDocument,receipt).pdf
        assert receiving.remaining(db,line)==1
        ident=change(db,admin,receipt,line)
        target=db.get(ReceiptLine,db.get(ReceiptCorrection,ident).target_line_id)
        assert receiving.remaining(db,line)==receiving.remaining(db,target)==0
        assert [(a.quantidade,o.id) for a,_,_,o,*_ in commercial.allocations(db,receipt)]==[(2,first),(1,order)]
        occurrence=change(db,admin,receipt,line,kind='decrease',revision=1)
        assert db.get(ReceiptCorrection,occurrence).kind=='occurrence'
        assert revisions.version(db,receipt)==1
        assert db.scalar(select(Stock.id)) is None
        assert db.get(ReceiptDocument,receipt).pdf==original_pdf


@pytest.mark.parametrize("warehouse", ["ddn_0031"], indirect=True)
def test_reservation_and_expedition_protected(restricted_web):
    _, _, engine, _, users, _ = restricted_web
    admin=users['admin'][0]
    with Session(engine) as db:
        receipt,(line,)=receive(db,admin,(('ORIGINAL','L1','1'),))
        stock=put(db,admin,line)
        reserve=dispatching.save_order(db,admin,token_hex(16),'Reserva fictícia',[('ORIGINAL','L1','1')])
        dispatching.review_order(db,admin,reserve,1)
        with pytest.raises(receiving.ReceivingError,match='reserva'):
            change(db,admin,receipt,line,stock_id=stock)
        dispatching.cancel_order(db,admin,reserve,'Reserva fictícia sem recolha',True)
        order=dispatching.save_preparation(db,admin,token_hex(16),'Expedição fictícia',[('L1','1')])
        dispatching.review_preparation(db,admin,order,1)
        confirm_reviewed_preparation(db,admin,order)
        inventorying.close_preparation(db,admin,order,'Recolha comprovada fictícia')
        ident=change(db,admin,receipt,line,stock_id=stock)
        assert db.get(ReceiptCorrection,ident).kind=='occurrence'
        assert db.get(Stock,stock).quantidade==0
        assert db.scalar(select(ReceiptCorrectionDocument.id)) is None
        assert revisions.version(db,receipt)==0
        assert db.scalar(select(Audit.id).where(Audit.action=='OCORRENCIA_ENTRADA'))


def test_permissions_revocation_tampering_and_physical_arrangement(restricted_web):
    app, owner, engine, _, users, tokens = restricted_web
    admin, operator=users['admin'][0],users['operador'][0]
    with Session(engine) as db:
        receipt,(line,)=receive(db,admin)
        for action,args in ((receiving.save_receipt,(token_hex(16),'NEGADA','2026-03-04',[('F','F','1')])),
                           (receiving.confirm_receipt,(receipt,1)),(dispatching.save_order,(token_hex(16),'Negado',[('F','F','1')])),
                           (dispatching.review_order,(1,1)),(dispatching.confirm_preparation,(1,)),
                           (inventorying.approve_inventory,(1,'Sem autorização'))):
            with pytest.raises(receiving.ReceivingError) as forbidden:
                action(db,operator,*args)
            assert forbidden.value.status==403
        with pytest.raises(receiving.ReceivingError) as forbidden:
            change(db,operator,receipt,line)
        assert forbidden.value.status==403
        assert put(db,operator,line)
        line_id=line.id
    forms={'/receipts/review':{},f'/receipts/{receipt}/confirm':{'version':'1'},'/dispatches/save':{},
           '/dispatches/1/review':{},'/dispatches/1/confirm':{},f'/receipts/{receipt}/correction':{}}
    with TestClient(app,follow_redirects=False) as client:
        token,csrf=tokens['operador']; client.cookies.set('wms_session',token)
        for path,fields in forms.items():
            response=client.post(path,data=dict(fields,csrf=csrf,context_id='1'))
            assert response.status_code==403,path
        assert client.get('/receipts/new').status_code==403
        assert client.get('/dispatches/new').status_code==403
        token,csrf=tokens['admin']; client.cookies.set('wms_session',token)
        fields=dict(csrf=csrf,context_id='1',action='preview',line_id=str(line_id),revision='0',kind='increase',quantity='1',
                    request_key=token_hex(16),reason='Fictício',evidence='Fictício')
        assert client.post(f'/receipts/{receipt}/correction',data=dict(fields,context_id='3')).status_code==409
        assert client.post(f'/receipts/{receipt}/correction',data=dict(fields,csrf='adulterado')).status_code==403
        assert 'Confirmar correção' in client.post(f'/receipts/{receipt}/correction',data=fields).text
        with owner.begin() as conn:
            conn.execute(text('DELETE FROM sessions WHERE user_id=:id'),{'id':admin})
        assert client.post(f'/receipts/{receipt}/correction',data=dict(fields,action='apply')).status_code==403
    with Session(engine) as db:
        assert db.scalar(select(ReceiptCorrection.id)) is None


@pytest.mark.parametrize('stage',['pdf','persistence'])
def test_correction_pdf_failure_rolls_back_everything(restricted_web, monkeypatch,stage):
    _, _, engine, _, users, _ = restricted_web
    admin=users['admin'][0]
    def fail(*args):
        raise RuntimeError('Falha fictícia do documento')
    with Session(engine) as db:
        receipt,(line,)=receive(db,admin)
        stock=put(db,admin,line)
        original=db.get(ReceiptDocument,receipt).pdf
        before=inventorying.clock(db,'Chão')
        if stage=='pdf':
            monkeypatch.setattr(revisions,'render_revision',fail)
        else:
            @event.listens_for(db,'before_flush')
            def fail_document(session,*args):
                if any(isinstance(row,ReceiptCorrectionDocument) for row in session.new):
                    fail()
        with pytest.raises(RuntimeError,match='Falha fictícia'):
            change(db,admin,receipt,line,stock_id=stock)
        assert revisions.version(db,receipt)==0
        assert db.get(Stock,stock).quantidade==1 and db.scalar(select(Stock.id).where(Stock.lote=='L2')) is None
        assert db.scalar(select(ReceiptCorrection.id)) is None
        assert db.scalar(select(ReceiptCorrectionDocument.id)) is None
        assert db.get(ReceiptDocument,receipt).pdf==original
        assert inventorying.clock(db,'Chão')==before


def test_revisions_compete_inside_stock_lock_and_retry_once(warehouse):
    engine,users=warehouse
    admin=users['admin'][0]
    with Session(engine) as db:
        receipt,(line,)=receive(db,admin)
        ident=line.id
    barrier=Barrier(2)
    keys=[token_hex(16),token_hex(16)]
    def attempt(index):
        with Session(engine) as db:
            barrier.wait(timeout=10)
            try:
                return change(db,admin,receipt,db.get(ReceiptLine,ident),key=keys[index],lot=f'NOVO-{index}')
            except receiving.ReceivingError as error:
                assert 'revisão da entrada mudou' in str(error)
                return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(attempt,range(2)))
    assert results.count(None)==1
    winner=next(i for i,row in enumerate(results) if row is not None)
    with Session(engine) as db:
        line=db.get(ReceiptLine,ident)
        assert change(db,admin,receipt,line,key=keys[winner],lot=f'NOVO-{winner}')==results[winner]
        assert receiving.remaining(db,line)==2
        assert revisions.version(db,receipt)==1
        with pytest.raises(receiving.ReceivingError,match='utilizado'):
            change(db,admin,receipt,line,key=keys[winner],lot='DIFERENTE')


def test_upgrade_preserves_old_receipt_and_encrypted_restore_reconciles_revision(pg_databases,tmp_path):
    from alembic import command
    from iberbag import backup, transfer
    from iberbag.migrations import config, REVISION
    from iberbag.database import User, seed_warehouse_layout
    from iberbag.security import set_password
    from iberbag.schema_upgrade import apply_upgrade
    from test_transfer import docker_client
    from conftest import BACKUP_PASSWORD

    engine=pg_databases(restricted=True)
    with engine.begin() as conn:
        cfg=config(); cfg.attributes['connection']=conn; command.upgrade(cfg,'ddn_0027')
    with Session(engine) as db:
        seed_warehouse_layout(db)
        user=User(username='admin-ficticio',display_name='Fictício',role='admin',active=True)
        set_password(user,token_hex(24));db.add(user);db.commit();admin=user.id
        receipt,(line,)=receive(db,admin)
        original=db.get(ReceiptDocument,receipt).pdf
        line_id=line.id
    pre=tmp_path/'pre'
    backup.backup(engine,pre,runner=docker_client,passphrase=BACKUP_PASSWORD)
    old_target=pg_databases(restricted=True)
    assert backup.restore(old_target,pre,runner=docker_client,passphrase=BACKUP_PASSWORD)['status']=='reconciled'
    assert apply_upgrade(engine,pre)['revision']==REVISION=='ddn_0033'
    with Session(engine) as db:
        assert db.get(ReceiptDocument,receipt).pdf==original
        assert revisions.version(db,receipt)==0
        change(db,admin,receipt,db.get(ReceiptLine,line_id))
        pdf=db.scalar(select(ReceiptCorrectionDocument.pdf))
    after=tmp_path/'after'
    before=backup.backup(engine,after,runner=docker_client,passphrase=BACKUP_PASSWORD)
    restored=pg_databases(restricted=True)
    assert backup.restore(restored,after,runner=docker_client,passphrase=BACKUP_PASSWORD)['status']=='reconciled'
    with restored.connect() as conn:
        assert transfer.inventory(transfer.read_data(conn))==before['inventory']
    with Session(restored) as db:
        assert db.get(ReceiptDocument,receipt).pdf==original
        assert db.scalar(select(ReceiptCorrectionDocument.pdf))==pdf


def test_lot_and_p0_inventory_rules_survive_correction(restricted_web):
    _, owner, engine, _, users, _ = restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    from test_dispatching import add_stock
    from test_etapa6 import approve, count, inventory, submit
    add_stock(owner,'BASE-OUTRA',artigo='B',lote='OCUPADO')
    with Session(engine) as db:
        receipt,(line,)=receive(db,admin)
        for lot in ('L1','OCUPADO'):
            with pytest.raises(receiving.ReceivingError,match='lote'):
                change(db,admin,receipt,line,lot=lot)
        applied=change(db,admin,receipt,line)
        target=db.get(ReceiptLine,db.get(ReceiptCorrection,applied).target_line_id)
        target_id=target.id
    ident, places=inventory(engine,operator)
    count(engine,operator,places['Chão'],[('B','OCUPADO','BASE-OUTRA','1'),('CORRIGIDO','L2','ENTRADA-FICT','1')])
    submit(engine,operator,ident)
    with pytest.raises(receiving.ReceivingError,match='ENTRADA-FICT.*por arrumar'):
        approve(engine,admin,ident)
    with Session(engine,info={'ddn_context':2}) as other:
        with pytest.raises(receiving.ReceivingError) as forbidden:
            revisions.correct(other,admin,receipt,target_id,1,token_hex(16),'decrease',1,'Fictício','Fictício')
        assert forbidden.value.status==403
        assert other.get(ReceiptCorrection,applied) is None
    with Session(engine) as db:
        assert db.get(PhysicalInventory,ident).status=='submitted'
        assert db.scalar(select(Stock.id).where(Stock.lote=='L2')) is None


def test_pwa_queue_preserves_contract_and_rejects_stale_receipt_version(warehouse):
    from iberbag.pwa_commands import execute
    from test_pwa_commands import action
    engine,users=warehouse
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(engine) as db:
        receipt,(line,)=receive(db,admin)
        old_version=db.get(Receipt,receipt).version
        stale=action(operator,1,'ib.putaway',line.id,old_version,dict(local='Chão',quantity=1))
        ident=change(db,admin,receipt,line)
        target=db.get(ReceiptCorrection,ident).target_line_id
        with pytest.raises(receiving.ReceivingError,match='Entrada alterada'):
            execute(db,operator,stale)
        current=action(operator,1,'ib.putaway',target,old_version+1,dict(local='Chão',quantity=1))
        result=execute(db,operator,current)
        assert result==execute(db,operator,current)
        assert db.scalar(select(Stock.quantidade).where(Stock.lote=='L2'))==1
        assert receiving.remaining(db,line)==2


def test_document_and_correction_are_immutable_to_runtime(restricted_web):
    from sqlalchemy.exc import DBAPIError
    _, _, engine, _, users, _ = restricted_web
    admin=users['admin'][0]
    with Session(engine) as db:
        receipt,(line,)=receive(db,admin)
        change(db,admin,receipt,line)
    for query in ('UPDATE receipt_corrections SET quantity=1','DELETE FROM receipt_corrections',
                  'TRUNCATE receipt_correction_documents','UPDATE receipt_correction_documents SET pdf=pdf'):
        with engine.begin() as conn, pytest.raises(DBAPIError):
            conn.execute(text(query))


def test_unequivocal_article_correction_can_keep_same_lot(warehouse):
    engine,users=warehouse
    admin=users['admin'][0]
    from iberbag.lots import resolve
    with Session(engine) as db:
        receipt,(line,)=receive(db,admin,(('ERRO','MESMO-LOTE','1'),))
        ident=change(db,admin,receipt,line,lot='MESMO-LOTE')
        assert resolve(db,'MESMO-LOTE')=='CORRIGIDO'
        assert line.artigo=='ERRO' and line.quantidade==1
        assert revisions.effective_quantity(db,line)==0
        target=db.get(ReceiptLine,db.get(ReceiptCorrection,ident).target_line_id)
        assert (target.artigo,target.lote,receiving.remaining(db,target))==('CORRIGIDO','MESMO-LOTE',1)


def test_exact_and_article_only_lines_in_one_order_require_line_choice(warehouse):
    from test_dispatching import add_stock
    engine,users=warehouse
    admin=users['admin'][0]
    add_stock(engine,'SEM-SALDO',qty=0,artigo='ART',lote='LOTE')
    with Session(engine) as db:
        order=commercial.save_preparation(db,admin,token_hex(16),'DUPLA','Cliente fictício','normal',
            [('LOTE','1','','0',''),('','1','','0','ART')],loading_date=date(2027,3,10),review=True)
        confirm_reviewed_preparation(db,admin,order)
        receipt=receiving.save_receipt(db,admin,token_hex(16),'CONFLITO','2026-03-04',[('ART','LOTE','1')])
        line=db.scalar(select(ReceiptLine).where(ReceiptLine.receipt_id==receipt))
        options=commercial.incoming_plan(db,receipt)[0]['choices']
        assert len(options)==2 and {choice['id'] for choice in options}=={order}
        with pytest.raises(receiving.ReceivingError,match='linha explicitamente'):
            confirm_reviewed_receipt(db,admin,receipt,1,{line.id:order})
        exact=next(choice for choice in options if choice['lot']=='LOTE')
        confirm_reviewed_receipt(db,admin,receipt,1,{line.id:[(order,exact['line_id'])]})
        assert commercial.allocations(db,receipt)[0][2].id==exact['line_id']


def test_office_http_revision_pdf_and_operator_arrangement(restricted_web):
    app, _, engine, _, users, tokens=restricted_web
    admin=users['admin'][0]
    with Session(engine) as db:
        receipt,(line,)=receive(db,admin)
        line_id=line.id
        original=db.get(ReceiptDocument,receipt).pdf
    path=f'/receipts/{receipt}'
    with TestClient(app,follow_redirects=False) as client:
        token,csrf=tokens['admin']
        client.cookies.set('wms_session',token)
        fields=dict(csrf=csrf,context_id='1',revision='0',line_id=str(line_id),kind='identity',quantity='1',
                    request_key=token_hex(16),reason='Prova fictícia',evidence='Etiqueta fictícia',article='NOVO',lot='NOVO-L')
        preview=client.post(path+'/correction',data=dict(fields,action='preview'))
        assert preview.status_code==200 and 'Confirmar correção' in preview.text
        applied=client.post(path+'/correction',data=dict(fields,action='apply'))
        assert applied.status_code==303
        assert client.post(path+'/correction',data=dict(fields,action='apply')).headers['location']==applied.headers['location']
        assert client.get(path+'/document.pdf').content==original
        revised=client.get(path+'/correction/1/document.pdf')
        assert revised.status_code==200 and revised.content!=original
        assert 'Consultar original arquivado (histórico)' in client.get(path).text

        token,csrf=tokens['operador']
        client.cookies.set('wms_session',token)
        assert client.get(path+'/correction/1/document.pdf').content==revised.content
        assert 'NOVO-L' in client.get('/putaway').text
        with Session(engine) as db:
            target=db.scalar(select(ReceiptLine.id).where(ReceiptLine.artigo=='NOVO'))
        arrangement=dict(csrf=csrf,context_id='1',request_key=token_hex(16),line_id=str(target),local='Chão',quantidade='1')
        assert client.post('/putaway/review',data=dict(arrangement,revision='0')).status_code==409
        draft=client.post('/putaway/review',data=dict(arrangement,revision='1'))
        assert draft.status_code==303
        assert client.post(draft.headers['location']+'/confirm',data=dict(csrf=csrf,context_id='1')).status_code==303
    with Session(engine) as db:
        row=db.scalar(select(Stock).where(Stock.lote=='NOVO-L'))
        assert row.quantidade==1 and row.local=='Chão'
