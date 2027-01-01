"""PostgreSQL restricted-role checks for physical and commercial assignments."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import re
from secrets import token_hex
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from iberbag import (backup, commercial, dispatching, iberbag_allocations as assignments,
                     iberbag_discount_proofs as proofs, iberbag_loading as loading, inventorying,
                     physical_locations, receipt_corrections, receiving, transfer, transferring)
from iberbag.database import (CustomerPending, DispatchLine, IberbagAllocationEvent, Receipt,
                              ReceiptCorrection, ReceiptLine, Stock, StockIncident, User)
from iberbag.privileges import grant_runtime, validate_runtime
from iberbag.schema_upgrade import apply_upgrade
from conftest import BACKUP_PASSWORD
from test_etapa6 import approve, count, inventory, submit
from test_iberbag_commercial_history import legacy_dispatch
from test_iberbag_dispatch_phase_two import confirm, draft
from test_iberbag_dispatch_stabilization import staged_pallet
from test_receipt_corrections import change, receive
from test_receiving import warehouse
from test_security_regressions import restricted_web
from test_shared_locations import activate, hold, logistics_fixture, receive as receive_shared
from test_transfer import docker_client, pg_databases


def pending(db, administrator, quantity=1, *, article='ART', lot='', stacked=False, day=4):
    order = draft(db,administrator,[(lot,str(quantity),'','1' if stacked else '0',article if not lot else '')],when=date(2027,3,day))
    confirm(db,administrator,order)
    return db.scalar(select(CustomerPending.id).join(DispatchLine).where(DispatchLine.order_id==order))


def allocated(db, administrator, units=1, *, stacked=False, load='ATRIBUÍDA'):
    receipt, (line,) = receive(db,administrator,[('ART','L1',str(units),'1' if stacked else '0')],code=load)
    allocation = commercial.allocations(db,receipt)[0][0]
    return allocation.id,receipt,line


def data(kind, pending_id, *, source='Chão', destination='', units=1, load='ATRIBUÍDA', stacked=False, **extra):
    return dict(kind=kind, source=source, source_pending=pending_id, destination=destination,
                quantity=units, article='ART', lot='L1', load=load, stacked=stacked,
                position=destination if kind=='locate' else source, observed_quantity=units,
                reference='Guia fictícia e contagem identificada no cais', reason='Conferência física fictícia', **extra)


def review(db, actor, root, values):
    return assignments.review(db,db.get(User,actor),root,values)[2]


def execute(db, actor, root, values):
    return assignments.confirm(db,actor,root,token_hex(16),values,review(db,actor,root,values))


def reconciled(engine, target_factory, path):
    archive = backup.backup(engine,path,runner=docker_client,passphrase=BACKUP_PASSWORD)
    target = target_factory(restricted=True)
    restored = backup.restore(target,path,runner=docker_client,passphrase=BACKUP_PASSWORD)
    assert restored['inventory']==archive['inventory']
    return target


def test_assigned_rack_is_exclusive_across_owners_and_release_is_available_once(restricted_web,pg_databases,tmp_path):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    activate(owner,admin,'A102')
    activate(owner,admin,'A103')
    logistics_fixture(owner)
    other = receive_shared(owner,admin,3)
    held=receive_shared(owner,admin,3)
    hold(runtime,operator,held,3,'A103')
    with Session(runtime) as db:
        customer=pending(db,admin,2)
        root,_,_=allocated(db,admin,2)
        assert assignments.positions(db,root)==[dict(pending_id=customer,local='Chão',units=2)]
        assert dispatching.availability(db,'ART','L1')['total']==0
        execute(db,operator,root,data('move',customer,destination='A101'))
        with pytest.raises(receiving.ReceivingError,match='Conflito nos dados'):
            execute(db,operator,root,data('move',customer,source='A101',destination='A103'))
        assert physical_locations.common_state(db,'A101')['source_id']==root
        assert physical_locations.common_state(db,'A103')['context_id']==3
        execute(db,operator,root,data('move',customer,source='A101',destination='A102'))
        assert physical_locations.common_state(db,'A101')['state']=='free'
        assert physical_locations.common_state(db,'A102')['source_kind']=='iberbag_allocation'
        with pytest.raises(receiving.ReceivingError,match='insuficiente'):
            transferring.review_transfer(db,operator,token_hex(16),9999,'A101',1)
    with pytest.raises(receiving.ReceivingError,match='ocupada'):
        hold(runtime,operator,other,3,'A102')
    inv,scopes=inventory(runtime,operator)
    count(runtime,operator,scopes['Chão'],[('ART','L1','ATRIBUÍDA','1')])
    submit(runtime,operator,inv)
    with pytest.raises(receiving.ReceivingError,match='stock livre'):
        approve(runtime,admin,inv)
    with Session(runtime) as db:
        assert commercial.satisfied(db,customer)==2
        values=data('release',customer,source='A102')
        digest=review(db,admin,root,values)
        key=token_hex(16)
        release=assignments.confirm(db,admin,root,key,values,digest)
        assert assignments.confirm(db,admin,root,key,values,digest)==release
        assert physical_locations.common_state(db,'A102')['state']=='occupied'
        assert dispatching.availability(db,'ART','L1')['total']==1
        assert commercial.satisfied(db,customer)==1
        new=draft(db,admin,[('L1','1','')])
        assert [p.local for p in dispatching.picks(db,new)]==['A102']
        # The reopened balance can receive another delivery without reusing the old pallet.
        last,_,_=allocated(db,admin,1,load='ENTRADA-SEGUINTE')
        assert last!=root and commercial.satisfied(db,customer)==2
    path=tmp_path/'ocupacao'
    target=reconciled(owner,pg_databases,path)
    with target.connect() as conn:
        snapshot=transfer.read_data(conn)
        snapshot['physical_location_events']=[e for e in snapshot['physical_location_events'] if e['kind']!='allocation_stock']
        with pytest.raises(ValueError,match='Histórico de atribuição'):
            assignments.validate_snapshot(snapshot)
    malformed=pg_databases(restricted=True)

    def restore_without_credit_link(*args,**kwargs):
        docker_client(*args,**kwargs)
        with malformed.begin() as conn:
            conn.exec_driver_sql('ALTER TABLE iberbag_allocation_events DISABLE TRIGGER iberbag_allocation_immutable')
            conn.execute(IberbagAllocationEvent.__table__.update().where(
                IberbagAllocationEvent.kind=='release').values(credited_stock_id=None))
            conn.exec_driver_sql('ALTER TABLE iberbag_allocation_events ENABLE TRIGGER iberbag_allocation_immutable')

    with pytest.raises(ValueError,match='Histórico de atribuição'):
        backup.restore(malformed,path,runner=restore_without_credit_link,passphrase=BACKUP_PASSWORD)


def test_partial_reassignment_review_concurrency_and_held_cancellation(restricted_web):
    app,owner,runtime,_,users,tokens=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(runtime) as db:
        source=pending(db,admin,2)
        root,_,_=allocated(db,admin,2)
        target=pending(db,admin,2)
        incompatible=pending(db,admin,2,article='OUTRO')
        with pytest.raises(receiving.ReceivingError,match='incompatível'):
            review(db,admin,root,data('reassign',source,target_pending=incompatible))
        values=data('reassign',source,target_pending=target)
        digest=review(db,admin,root,values)
        with pytest.raises(receiving.ReceivingError,match='escritório'):
            assignments.confirm(db,operator,root,token_hex(16),values,digest)
    gate=Barrier(2)

    def decide():
        gate.wait(timeout=10)
        with Session(runtime) as db:
            try:
                assignments.confirm(db,admin,root,token_hex(16),values,digest)
                return True
            except receiving.ReceivingError as error:
                assert 'mudou desde a revisão' in str(error)
                return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _:decide(),range(2)))==[False,True]
    with Session(runtime) as db:
        assert commercial.satisfied(db,source)==1 and commercial.satisfied(db,target)==1
        execute(db,admin,root,data('hold',source))
        assert commercial.satisfied(db,source)==0
        assert dict(pending_id=None,local='Chão',units=1) in assignments.positions(db,root)
        assert dispatching.availability(db,'ART','L1')['total']==0
        execute(db,admin,root,data('release',None))
        assert dispatching.availability(db,'ART','L1')['total']==1
        assert commercial.satisfied(db,target)==1
    with pytest.raises(DBAPIError,match='permission denied'),runtime.begin() as conn:
        conn.execute(IberbagAllocationEvent.__table__.delete())
    with TestClient(app) as client:
        client.cookies.set('wms_session',tokens['operador'][0])
        path=f'/pending/allocations/{root}'
        assert client.get(path).status_code==200
        form={k:str(v) for k,v in values.items() if v is not None}
        form.update(context_id='1',csrf='inválido')
        assert client.post(path+'/confirm',data=form).status_code==403
        form['csrf']=tokens['operador'][1]
        assert client.post(path+'/review',data=form).status_code==403
        physical=dict(kind='collect',source='Chão',source_pending=target,quantity=1,
                      reason='Recolha pessoalmente conferida',context_id=1,csrf=tokens['operador'][1])
        preview=client.post(path+'/review',data=physical)
        assert preview.status_code==200 and 'Confirmar decisão revista' in preview.text
        for field in ('digest','request_key'):
            physical[field]=re.search(rf'name="{field}" value="([a-f0-9]+)"',preview.text).group(1)
        assert client.post(path+'/confirm',data=physical,follow_redirects=False).status_code==303


def test_overlaid_groups_and_occurrences_require_current_specific_proof(restricted_web,pg_databases,tmp_path):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        customer=pending(db,admin,stacked=True)
        root,receipt,line=allocated(db,admin,stacked=True)
        with pytest.raises(receiving.ReceivingError):
            execute(db,operator,root,data('move',customer,destination='A101',stacked=True))
        occurrence=change(db,admin,receipt,line)
        assert db.get(ReceiptCorrection,occurrence).kind=='occurrence'
        resolving=data('resolve',customer,stacked=True,occurrence_id=occurrence)
        short=dict(resolving,observed_quantity=2)
        with pytest.raises(receiving.ReceivingError,match='prova física'):
            review(db,admin,root,short)
        digest=review(db,admin,root,resolving)
        inventorying.touch_location(db,'Chão')
        db.commit()
        with pytest.raises(receiving.ReceivingError,match='mudou desde a revisão'):
            assignments.confirm(db,admin,root,token_hex(16),resolving,digest)
        execute(db,admin,root,resolving)
        assert not assignments.description(db,root)['occurrences']
        execute(db,admin,root,data('collect',customer,stacked=True))
        assert not assignments.positions(db,root)
        assert commercial.satisfied(db,customer)==1
        assert db.scalar(select(Stock.id)) is None
    reconciled(owner,pg_databases,tmp_path/'prova')


@pytest.mark.parametrize('warehouse',['ddn_0033'],indirect=True)
def test_legacy_allocation_migrates_without_fake_movements(restricted_web,pg_databases,tmp_path):
    _,owner,runtime,role,users,_=restricted_web
    admin=users['admin'][0]
    with Session(runtime) as db:
        origin=pending(db,admin)
        root,_,_=allocated(db,admin)
        first=pending(db,admin,day=5)
        pending(db,admin,day=6)
        ambiguous,_,_=allocated(db,admin,2,load='CARGA-AMBÍGUA')
    folder=tmp_path/'antes'
    reconciled(owner,pg_databases,folder)
    assert apply_upgrade(owner,folder)['revision']=='ddn_0036'
    with owner.begin() as conn:
        grant_runtime(conn,role,True)
    with runtime.connect() as conn:
        validate_runtime(conn)
    with Session(runtime) as db:
        assert assignments.positions(db,root)==[dict(pending_id=origin,local='',units=1)]
        assert not assignments.description(db,root)['history']
        with pytest.raises(receiving.ReceivingError,match='Conflito nos dados'):
            execute(db,admin,ambiguous,data('locate',first,load='CARGA-AMBÍGUA',source='',destination='Chão'))
        execute(db,admin,root,data('locate',origin,source='',destination='Chão'))
        assert assignments.positions(db,root)==[dict(pending_id=origin,local='Chão',units=1)]
    reconciled(owner,pg_databases,tmp_path/'depois')


@pytest.mark.parametrize('warehouse',['ddn_0031'],indirect=True)
def test_discounted_legacy_commercial_proof_preserves_commitment(restricted_web,pg_databases,tmp_path):
    _,owner,runtime,role,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(runtime) as db:
        stock,order=legacy_dispatch(db,admin,operator,local='Chão')
        pick=dispatching.picks(db,order)[0].id
        case=inventorying.report_shortage(db,operator,token_hex(16),pick,1,'Etiqueta por confirmar')
        inventorying.resolve_incident(db,admin,case,'Nota administrativa histórica')
        historical_resolution=db.get(StockIncident,case).resolved_at
    folder=tmp_path/'legada'
    reconciled(owner,pg_databases,folder)
    assert apply_upgrade(owner,folder)['revision']=='ddn_0036'
    with owner.begin() as conn:
        grant_runtime(conn,role,True)
    with Session(runtime) as db:
        assert loading.state(db,order) is None
        with pytest.raises(receiving.ReceivingError,match='prova específica'):
            inventorying.resolve_incident(db,admin,case,'Nota genérica')
        with pytest.raises(receiving.ReceivingError,match='divergências'):
            inventorying.close_preparation(db,admin,order,'A nota antiga não prova a recolha')
        values=data('resolve',None,load='LEGADA')
        reason,evidence=proofs.values(values)
        _,_,digest=proofs.reviewed(db,db.get(User,admin),'incident',case,reason,evidence)
        inventorying.touch_location(db,'Chão')
        db.commit()
        with pytest.raises(receiving.ReceivingError,match='desatualizada'):
            proofs.confirm(db,admin,'incident',case,token_hex(16),values,digest)
        _,_,digest=proofs.reviewed(db,db.get(User,admin),'incident',case,reason,evidence)
        key=token_hex(16)
        proved=proofs.confirm(db,admin,'incident',case,key,values,digest)
        assert proofs.confirm(db,admin,'incident',case,key,values,digest)==proved
        incident=db.get(StockIncident,case)
        assert incident.status=='resolved' and db.get(Stock,stock).quantidade==0
        assert incident.resolution=='Nota administrativa histórica' and incident.resolved_at==historical_resolution
        line=db.scalar(select(ReceiptLine).join(Receipt).where(Receipt.code=='LEGADA'))
        occurrence=change(db,admin,line.receipt_id,line,stock_id=stock)
        assert db.get(ReceiptCorrection,occurrence).kind=='occurrence'
        _,_,digest=proofs.reviewed(db,db.get(User,admin),'receipt',occurrence,reason,evidence)
        proofs.confirm(db,admin,'receipt',occurrence,token_hex(16),values,digest)
        receipt_case=ReceiptCorrection.__table__.c
        assert db.scalar(receipt_corrections.open_occurrences(db).where(receipt_case.id==occurrence)) is None
        new=inventorying.report_shortage(db,operator,token_hex(16),pick,1,'Nova divergência')
        assert new!=case and db.get(StockIncident,new).status=='open'
        with pytest.raises(receiving.ReceivingError,match='divergências'):
            inventorying.close_preparation(db,admin,order,'Conferência fictícia')
    reconciled(owner,pg_databases,tmp_path/'descontada')


def test_reverse_rack_constraint_rejects_sql_without_matching_collection(restricted_web):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        stock,order,_=staged_pallet(db,admin,operator)
        assert loading.state(db,order).kind=='confirmed'
    # Isolate the deferred constraint in a disposable database. The regular physical guard
    # is independently exercised by the existing application-path tests.
    with owner.begin() as conn:
        conn.exec_driver_sql('ALTER TABLE physical_location_events DISABLE TRIGGER physical_event_apply')
    try:
        with pytest.raises(DBAPIError,match='matching collection in the same transaction'),runtime.begin() as conn:
            conn.execute(text("""INSERT INTO physical_location_events
                (context_id,physical_id,kind,ref_id,stock_id,actor_id,reason,created_at)
                SELECT 1,id,'dispatch_release',:order,:stock,:actor,'Recolha sintética',timezone('UTC',clock_timestamp())
                FROM physical_locations WHERE label='A101'"""),dict(order=order,stock=stock,actor=operator))
    finally:
        with owner.begin() as conn:
            conn.exec_driver_sql('ALTER TABLE physical_location_events ENABLE TRIGGER physical_event_apply')
    with Session(runtime) as db:
        assert physical_locations.common_state(db,'A101')['state']=='awaiting_collection'
