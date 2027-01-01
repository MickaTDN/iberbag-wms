"""Fase 2C residuals reproduced with synthetic material and restricted runtime."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from secrets import token_hex
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from iberbag import backup, commercial, dispatching, iberbag_loading as loading, inventorying, physical_locations, receiving
from iberbag import iberbag_dispatch_revisions as revisions
from iberbag.database import CustomerPending, DispatchLine, IberbagAllocationEvent, PendingAllocation, Stock, User
from iberbag.privileges import grant_runtime, validate_runtime
from iberbag.schema_upgrade import apply_upgrade
from conftest import BACKUP_PASSWORD
from test_dispatching import add_stock
from test_etapa6 import approve, count, inventory, submit
from test_iberbag_allocations import data, execute, pending, reconciled, review
from test_iberbag_dispatch_phase_two import confirm, draft
from test_iberbag_dispatch_revisions import action, move
from test_iberbag_dispatch_stabilization import staged_pallet
from test_receipt_corrections import receive
from test_receiving import warehouse
from test_security_regressions import restricted_web
from test_shared_locations import activate, hold, logistics_fixture, receive as receive_shared
from test_transfer import docker_client, pg_databases


def new_partial(db, admin, operator, *, lot='L3'):
    order=draft(db,admin,[('L1','1',''),('L2','1','')])
    confirm(db,admin,order)
    groups={row['lot']:row for row in revisions.describe(db,order)['groups']}
    action(db,operator,order,'report',[move(groups['L1'],'report')])
    action(db,operator,order,'collect',[move(groups['L2'],'collect')])
    action(db,admin,order,'partial',[move(groups['L1'],'missing',outcome='pending',pending_lot=lot)],physical=True)
    return db.scalar(select(CustomerPending.id).where(CustomerPending.line_id==groups['L1']['line_id']))


def test_reassign_uses_revised_lot_in_encrypted_recovery(restricted_web,pg_databases,tmp_path):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    for lot in ('L1','L2','L3'):
        add_stock(owner,lot,artigo='ART',lote=lot)
    with Session(runtime) as db:
        source=pending(db,admin,lot='L3',quantity=3)
        receipt,_=receive(db,admin,[('ART','L3','2')],code='ORIGEM-L3')
        root=commercial.allocations(db,receipt)[0][0].id
        target=new_partial(db,admin,operator)
        incompatible=pending(db,admin,lot='L1')
        with pytest.raises(receiving.ReceivingError):
            review(db,admin,root,data('reassign',source,target_pending=incompatible,load='ORIGEM-L3')|{'lot':'L3'})
        with pytest.raises(receiving.ReceivingError):
            review(db,admin,root,data('reassign',source,target_pending=target,load='ORIGEM-L3',units=2)|{'lot':'L3'})
        event=execute(db,admin,root,data('reassign',source,target_pending=target,load='ORIGEM-L3')|{'lot':'L3'})
        assert commercial.satisfied(db,target)==1
    recovered=reconciled(owner,pg_databases,tmp_path/'backup')
    with Session(recovered) as db:
        assert commercial.satisfied(db,source)==commercial.satisfied(db,target)==1
        assert db.get(DispatchLine,db.get(CustomerPending,target).line_id).lote=='L1'
        assert commercial.revised_pending_lots(db,[target])=={target:'L3'}
    invalid=pg_databases(restricted=True)

    def tamper_destination(*args,**kwargs):
        docker_client(*args,**kwargs)
        with invalid.begin() as conn:
            conn.execute(text('ALTER TABLE iberbag_allocation_events DISABLE TRIGGER iberbag_allocation_immutable'))
            conn.execute(IberbagAllocationEvent.__table__.update().where(
                IberbagAllocationEvent.id==event).values(target_pending=incompatible))
            conn.execute(text('ALTER TABLE iberbag_allocation_events ENABLE TRIGGER iberbag_allocation_immutable'))

    with pytest.raises(ValueError,match='Histórico de atribuição Iberbag'):
        backup.restore(invalid,tmp_path/'backup',runner=tamper_destination,passphrase=BACKUP_PASSWORD)


def test_replace_holds_rack_until_separate_proof(restricted_web,pg_databases,tmp_path):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    logistics_fixture(owner)
    foreign=receive_shared(owner,admin,3)
    add_stock(owner,'BASE-L2',artigo='ART',lote='L2')
    with Session(runtime) as db:
        _,order,_=staged_pallet(db,admin,operator)
        group,=revisions.describe(db,order)['groups']
        action(db,operator,order,'report',[move(group,'report')])
        barrier=Barrier(2)

        def reserve_other():
            barrier.wait(timeout=10)
            with pytest.raises(receiving.ReceivingError,match='ocupada'):
                hold(runtime,operator,foreign,3,'A101')

        with ThreadPoolExecutor(1) as pool:
            contested=pool.submit(reserve_other)
            barrier.wait(timeout=10)
            action(db,admin,order,'revise',[move(group,'missing',outcome='replace')],
                   [dict(line=group['line_id'],lot='L2',quantity=1)])
            contested.result(timeout=10)
        assert physical_locations.common_state(db,'A101')['state']=='awaiting_collection'
        with pytest.raises(receiving.ReceivingError,match='ocupada'):
            hold(runtime,operator,foreign,3,'A101')
        inv,scopes=inventory(runtime,operator,locations=('A101',))
        count(runtime,operator,scopes['A101'],empty=True)
        submit(runtime,operator,inv)
        with pytest.raises(receiving.ReceivingError):
            approve(runtime,admin,inv)
        assert revisions.describe(db,order)['vacancies'][0]['location']=='A101'
        with pytest.raises(receiving.ReceivingError,match='totalmente vazia'):
            action(db,admin,order,'vacate',[move(group,'vacate')])
        restored=reconciled(owner,pg_databases,tmp_path/'before-proof')
        with Session(restored) as isolated:
            assert physical_locations.common_state(isolated,'A101')['state']=='awaiting_collection'
            assert revisions.describe(isolated,order)['vacancies'][0]['location']=='A101'
        action(db,admin,order,'vacate',[move(group,'vacate')|{'evidence':'Estante totalmente vazia, verificada no local'}],physical=True)
        assert dispatching.availability(db,'ART','L1')['total']==0
    hold(runtime,operator,foreign,3,'A101')
    restored=reconciled(owner,pg_databases,tmp_path/'after-proof')
    with Session(restored) as isolated:
        assert revisions.describe(isolated,order)['vacancies']==[]
        assert physical_locations.common_state(isolated,'A101')['context_id']==3


def test_priority_is_recomputed_for_each_pending_of_the_same_order(restricted_web):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    for lot,quantity in [('L1',2),('L2',1),('L3',1)]:
        add_stock(owner,lot,artigo='ART',lote=lot,qty=quantity)
    with Session(runtime) as db:
        order=draft(db,admin,[('L1','2',''),('L2','1','')])
        confirm(db,admin,order)
        groups={row['lot']:row for row in revisions.describe(db,order)['groups']}
        original=groups['L1']
        for _ in range(2):
            action(db,operator,order,'report',[move(original,'report')|{'quantity':1}])
            action(db,admin,order,'revise',[move(original,'missing',outcome='pending',pending_lot='L3')|{'quantity':1}])
        first,last=db.scalars(select(CustomerPending.id).where(CustomerPending.line_id==original['line_id']).order_by(CustomerPending.id)).all()
        other=pending(db,admin,lot='L3',quantity=2,day=10)
        incoming=SimpleNamespace(id=1,artigo='ART',lote='L3')
        candidates=commercial.office_incoming_plan(db,[(incoming,1,False)])[0]['choices']
        assert {o['pending_id'] for o in candidates if o['eligible']}=={first,last}
        with pytest.raises(receiving.ReceivingError,match='pendente elegível'):
            commercial.office_incoming_plan(db,[(incoming,1,False)],{1:[(order,original['line_id'])]})
        selected=commercial.office_incoming_plan(db,[(incoming,1,False)],{1:[(order,original['line_id'],last)]})
        assert selected[0]['pending'].id==last
        loading.decide_pending(db,admin,first,0,token_hex(16),'date','Primeira entrega',date(2027,3,5))
        loading.decide_pending(db,admin,last,0,token_hex(16),'date','Última entrega',date(2027,3,15))
        plan=commercial.office_incoming_plan(db,[(SimpleNamespace(id=1,artigo='ART',lote='L3'),3,False)])
        assert [(row['pending'].id,row['quantidade']) for row in plan]==[(first,1),(other,1),(last,1)]
        submissions={}
        for code in ('PRIORIDADE-1','PRIORIDADE-2'):
            receipt=receiving.save_receipt(db,admin,token_hex(16),code,'2026-03-04',[('ART','L3','3')])
            submissions[receipt]=commercial.reviewed_plan_digest(commercial.incoming_plan(db,receipt))
    barrier=Barrier(2)

    def submit_reviewed(item):
        receipt,digest=item
        with Session(runtime) as db:
            barrier.wait(timeout=10)
            try:
                receiving.confirm_receipt(db,admin,receipt,1,preview_digest=digest)
            except receiving.ReceivingError as error:
                assert 'rev' in str(error).casefold()
                return None
            return receipt

    with ThreadPoolExecutor(2) as pool:
        winner,=[result for result in pool.map(submit_reviewed,submissions.items()) if result is not None]
    with Session(runtime) as db:
        assert [row[0].pending_id for row in commercial.allocations(db,winner)]==[first,other,last]
        assert sum(db.scalars(select(PendingAllocation.quantidade)).all())==3


def test_reopened_found_keeps_collection_and_other_shortage_can_close(restricted_web,pg_databases,tmp_path):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    for lot in ('L1','L2','L3'):
        add_stock(owner,lot,artigo='ART',lote=lot,qty=2)
    with Session(runtime) as db:
        order=draft(db,admin,[(lot,'1','') for lot in ('L1','L2','L3')])
        confirm(db,admin,order)
        for group in revisions.describe(db,order)['groups']:
            action(db,operator,order,'collect',[move(group,'collect')])
        action(db,operator,order,'loaded',physical=True)
        action(db,admin,order,'reopen',physical=True)
        groups={row['lot']:row for row in revisions.describe(db,order)['groups']}
        for lot in ('L1','L2'):
            action(db,operator,order,'report',[move(groups[lot],'report')])
        assert dispatching.availability(db,'ART','L1')['total']==0
        action(db,admin,order,'verify',[move(groups['L1'],'verify')],physical=True)
        assert dispatching.availability(db,'ART','L1')['total']==1
        assert dispatching.availability(db,'ART','L2')['total']==0
        assert dispatching.availability(db,'ART','L3')['total']==1
        action(db,admin,order,'partial',[move(groups['L2'],'missing',outcome='cancel')],physical=True)
        assert db.get(Stock,groups['L1']['stock_id']).quantidade==1
        assert revisions.describe(db,order)['stage']=='loaded'
    recovered=reconciled(owner,pg_databases,tmp_path/'backup')
    with Session(recovered) as db:
        assert {row['lot'] for row in revisions.describe(db,order)['groups'] if row['collected']}=={'L1','L3'}


def test_legacy_observation_stops_blocking_only_after_physical_verification(restricted_web):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    add_stock(owner,'BASE-L1',artigo='ART',lote='L1',qty=2)
    with Session(runtime) as db:
        order=draft(db,admin,[('L1','1','')])
        confirm(db,admin,order)
        group,=revisions.describe(db,order)['groups']
        pick=dispatching.picks(db,order)[0].id
        inventorying.report_shortage(db,operator,token_hex(16),pick,1,'Etiqueta por confirmar')
        assert dispatching.availability(db,'ART','L1')['total']==0
        action(db,admin,order,'verify',[move(group,'verify')])
        assert dispatching.availability(db,'ART','L1')['total']==1


def test_legacy_reopened_observation_can_be_verified_after_collection(restricted_web):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    logistics_fixture(owner)
    foreign=receive_shared(owner,admin,3)
    with Session(runtime) as db:
        _,order,pick=staged_pallet(db,admin,operator)
        collection=loading.collect_pick(db,operator,order,pick,'Recolha original')
        version=loading.state(db,order).id
        loaded=loading.loading_action(db,operator,order,version,token_hex(16),'loaded','Carga conferida',physical=True)
        hold(runtime,operator,foreign,3,'A101')
        loading.loading_action(db,admin,order,loaded,token_hex(16),'reopened','Veículo presente',physical=True)
        inventorying.report_shortage(db,operator,token_hex(16),pick,1,'Material por identificar no carregamento')
        group,=revisions.describe(db,order)['groups']
        proof=move(group,'verify')|{'location':'Chão'}
        with pytest.raises(receiving.ReceivingError,match='conferência presencial'):
            action(db,admin,order,'verify',[proof])
        action(db,admin,order,'verify',[proof],physical=True)
        assert loading.collect_pick(db,operator,order,pick,'Recolha original')==collection
        assert revisions.describe(db,order)['incidents']==[] and revisions.describe(db,order)['groups'][0]['collected']
        assert physical_locations.common_state(db,'A101')['context_id']==3


@pytest.mark.parametrize('warehouse',['ddn_0036'],indirect=True)
@pytest.mark.parametrize('unsafe',[False,True])
def test_upgrade_preserves_safe_history_and_refuses_unproved_legacy_release(restricted_web,pg_databases,tmp_path,unsafe):
    _,owner,runtime,role,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    add_stock(owner,'BASE-L2',artigo='ART',lote='L2')
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        _,order,_=staged_pallet(db,admin,operator)
        group,=revisions.describe(db,order)['groups']
        action(db,operator,order,'report',[move(group,'report')])
        if unsafe:
            action(db,admin,order,'revise',[move(group,'missing',outcome='replace')],
                   [dict(line=group['line_id'],lot='L2',quantity=1)])
    folder=tmp_path/'backup'
    reconciled(owner,pg_databases,folder)
    if unsafe:
        with pytest.raises(ValueError,match='Estante libertada por decisão comercial'):
            apply_upgrade(owner,folder)
    else:
        assert apply_upgrade(owner,folder)['revision']=='ddn_0037'
        with runtime.connect() as conn, pytest.raises(ValueError,match='Privilégios runtime incompletos'):
            validate_runtime(conn)
        with owner.begin() as conn:
            grant_runtime(conn,role,True)
        with runtime.connect() as conn:
            validate_runtime(conn)
    with Session(runtime) as db:
        expected='free' if unsafe else 'awaiting_collection'
        assert physical_locations.common_state(db,'A101')['state']==expected
        assert db.scalar(text('SELECT version_num FROM alembic_version'))==('ddn_0036' if unsafe else 'ddn_0037')
