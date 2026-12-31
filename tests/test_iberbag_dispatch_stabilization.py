"""Directed stabilisation tests with a restricted PostgreSQL runtime."""
from datetime import datetime
from secrets import token_hex

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from iberbag import dispatching, dispatch_numbering, iberbag_loading as loading, inventorying, physical_locations, receiving
from iberbag.database import DispatchOrder, IberbagPickCollection, Stock
from test_etapa6 import approve, count, inventory, submit
from test_iberbag_dispatch_phase_two import confirm, draft
from test_receipt_corrections import put, receive
from test_receiving import warehouse
from test_security_regressions import restricted_web
from test_shared_locations import activate
from test_transfer import pg_databases


def staged_pallet(db, admin, operator, *, local='A101'):
    _,(line,)=receive(db,admin,[('ART','L1','1')])
    stock=put(db,operator,line,local)
    order=draft(db,admin,[('L1','1','')])
    confirm(db,admin,order)
    return stock,order,dispatching.picks(db,order)[0].id


def test_collected_material_cannot_return_to_free_stock_through_floor_inventory(restricted_web):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        stock,order,pick=staged_pallet(db,admin,operator)
        loading.collect_pick(db,operator,order,pick,'Palete recolhida')
        assert physical_locations.common_state(db,'A101')['state']=='free'
    ident, places=inventory(runtime,operator)
    count(runtime,operator,places['Chão'],[('ART','L1','ENTRADA-FICT','1')])
    submit(runtime,operator,ident)
    with pytest.raises(receiving.ReceivingError,match='comprometid'):
        approve(runtime,admin,ident)


def test_legacy_office_draft_without_metadata_cannot_confirm(restricted_web):
    from test_dispatching import add_stock
    _,owner,runtime,_,users,_=restricted_web
    admin=users['admin'][0]
    stock=add_stock(owner,'BASE',qty=1,artigo='ART',lote='L1')
    with Session(runtime) as db:
        ident=dispatching.save_preparation(db,admin,token_hex(16),'HISTÓRICA',[('L1','1')])
        dispatching.review_preparation(db,admin,ident,1)
        with pytest.raises(receiving.ReceivingError,match='data de carregamento'):
            dispatching.confirm_preparation(db,admin,ident)
        assert db.get(Stock,stock).quantidade==1


def test_historical_equivalent_number_is_skipped(restricted_web,monkeypatch):
    _,owner,runtime,_,users,_=restricted_web
    admin=users['admin'][0]
    monkeypatch.setattr(dispatching,'now_utc',lambda:datetime(2031,3,4,12))
    with Session(runtime) as db:
        dispatch_numbering.initialize(db,admin,2031,49,'Valor sintético')
        legacy=dispatching.save_order(db,admin,token_hex(16),'31-049',[('ART','L1','1')])
        dispatching.cancel_order(db,admin,legacy,'Referência histórica anulada')
        new=draft(db,admin,[('','1','','0','ART')])
        confirm(db,admin,new)
        assert db.get(DispatchOrder,new).reference=='31/050'
        assert db.get(DispatchOrder,legacy).reference=='31-049'


def test_resolved_incident_does_not_consume_new_divergence_capacity(restricted_web):
    _,_,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(runtime) as db:
        _,order,pick_id=staged_pallet(db,admin,operator,local='Chão')
        incident=inventorying.report_shortage(db,operator,token_hex(16),pick_id,1,'Lote por confirmar')
        loading.verify_pick_incident(db,admin,order,incident,inventorying.clock(db,'Chão'),
            ('ART','L1','ENTRADA-FICT','Chão',False,1),'Guia e etiqueta conferidas')
        key=token_hex(16)
        reopened=inventorying.report_shortage(db,operator,key,pick_id,1,'Nova divergência')
        assert reopened!=incident
        assert inventorying.report_shortage(db,operator,key,pick_id,1,'Nova divergência')==reopened


