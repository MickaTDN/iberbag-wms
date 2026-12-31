"""Full commercial flows with a restricted PostgreSQL runtime and synthetic stock."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from secrets import token_hex
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from iberbag import (backup, commercial, dispatching, iberbag_allocations as assignments, iberbag_loading as loading,
                     inventorying, physical_locations, receiving, transfer)
from iberbag.database import (DispatchDocument, IberbagAllocationEvent, IberbagPendingDecision, PendingAllocation,
                              PhysicalInventory, PreparationCompensation, ReceiptDocument, Stock, StockAdjustment,
                              now_utc)
from iberbag.privileges import grant_runtime, validate_runtime
from iberbag.schema_upgrade import apply_upgrade
from conftest import BACKUP_PASSWORD
from test_etapa6 import approve, count, inventory, submit
from test_iberbag_allocations import allocated, data, execute, pending, reconciled, review
from test_iberbag_dispatch_phase_two import confirm, draft
from test_receiving import warehouse
from test_security_regressions import restricted_web
from test_shared_locations import activate
from test_transfer import docker_client, pg_databases


@pytest.mark.parametrize('kind',['date','cancel'])
def test_reopened_pending_decision_survives_encrypted_backup(restricted_web,pg_databases,tmp_path,kind):
    _,owner,runtime,_,users,_=restricted_web
    admin=users['admin'][0]
    with Session(runtime) as db:
        origin=pending(db,admin,2)
        root,_,_=allocated(db,admin,2)
        assert commercial.satisfied(db,origin)==2
        if kind=='date':
            target=pending(db,admin)
            execute(db,admin,root,data('reassign',origin,target_pending=target))
        else:
            execute(db,admin,root,data('release',origin))
        assert commercial.satisfied(db,origin)==1
        when=date(2027,4,8) if kind=='date' else None
        decision=loading.decide_pending(db,admin,origin,0,token_hex(16),kind,'Saldo revisto',when)
        initial=db.get(PendingAllocation,root).created_at
    folder=tmp_path/'backup'
    target_db=reconciled(owner,pg_databases,folder)
    with Session(target_db) as db:
        assert commercial.satisfied(db,origin)==1
        result=loading.pending_decisions(db,[origin])[origin]
        assert (result.id,result.kind,result.loading_date)==(decision,kind,when)
        assert sum(p['units'] for p in assignments.positions(db,root))==(2 if kind=='date' else 1)
        assert dispatching.availability(db,'ART','L1')['total']==(0 if kind=='date' else 1)
        assert (0 if result.kind=='cancel' else 2-commercial.satisfied(db,origin))==(1 if kind=='date' else 0)
    if kind=='cancel':
        altered=pg_databases(restricted=True)

        def restore_out_of_order(*args,**kwargs):
            docker_client(*args,**kwargs)
            with altered.begin() as conn:
                # Fault injection in the isolated test destination after restoring the authenticated archive.
                conn.exec_driver_sql('ALTER TABLE iberbag_pending_decisions DISABLE TRIGGER iberbag_pending_decisions_immutable')
                conn.execute(IberbagPendingDecision.__table__.update().where(
                    IberbagPendingDecision.id==decision).values(created_at=initial))
                conn.exec_driver_sql('ALTER TABLE iberbag_pending_decisions ENABLE TRIGGER iberbag_pending_decisions_immutable')

        with pytest.raises(ValueError,match='Decisão do pendente'):
            backup.restore(altered,folder,runner=restore_out_of_order,passphrase=BACKUP_PASSWORD)


@pytest.mark.parametrize('warehouse',['ddn_0034','head'],indirect=True)
@pytest.mark.parametrize('change',['move','reassign'])
def test_old_collection_submission_requires_presented_review(restricted_web,change):
    app,owner,runtime,_,users,tokens=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        demand=pending(db,admin)
        root,receipt,_=allocated(db,admin)
        if change=='reassign':
            execute(db,operator,root,data('move',demand,destination='A101'))
        before=data('collect',demand,source='Chão' if change=='move' else 'A101')
        stale=review(db,admin,root,before)
        if change=='move':
            execute(db,operator,root,data('move',demand,destination='A101'))
            current=demand
        else:
            current=pending(db,admin)
            execute(db,admin,root,data('reassign',demand,source='A101',target_pending=current))
        after=data('collect',current,source='A101')
        digest=review(db,admin,root,after)
        archived=db.get(ReceiptDocument,receipt).pdf
    key=token_hex(16)
    with owner.connect() as conn:
        before_requests=transfer.inventory(transfer.read_data(conn))
    with TestClient(app) as client:
        client.cookies.set('wms_session',tokens['admin'][0])
        path=f'/pending/allocations/{root}'
        def post(route, values, evidence, *, request_key=key):
            submitted={**values,'csrf':tokens['admin'][1],'context_id':1,'request_key':request_key}
            if evidence is not None:
                submitted['digest']=evidence
            return client.post(path+'/'+route,data=submitted,follow_redirects=False)
        for route in ('collect','confirm'):
            for values,supplied in ((after,None),(after,''),(after,'inválido'),(before,stale),(after,stale)):
                assert post(route,values,supplied).status_code==409
        with Session(runtime) as db:
            for supplied in (None,'','inválido',stale):
                with pytest.raises(receiving.ReceivingError):
                    commercial.record_collection(db,admin,root,after['reason'],key=key,data=after,digest=supplied)
                with pytest.raises(receiving.ReceivingError):
                    assignments.confirm(db,admin,root,key,after,supplied)
        with owner.connect() as conn:
            assert transfer.inventory(transfer.read_data(conn))==before_requests
        with Session(runtime) as db:
            assert physical_locations.common_state(db,'A101')['source_id']==root
            assert assignments.positions(db,root)==[dict(pending_id=current,local='A101',units=1)]
        assert post('collect',after,digest).status_code==303
        assert post('confirm',after,digest).status_code==303
        assert post('collect',after,digest,request_key=token_hex(16)).status_code==409
        assert post('collect',{**after,'reason':'Outra prova'},digest).status_code==409
    with Session(runtime) as db:
        assert physical_locations.common_state(db,'A101')['state']=='free'
        assert assignments.positions(db,root)==[]
        assert db.get(ReceiptDocument,receipt).pdf==archived
        events=db.scalars(select(IberbagAllocationEvent).where(IberbagAllocationEvent.allocation_id==root,
                                                               IberbagAllocationEvent.kind=='collect')).all()
        assert len(events)==1 and events[0].reviewed_digest==digest
        assert commercial.satisfied(db,current)==1


@pytest.mark.parametrize('scenario',['full','partial','stacked'])
def test_released_pending_stock_can_be_compensated_after_another_dispatch(restricted_web,pg_databases,tmp_path,scenario):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    total=1 if scenario=='full' else 2
    paired=scenario=='stacked'
    with Session(runtime) as db:
        customer=pending(db,admin,total,stacked=paired)
        root,receipt,_=allocated(db,admin,total,stacked=paired)
        execute(db,admin,root,data('release',customer,stacked=paired))
        assert dispatching.availability(db,'ART','L1',stacked=paired)['total']==1
        order=draft(db,admin,[('L1','1','','1' if paired else '0')])
        pick,=dispatching.picks(db,order)
        stock=pick.stock_id
        confirm(db,admin,order)
        assert db.get(Stock,stock).quantidade==0
        signature=(order,'Chão','ART','L1','ATRIBUÍDA',paired)
        assert db.scalar(select(func.ddn_iberbag_released_compensation(*signature,1,stock)))
        assert not db.scalar(select(func.ddn_iberbag_released_compensation(*signature,2,stock)))
        original=db.get(DispatchDocument,order).pdf
        origin=db.get(ReceiptDocument,receipt).pdf

    def checked(units):
        proof,scopes=inventory(runtime,operator)
        count(runtime,operator,scopes['Chão'],[('ART','L1','ATRIBUÍDA',str(units),'1' if paired else '0')])
        submit(runtime,operator,proof)
        return proof

    excessive=checked(2)
    with pytest.raises(receiving.ReceivingError,match='restituição exata'):
        approve(runtime,admin,excessive,order)
    if scenario=='full':
        stamped=now_utc()
        reason='Conferência fictícia acima do desconto'
        with pytest.raises(DBAPIError,match='Commercially committed|complete physical reconciliation'),runtime.begin() as conn:
            conn.execute(Stock.__table__.update().where(Stock.id==stock).values(quantidade=2))
            conn.execute(StockAdjustment.__table__.insert().values(
                context_id=1,inventory_id=excessive,stock_id=stock,artigo='ART',lote='L1',carga='ATRIBUÍDA',
                local='Chão',stacked=False,before=0,after=2,delta=2,reason=reason,actor='admin',created_at=stamped))
            conn.execute(PhysicalInventory.__table__.update().where(PhysicalInventory.id==excessive).values(
                status='applied',applied_by='admin',applied_at=stamped,reason=reason))
            conn.execute(PreparationCompensation.__table__.insert().values(
                context_id=1,inventory_id=excessive,order_id=order,reason=reason,actor='admin',created_at=stamped))
        with Session(runtime) as db:
            assert db.get(Stock,stock).quantidade==0
            assert db.get(PhysicalInventory,excessive).status=='submitted'
            assert db.get(PreparationCompensation,order) is None
    first,second=checked(1),checked(1)
    gate=Barrier(2)

    def approve_once(proof):
        gate.wait(timeout=10)
        try:
            return approve(runtime,admin,proof,order)
        except receiving.ReceivingError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        applied=[result for result in pool.map(approve_once,(first,second)) if result]
    proof,=applied
    assert approve(runtime,admin,proof,order)==proof
    with Session(runtime) as db:
        assert db.get(Stock,stock).quantidade==1
        assert db.get(PreparationCompensation,order).inventory_id==proof
        assert db.get(DispatchDocument,order).pdf==original
        assert db.get(ReceiptDocument,receipt).pdf==origin
        assert commercial.satisfied(db,customer)==total-1
        assert len(db.scalars(select(StockAdjustment.id)).all())==1
        assert sum(p['units'] for p in assignments.positions(db,root))==total-1
    if total==2:
        generic=checked(2)
        with pytest.raises(receiving.ReceivingError,match='stock livre|comprometid|converter'):
            approve(runtime,admin,generic)
    reconciled(owner,pg_databases,tmp_path/'compensacao')


def test_quantity_and_position_clock_invalidate_collection_review(restricted_web):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(runtime) as db:
        customer=pending(db,admin,3)
        root,_,_=allocated(db,admin,2)
        full=data('collect',customer,units=2)
        stale_quantity=review(db,admin,root,full)
        single=data('collect',customer)
        execute(db,operator,root,single)
        stale_clock=review(db,admin,root,single)
        inventorying.touch_location(db,'Chão')
        db.commit()
        stale_decision=review(db,admin,root,single)
        loading.decide_pending(db,admin,customer,0,token_hex(16),'date','Data revista',date(2027,4,8))
    with owner.connect() as conn:
        preserved=transfer.inventory(transfer.read_data(conn))
    with Session(runtime) as db:
        for payload,digest in ((full,stale_quantity),(single,stale_clock),(single,stale_decision)):
            with pytest.raises(receiving.ReceivingError):
                commercial.record_collection(db,admin,root,payload['reason'],key=token_hex(16),data=payload,digest=digest)
    with owner.connect() as conn:
        assert transfer.inventory(transfer.read_data(conn))==preserved


@pytest.mark.parametrize('warehouse',['ddn_0034'],indirect=True)
def test_ddn34_upgrades_existing_release_and_fifo_discount_without_rewriting_history(restricted_web,pg_databases,tmp_path):
    _,owner,runtime,role,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        customer=pending(db,admin,2)
        root,_,_=allocated(db,admin,2)
        execute(db,operator,root,data('move',customer,destination='A101'))
        execute(db,admin,root,data('release',customer,source='A101'))
        decision=loading.decide_pending(db,admin,customer,0,token_hex(16),'date','Nova data',date(2027,4,8))
        order=draft(db,admin,[('L1','1','')])
        pick,=dispatching.picks(db,order)
        stock=pick.stock_id
        assert pick.local=='A101'
        confirm(db,admin,order)
    inv,scopes=inventory(runtime,operator,locations=('A101',))
    count(runtime,operator,scopes['A101'],[('ART','L1','ATRIBUÍDA','1')])
    submit(runtime,operator,inv)
    with pytest.raises(receiving.ReceivingError,match='stock livre|comprometid'):
        approve(runtime,admin,inv,order)
    folder=tmp_path/'antes'
    reconciled(owner,pg_databases,folder)
    assert apply_upgrade(owner,folder)==dict(status='upgraded',revision='ddn_0035',existing_data_changes='none')
    assert apply_upgrade(owner,folder)['status']=='already_current'
    with owner.begin() as conn:
        grant_runtime(conn,role,True)
    with runtime.connect() as conn:
        validate_runtime(conn)
    approve(runtime,admin,inv,order)
    with Session(runtime) as db:
        assert db.get(Stock,stock).quantidade==1
        assert physical_locations.common_state(db,'A101')['state']=='occupied'
        assert loading.pending_decisions(db,[customer])[customer].id==decision
        assert commercial.satisfied(db,customer)==1
        assert assignments.positions(db,root)==[dict(pending_id=customer,local='Chão',units=1)]
    reconciled(owner,pg_databases,tmp_path/'depois')
