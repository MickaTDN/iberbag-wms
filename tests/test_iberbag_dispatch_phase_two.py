"""Directed phase-two tests on PostgreSQL with the restricted runtime role."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from secrets import token_hex
from threading import Barrier

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from iberbag import commercial, dispatching, iberbag_loading as loading, inventorying, physical_locations, receiving
from iberbag.database import (CustomerPending, DispatchDocument, DispatchOrder, IberbagLoadingEvent,
                              IberbagPendingDecision, IberbagPickCollection, Stock)
from test_receipt_corrections import put, receive
from test_receiving import warehouse
from test_security_regressions import restricted_web
from test_shared_locations import activate
from test_transfer import pg_databases


def draft(db, actor, rows, when=date(2027,3,4)):
    return commercial.save_preparation(db,actor,token_hex(16),'GUIA FICTÍCIA','Cliente fictício','normal',
                                       rows,loading_date=when,review=True)


def confirm(db, actor, ident):
    digest=dispatching.preparation_digest(db,db.get(DispatchOrder,ident))
    return dispatching.confirm_preparation(db,actor,ident,preview_digest=digest)


def test_commercial_date_required_and_confirmation_rejects_stale_review(restricted_web):
    _, _, runtime, _, users, _ = restricted_web
    admin=users['admin'][0]
    with Session(runtime) as db:
        with pytest.raises(receiving.ReceivingError, match='data de carregamento'):
            draft(db,admin,[('','2','','0','ART')],when=None)
        ident=draft(db,admin,[('','2','','0','ART')])
        old=dispatching.preparation_digest(db,db.get(DispatchOrder,ident))
        dispatching.review_preparation(db,admin,ident,1)
        for digest in (None,'',old):
            with pytest.raises(receiving.ReceivingError,match='pré-visualização'):
                dispatching.confirm_preparation(db,admin,ident,preview_digest=digest)
            assert db.get(DispatchOrder,ident).status=='draft'
            assert db.get(DispatchDocument,ident) is None
        assert confirm(db,admin,ident)==ident
        assert dispatching.confirm_preparation(db,admin,ident)==ident
        assert len(db.scalars(select(IberbagLoadingEvent)).all())==1
        assert len(db.scalars(select(CustomerPending)).all())==1


def test_pending_date_changes_priority_and_cancellation_preserves_prior_allocation(restricted_web):
    _, _, runtime, _, users, _ = restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(runtime) as db:
        first=draft(db,admin,[('','3','','0','ART')],when=date(2027,4,8))
        second=draft(db,admin,[('','3','','0','ART')],when=date(2027,4,9))
        confirm(db,admin,first)
        confirm(db,admin,second)
        before,_=receive(db,admin,[('ART','L1','1')],code='ANTES')
        first_allocation=commercial.allocations(db,before)[0][0]
        first_pending=first_allocation.pending_id
        change_key=token_hex(16)
        with pytest.raises(receiving.ReceivingError) as forbidden:
            loading.decide_pending(db,operator,first_pending,0,change_key,'date','Nova data',date(2027,4,10))
        assert forbidden.value.status==403
        revision=loading.decide_pending(db,admin,first_pending,0,change_key,'date','Nova data',date(2027,4,10))
        assert loading.decide_pending(db,admin,first_pending,0,change_key,'date','Nova data',date(2027,4,10))==revision
        after,_=receive(db,admin,[('ART','L2','4')],code='DEPOIS')
        assert [row[3].id for row in commercial.allocations(db,after)]==[second,first]
        loading.decide_pending(db,admin,first_pending,revision,token_hex(16),'cancel','Cancelar uma unidade por atribuir')
        last,(line,)=receive(db,admin,[('ART','L3','1')],code='ÚLTIMA')
        assert not commercial.allocations(db,last)
        assert commercial.satisfied(db,first_pending)==2 and receiving.remaining(db,line)==1
        assert commercial.allocations(db,before)[0][0].id==first_allocation.id
    with pytest.raises(DBAPIError),runtime.begin() as conn:
        conn.execute(IberbagPendingDecision.__table__.delete())


def test_independent_collection_keeps_divergent_shared_position_blocked(restricted_web):
    _, owner, runtime, _, users, _=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    activate(owner,admin,'A102')
    with Session(runtime) as db:
        _,(line,)=receive(db,admin,[('ART','L1','2')])
        put(db,operator,line,'A101')
        put(db,operator,line,'A102')
        order=draft(db,admin,[('L1','2','')])
        confirm(db,admin,order)
        bad,good=dispatching.picks(db,order)
        inventorying.report_shortage(db,operator,token_hex(16),bad.id,1,'Identidade divergente')
        with pytest.raises(receiving.ReceivingError,match='bloqueada'):
            loading.collect_pick(db,operator,order,bad.id,'Etiqueta conferida')
        assert loading.collect_pick(db,operator,order,good.id,'Etiqueta conferida')
        assert physical_locations.common_state(db,bad.local)['state']=='awaiting_collection'
        assert physical_locations.common_state(db,good.local)['state']=='free'
        with Session(runtime,info={'ddn_context':3}) as other:
            visible=physical_locations.physical_statuses(other)[bad.local]
            assert visible['state']=='awaiting_collection' and visible['stock_id'] is None
        with pytest.raises(receiving.ReceivingError,match='todos os grupos'):
            loading.loading_action(db,operator,order,loading.state(db,order).id,token_hex(16),
                                   'loaded','Camião pronto',physical=True)
        assert all(stock.quantidade==0 for stock in db.scalars(select(Stock)))


def test_loading_concurrent_retry_reopening_and_encrypted_restore(restricted_web,pg_databases,tmp_path):
    from conftest import BACKUP_PASSWORD
    from iberbag import backup, transfer
    from test_transfer import docker_client

    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(runtime) as db:
        _,(line,)=receive(db,admin,[('ART','L1','1')])
        stock=put(db,operator,line)
        order=draft(db,admin,[('L1','1','')])
        confirm(db,admin,order)
        doc=db.get(DispatchDocument,order).pdf
        pick=dispatching.picks(db,order)[0].id
        initial=loading.state(db,order).id
    barrier=Barrier(2)
    def collect(_):
        barrier.wait(timeout=10)
        with Session(runtime) as db:
            return loading.collect_pick(db,operator,order,pick,'Palete recolhida com etiqueta confirmada')
    with ThreadPoolExecutor(2) as pool:
        first,retry=pool.map(collect,range(2))
    assert first==retry
    with Session(runtime) as db:
        key=token_hex(16)
        loaded=loading.loading_action(db,operator,order,initial,key,'loaded','Camião pronto',physical=True)
        assert loading.loading_action(db,operator,order,initial,key,'loaded','Camião pronto',physical=True)==loaded
        with pytest.raises(receiving.ReceivingError) as denied:
            loading.loading_action(db,operator,order,loaded,token_hex(16),'reopened','Ainda no cais',physical=True)
        assert denied.value.status==403
        with pytest.raises(receiving.ReceivingError,match='física explícita'):
            loading.loading_action(db,admin,order,loaded,token_hex(16),'reopened','Partida não verificada')
        reopened=loading.loading_action(db,admin,order,loaded,token_hex(16),'reopened','Camião e palete conferidos no cais',physical=True)
        loading.loading_action(db,operator,order,reopened,token_hex(16),'loaded','Camião pronto',physical=True)
        assert db.get(Stock,stock).quantidade==0 and db.get(DispatchDocument,order).pdf==doc
    with pytest.raises(DBAPIError),runtime.begin() as conn:
        conn.execute(IberbagPickCollection.__table__.delete())
    folder=tmp_path/'backup'
    saved=backup.backup(owner,folder,runner=docker_client,passphrase=BACKUP_PASSWORD)
    target=pg_databases(restricted=True)
    assert backup.restore(target,folder,runner=docker_client,passphrase=BACKUP_PASSWORD)['status']=='reconciled'
    with target.connect() as conn:
        assert transfer.inventory(transfer.read_data(conn))==saved['inventory']
    with Session(target) as db:
        assert loading.state(db,order).kind=='loaded'
        assert db.get(DispatchDocument,order).pdf==doc


def test_commercial_proof_rechecks_location_clock_and_identity(restricted_web):
    _, _, runtime, _, users, _=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(runtime) as db:
        _,(line,)=receive(db,admin,[('ART','L1','1')])
        put(db,operator,line)
        order=draft(db,admin,[('L1','1','')])
        confirm(db,admin,order)
        pick=dispatching.picks(db,order)[0]
        incident=inventorying.report_shortage(db,operator,token_hex(16),pick.id,1,'Lote por conferir')
        stale=inventorying.clock(db,pick.local)
        _,(other,)=receive(db,admin,[('OUTRO','L2','1')],code='OUTRA')
        put(db,operator,other)
        observed=('ART','L1',pick.carga,pick.local,False,1)
        with pytest.raises(receiving.ReceivingError,match='mudou'):
            loading.verify_pick_incident(db,admin,order,incident,stale,observed,'Etiqueta conferida')
        with pytest.raises(receiving.ReceivingError,match='identidade'):
            loading.verify_pick_incident(db,admin,order,incident,inventorying.clock(db,pick.local),
                                         ('ART','ERRADO',pick.carga,pick.local,False,1),'Etiqueta conferida')
        with pytest.raises(receiving.ReceivingError,match='prova específica'):
            inventorying.resolve_incident(db,admin,incident,'Nota sem conferência')
        clock=inventorying.clock(db,pick.local)
        proof=loading.verify_pick_incident(db,admin,order,incident,clock,observed,'Etiqueta e guia conferidas')
        assert loading.verify_pick_incident(db,admin,order,incident,clock,observed,'Etiqueta e guia conferidas')==proof
        assert loading.collect_pick(db,operator,order,pick.id,'Identidade conferida')


def test_numbering_requires_seed_and_rolls_back_with_pdf(restricted_web,monkeypatch):
    from datetime import datetime
    from iberbag import commercial_pdf, dispatch_numbering
    from iberbag.database import IberbagDispatchNumber

    _, _, runtime, _, users, _=restricted_web
    admin=users['admin'][0]
    monkeypatch.setattr(dispatching,'now_utc',lambda:datetime(2031,3,4,12))
    with Session(runtime) as db:
        order=draft(db,admin,[('','1','','0','ART')])
        with pytest.raises(receiving.ReceivingError,match='Inicializar a sequência'):
            confirm(db,admin,order)
        dispatch_numbering.initialize(db,admin,2031,49,'Valor inicial do cenário sintético')
        def fail(*args):
            raise RuntimeError('Falha fictícia de PDF')
        with monkeypatch.context() as patch:
            patch.setattr(commercial_pdf,'render_preparation',fail)
            with pytest.raises(RuntimeError,match='Falha fictícia'):
                confirm(db,admin,order)
        assert not db.scalars(select(IberbagDispatchNumber)).all()
        assert db.get(DispatchOrder,order).reference=='GUIA FICTÍCIA'
        confirm(db,admin,order)
        number=db.scalar(select(IberbagDispatchNumber))
        assert (number.reference,number.customer_reference)==('31/049','GUIA FICTÍCIA')
        assert db.get(DispatchOrder,order).reference=='31/049'


def test_mercadona_excel_revises_same_draft_then_archives_single_document(restricted_web):
    from io import BytesIO
    import re
    from fastapi.testclient import TestClient
    from openpyxl import Workbook
    from pypdf import PdfReader

    app, _, runtime, _, users, tokens=restricted_web
    admin=users['admin'][0]
    with Session(runtime) as db:
        receive(db,admin,[('ART','L1','1')])
        commercial.save_destination(db,admin,'DESTINO B',1)
        commercial.save_destination(db,admin,'DESTINO A',2)
        key=token_hex(16)
        order=commercial.save_preparation(db,admin,key,'MERCADONA FICTÍCIA','Mercadona','mercadona',
             [('L1','1','DESTINO A')],loading_date=date(2027,4,5),review=True)
    file=BytesIO()
    workbook=Workbook()
    workbook.active.append(['Destino','Lote','N.º de paletes'])
    workbook.active.append(['DESTINO A','L1',2])
    workbook.active.append(['DESTINO B','L1',3])
    workbook.save(file)
    with TestClient(app) as client:
        token,csrf=tokens['admin']
        client.cookies.set('wms_session',token)
        path=f'/dispatches/{order}'
        fields={'csrf':csrf,'context_id':1,'version':1,'order_id':order,'request_key':key}
        preview=client.post(path+'/mercadona/review-excel',data={k:v for k,v in fields.items() if k!='order_id'},
                            files={'excel':('teste.xlsx',file.getvalue())})
        assert preview.status_code==200 and 'Diferenças no Excel' in preview.text
        with Session(runtime) as db:
            assert len(dispatching.lines(db,order))==1 and db.get(DispatchOrder,order).version==1
        updated=client.post('/dispatches/save',data=dict(fields,channel='mercadona',customer='Mercadona',loading_date='2027-04-05',
            action='review',lote_0='L1',quantidade_0='2',destination_0='DESTINO A',lote_1='L1',quantidade_1='3',
            destination_1='DESTINO B'))
        assert updated.status_code==200
        digest=re.search(r'name="preview_digest" value="([a-f0-9]+)"',updated.text).group(1)
        assert client.post(path+'/confirm',data={'csrf':csrf,'context_id':1,'preview_digest':digest},
                           follow_redirects=False).status_code==303
        pdf=client.get(path+'/document.pdf')
        report=' '.join(page.extract_text() for page in PdfReader(BytesIO(pdf.content)).pages)
        assert report.index('DESTINO B')<report.index('DESTINO A')
        assert 'S/ Stock' in report and 'Total pedido: 5' in report
    with Session(runtime) as db:
        assert len(db.scalars(select(DispatchOrder)).all())==1


def test_uncollected_dispatch_can_only_be_compensated_with_physical_inventory(restricted_web):
    from fastapi.testclient import TestClient
    from iberbag.database import PreparationCompensation
    from test_etapa6 import approve, count, inventory, submit

    app,owner,runtime,_,users,tokens=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        _,(line,)=receive(db,admin,[('ART','L1','1')])
        stock=put(db,operator,line,'A101')
        order=draft(db,admin,[('L1','1','')])
        confirm(db,admin,order)
        source_pdf=db.get(DispatchDocument,order).pdf
        with pytest.raises(receiving.ReceivingError,match='compensação'):
            dispatching.cancel_order(db,admin,order,'Prova insuficiente')
        assert db.get(Stock,stock).quantidade==0
        assert physical_locations.common_state(db,'A101')['state']=='awaiting_collection'
    checked,scopes=inventory(runtime,operator,locations=('A101',))
    count(runtime,operator,scopes['A101'],[('ART','L1','ENTRADA-FICT','1')])
    submit(runtime,operator,checked)
    approve(runtime,admin,checked,order)
    approve(runtime,admin,checked,order)
    with Session(runtime) as db:
        assert db.get(Stock,stock).quantidade==1
        assert db.get(PreparationCompensation,order).inventory_id==checked
        assert db.get(DispatchDocument,order).pdf==source_pdf
        assert physical_locations.common_state(db,'A101')['state']=='occupied'
        pick=dispatching.picks(db,order)[0]
        with pytest.raises(receiving.ReceivingError,match='não aceita novas recolhas'):
            loading.collect_pick(db,operator,order,pick.id,'A palete ficou no armazém')
    with TestClient(app) as client:
        client.cookies.set('wms_session',tokens['admin'][0])
        page=client.get(f'/dispatches/{order}')
        assert page.status_code==200 and 'Preparação compensada' in page.text
        assert 'Registar recolha' not in page.text and 'Comunicar falta após impressão' not in page.text