def test_runtime_cannot_record_shared_collection_without_physical_release(restricted_web):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        _,_,pick=staged_pallet(db,admin,operator)
    from iberbag.database import now_utc
    with pytest.raises(DBAPIError),runtime.begin() as conn:
        conn.execute(IberbagPickCollection.__table__.insert().values(
            context_id=1,pick_id=pick,actor_id=operator,reason='Prova fictícia',created_at=now_utc()))
    with Session(runtime) as db:
        assert db.scalar(select(IberbagPickCollection.id)) is None
        assert physical_locations.common_state(db,'A101')['state']=='awaiting_collection'


def test_reopened_collecting_order_rejects_restock_and_keeps_original_completion(restricted_web):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from iberbag.database import PhysicalInventory

    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        stock,order,pick=staged_pallet(db,admin,operator)
        loading.collect_pick(db,operator,order,pick,'Etiqueta conferida')
        first=loading.loading_action(db,operator,order,loading.state(db,order).id,token_hex(16),
                                     'loaded','Camião pronto',physical=True)
        version=loading.loading_action(db,admin,order,first,token_hex(16),'reopened','Camião ainda presente',physical=True)
        _,(other_line,)=receive(db,admin,[('ART','L1','1')],code='INDEPENDENTE')
        independent=put(db,operator,other_line)
    ident, places=inventory(runtime,operator)
    count(runtime,operator,places['Chão'],[('ART','L1','ENTRADA-FICT','1'),('ART','L1','INDEPENDENTE','1')])
    submit(runtime,operator,ident)

    barrier=Barrier(2)
    def restock():
        barrier.wait(timeout=10)
        with pytest.raises(receiving.ReceivingError,match='comprometid'):
            approve(runtime,admin,ident)
    def reload():
        barrier.wait(timeout=10)
        with Session(runtime) as db:
            return loading.loading_action(db,operator,order,version,token_hex(16),'loaded','Reconferido',physical=True)
    with ThreadPoolExecutor(2) as pool:
        a,b=pool.submit(restock),pool.submit(reload)
        a.result(timeout=20)
        assert b.result(timeout=20)
    with Session(runtime) as db:
        assert db.get(PhysicalInventory,ident).status=='submitted'
        assert db.get(Stock,stock).quantidade==0 and db.get(Stock,independent).quantidade==1
        new=draft(db,admin,[('L1','1','')])
        assert [p.stock_id for p in dispatching.picks(db,new)]==[independent]
        confirm(db,admin,new)
        assert db.get(Stock,independent).quantidade==0 and db.get(Stock,stock).quantidade==0
        loading.loading_action(db,admin,order,loading.state(db,order).id,token_hex(16),'reopened','Camião presente',physical=True)
        key=token_hex(16)
        incident=inventorying.report_shortage(db,operator,key,pick,1,'Lote por reconferir')
        assert inventorying.report_shortage(db,operator,key,pick,1,'Lote por reconferir')==incident
        with pytest.raises(receiving.ReceivingError,match='bloqueada'):
            loading.loading_action(db,operator,order,loading.state(db,order).id,token_hex(16),'loaded','Tentativa',physical=True)


def test_runtime_cannot_post_generic_inventory_credit_for_committed_group(restricted_web):
    from iberbag.database import StockAdjustment, now_utc

    _,_,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(runtime) as db:
        stock,order,pick=staged_pallet(db,admin,operator,local='Chão')
        loading.collect_pick(db,operator,order,pick,'Etiqueta conferida')
    ident,_=inventory(runtime,operator)
    with pytest.raises(DBAPIError,match='Commercially committed'),runtime.begin() as conn:
        conn.execute(Stock.__table__.update().where(Stock.id==stock).values(quantidade=1))
        conn.execute(StockAdjustment.__table__.insert().values(
            context_id=1,inventory_id=ident,stock_id=stock,artigo='ART',lote='L1',carga='ENTRADA-FICT',
            local='Chão',stacked=False,before=0,after=1,delta=1,reason='Ajuste fictício',actor='admin',created_at=now_utc()))
    with Session(runtime) as db:
        assert db.get(Stock,stock).quantidade==0


def test_legacy_recovery_keeps_reference_and_requires_review_for_confirmation(restricted_web):
    from iberbag import commercial
    from iberbag.database import DispatchDocument
    from test_dispatching import add_stock
    from datetime import date

    _,owner,runtime,_,users,_=restricted_web
    admin=users['admin'][0]
    stock=add_stock(owner,'BASE',qty=1,artigo='ART',lote='L1')
    with Session(runtime) as db:
        key=token_hex(16)
        ident=dispatching.save_preparation(db,admin,key,'REFERÊNCIA LEGADA',[('L1','1')])
        commercial.save_preparation(db,admin,key,None,'Cliente fictício','normal',[('L1','1','')],ident,1,
                                     loading_date=date(2027,3,4),review=True)
        order=db.get(DispatchOrder,ident)
        assert order.created_by==admin and order.reference=='REFERÊNCIA LEGADA'
        with pytest.raises(receiving.ReceivingError,match='pré-visualização'):
            dispatching.confirm_preparation(db,admin,ident)
        confirm(db,admin,ident)
        original=db.get(DispatchDocument,ident).pdf
        assert dispatching.confirm_preparation(db,admin,ident)==ident
        assert db.get(DispatchDocument,ident).pdf==original and db.get(Stock,stock).quantidade==0
        from iberbag.database import IberbagDispatchNumber
        ref=db.scalar(select(IberbagDispatchNumber).where(IberbagDispatchNumber.order_id==ident))
        assert ref.customer_reference=='REFERÊNCIA LEGADA'


def test_equivalent_history_and_external_reference_under_concurrent_issue(restricted_web,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from iberbag import commercial
    from iberbag.database import IberbagDispatchNumber
    from datetime import date

    _,_,runtime,_,users,_=restricted_web
    admin=users['admin'][0]
    monkeypatch.setattr(dispatching,'now_utc',lambda:datetime(2031,3,4,12))
    with Session(runtime) as db:
        dispatch_numbering.initialize(db,admin,2031,49,'Valor sintético')
        legacy=dispatching.save_order(db,admin,token_hex(16),'31-049',[('ART','L1','1')])
        dispatching.cancel_order(db,admin,legacy,'Referência histórica anulada')
        a=commercial.save_preparation(db,admin,token_hex(16),'31-050','Cliente','normal',
            [('','1','','0','ART')],loading_date=date(2031,3,4),review=True)
        b=draft(db,admin,[('','1','','0','ART')])
    barrier=Barrier(2)
    def issue(order):
        barrier.wait(timeout=10)
        with Session(runtime) as db:
            return confirm(db,admin,order)
    with ThreadPoolExecutor(2) as pool:
        assert set(pool.map(issue,[a,b]))=={a,b}
    with Session(runtime) as db:
        assert set(db.scalars(select(DispatchOrder.reference).where(DispatchOrder.id.in_([a,b]))))=={'31/050','31/051'}
        assert db.scalar(select(IberbagDispatchNumber.customer_reference).where(
            IberbagDispatchNumber.order_id==a))=='31-050'
        assert db.get(DispatchOrder,legacy).reference=='31-049'
        late=dispatching.save_order(db,admin,token_hex(16),'31-050',[('ART','L1','1')])
        with pytest.raises(receiving.ReceivingError,match='Conflito'):
            dispatching.cancel_order(db,admin,late,'Tentativa de reutilizar referência oficial')
        assert db.get(DispatchOrder,late).status=='draft'


def test_shared_collection_survives_encrypted_restore_and_requires_release_in_snapshot(restricted_web,pg_databases,tmp_path):
    from conftest import BACKUP_PASSWORD
    from iberbag import backup, transfer
    from test_transfer import docker_client

    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        stock,order,pick=staged_pallet(db,admin,operator)
        collected=loading.collect_pick(db,operator,order,pick,'Etiqueta conferida')
        assert loading.collect_pick(db,operator,order,pick,'Etiqueta conferida')==collected
    folder=tmp_path/'recolha'
    archive=backup.backup(owner,folder,runner=docker_client,passphrase=BACKUP_PASSWORD)
    target=pg_databases(restricted=True)
    assert backup.restore(target,folder,runner=docker_client,passphrase=BACKUP_PASSWORD)['status']=='reconciled'
    with target.connect() as conn:
        data=transfer.read_data(conn)
        assert transfer.inventory(data)==archive['inventory']
        data['physical_location_events']=[
            event for event in data['physical_location_events'] if event['kind']!='dispatch_release'
        ]
        with pytest.raises(ValueError,match='libertação correspondente'):
            loading.validate_snapshot(data,strict=True)
    with Session(target) as db:
        assert physical_locations.common_state(db,'A101')['state']=='free'
        assert db.get(Stock,stock).quantidade==0


def test_pending_search_keeps_external_and_official_references(restricted_web):
    from datetime import date
    from fastapi.testclient import TestClient
    from iberbag import commercial

    app,_,runtime,_,users,tokens=restricted_web
    admin=users['admin'][0]
    with Session(runtime) as db:
        ident=commercial.save_preparation(db,admin,token_hex(16),'ENC-PESQUISA','CLIENTE-FICTÍCIO','normal',
             [('','1','','0','ART')],loading_date=date(2027,4,5),review=True)
        confirm(db,admin,ident)
        reference=db.get(DispatchOrder,ident).reference
    with TestClient(app) as client:
        client.cookies.set('wms_session',tokens['admin'][0])
        for term in ('ENC-PESQUISA',reference):
            response=client.get('/pending',params={'reference':term})
            assert response.status_code==200
            assert 'CLIENTE-FICTÍCIO' in response.text and 'ENC-PESQUISA' in response.text and reference in response.text
        assert 'CLIENTE-FICTÍCIO' not in client.get('/pending',params={'reference':'SEM-RESULTADO'}).text


@pytest.mark.parametrize("warehouse", ["ddn_0031"], indirect=True)
def test_verified_upgrade_rejects_legacy_collection_without_release(restricted_web,pg_databases,tmp_path):
    from conftest import BACKUP_PASSWORD
    from iberbag import backup
    from iberbag.database import now_utc
    from iberbag.schema_upgrade import apply_upgrade, revision
    from test_transfer import docker_client

    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        stock,_,pick=staged_pallet(db,admin,operator)
    with runtime.begin() as conn:
        conn.execute(IberbagPickCollection.__table__.insert().values(
            context_id=1,pick_id=pick,actor_id=operator,reason='Livros antigos inconsistentes',created_at=now_utc()))
    folder=tmp_path/'antes'
    backup.backup(owner,folder,runner=docker_client,passphrase=BACKUP_PASSWORD)
    target=pg_databases(restricted=True)
    assert backup.restore(target,folder,runner=docker_client,passphrase=BACKUP_PASSWORD)['status']=='reconciled'
    with pytest.raises(ValueError,match='libertação correspondente'):
        apply_upgrade(owner,folder)
    with owner.connect() as conn:
        assert revision(conn)=='ddn_0031'
    with Session(owner) as db:
        assert db.get(Stock,stock).quantidade==0
        assert physical_locations.common_state(db,'A101')['state']=='awaiting_collection'


def test_collected_pending_allocation_remains_committed_on_head(restricted_web):
    from iberbag import commercial, iberbag_allocations
    from iberbag.database import User

    _,_,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(runtime) as db:
        order=draft(db,admin,[('','2','','0','ART')])
        confirm(db,admin,order)
        receipt,(line,)=receive(db,admin,[('ART','L1','3')])
        allocation=commercial.allocations(db,receipt)[0][0]
        data=dict(kind='collect',source='Chão',source_pending=allocation.pending_id,
                  quantity=allocation.quantidade,reason='Recolha do pendente conferida')
        _,_,digest=iberbag_allocations.review(db,db.get(User,admin),allocation.id,data)
        commercial.record_collection(db,admin,allocation.id,data['reason'],key=token_hex(16),data=data,digest=digest)
        stock=put(db,operator,line)
    ident, places=inventory(runtime,operator)
    count(runtime,operator,places['Chão'],[('ART','L1','ENTRADA-FICT','2')])
    submit(runtime,operator,ident)
    with pytest.raises(receiving.ReceivingError,match='comprometid'):
        approve(runtime,admin,ident)
    with Session(runtime) as db:
        assert db.get(Stock,stock).quantidade==1
        assert commercial.allocations(db,receipt)[0][0].quantidade==2
