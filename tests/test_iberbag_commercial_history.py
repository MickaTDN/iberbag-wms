"""Restrict commercial stock and restore checks to observable historic events."""
from concurrent.futures import ThreadPoolExecutor
from secrets import token_hex
from threading import Barrier

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from iberbag import backup, commercial, commercial_history, dispatching, iberbag_loading as loading, inventorying, physical_locations, receiving, transfer, transferring
from iberbag.database import DispatchOrder, IberbagPickCollection, Stock, StockAdjustment, now_utc
from iberbag.privileges import grant_runtime, validate_runtime
from iberbag.schema_upgrade import apply_upgrade, revision
from conftest import BACKUP_PASSWORD
from test_etapa6 import approve, count, inventory, submit
from test_iberbag_dispatch_phase_two import confirm, draft
from test_iberbag_dispatch_stabilization import staged_pallet
from test_receipt_corrections import put, receive
from test_receiving import warehouse
from test_security_regressions import restricted_web
from test_shared_locations import activate
from test_transfer import docker_client, pg_databases


def legacy_dispatch(db, admin, operator, *, local='A101', code='LEGADA', reference='ORIGINAL'):
    _,(line,)=receive(db,admin,[('ART','L1','1')],code=code)
    stock=put(db,operator,line,local)
    order=dispatching.save_preparation(db,admin,token_hex(16),reference,[('L1','1')])
    dispatching.review_preparation(db,admin,order,1)
    dispatching.confirm_preparation(db,admin,order)
    return stock,order


def verify_backup(owner, target_factory, folder):
    original=backup.backup(owner,folder,runner=docker_client,passphrase=BACKUP_PASSWORD)
    target=target_factory(restricted=True)
    restored=backup.restore(target,folder,runner=docker_client,passphrase=BACKUP_PASSWORD)
    assert restored['status']=='reconciled' and original['inventory']==restored['inventory']
    return original


def assert_upgrade_rolled_back(owner):
    with owner.connect() as conn:
        assert revision(conn)=='ddn_0031'
        assert conn.scalar(text("SELECT to_regprocedure('ddn_iberbag_committed(text,text,text,boolean,integer)')")) is None


@pytest.mark.parametrize('warehouse',['ddn_0031'],indirect=True)
def test_legacy_dispatch_migrates_and_keeps_commitment_at_another_position(restricted_web,pg_databases,tmp_path):
    _,owner,runtime,role,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        stock,order=legacy_dispatch(db,admin,operator)
        inventorying.close_preparation(db,admin,order,'Recolha legada conferida')
        assert loading.state(db,order) is None
        assert physical_locations.common_state(db,'A101')['state']=='free'
        _,(distinct,)=receive(db,admin,[('ART','L1','1')],code='INDEPENDENTE')
        independent=put(db,operator,distinct)
    folder=tmp_path/'antes'
    verify_backup(owner,pg_databases,folder)
    assert apply_upgrade(owner,folder)['revision']=='ddn_0034'
    assert apply_upgrade(owner,folder)['status']=='already_current'
    with owner.begin() as conn:
        grant_runtime(conn,role,True)
    with runtime.connect() as conn:
        validate_runtime(conn)
    with Session(runtime) as db:
        assert db.get(Stock,stock).quantidade==0
        assert db.get(DispatchOrder,order).reference=='ORIGINAL'
        assert dispatching.availability(db,'ART','L1')['total']==1
        new=draft(db,admin,[('L1','1','')])
        assert [p.stock_id for p in dispatching.picks(db,new)]==[independent]
        with pytest.raises(receiving.ReceivingError,match='carregamento Iberbag'):
            loading.loading_action(db,admin,order,0,token_hex(16),'reopened','Camião no cais',physical=True)
        with pytest.raises(receiving.ReceivingError,match='insuficiente'):
            transferring.review_transfer(db,operator,token_hex(16),stock,'Chão',1)
        task=transferring.review_transfer(db,operator,token_hex(16),independent,'A102',1)
        transferring.confirm_transfer(db,operator,task)
    inv,scopes=inventory(runtime,operator)
    count(runtime,operator,scopes['Chão'],[('ART','L1','LEGADA','1')])
    submit(runtime,operator,inv)
    barrier=Barrier(2)

    def try_approval():
        barrier.wait(timeout=10)
        with pytest.raises(receiving.ReceivingError,match='comprometid'):
            approve(runtime,admin,inv)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for result in (pool.submit(try_approval),pool.submit(try_approval)):
            result.result(timeout=30)
    with pytest.raises(DBAPIError,match='Commercially committed'),runtime.begin() as conn:
        floor=conn.scalar(Stock.__table__.insert().values(
            context_id=1,artigo='ART',lote='L1',carga='LEGADA',local='Chão',
            stacked=False,quantidade=1).returning(Stock.id))
        conn.execute(StockAdjustment.__table__.insert().values(
            context_id=1,inventory_id=inv,stock_id=floor,artigo='ART',lote='L1',carga='LEGADA',
            local='Chão',stacked=False,before=0,after=1,delta=1,reason='Ajuste fictício',actor='admin',
            created_at=now_utc()))
    with Session(runtime) as db:
        assert db.get(Stock,stock).quantidade==0
        assert db.scalar(select(Stock.id).where(Stock.carga=='LEGADA',Stock.local=='Chão')) is None


@pytest.mark.parametrize('warehouse',['ddn_0031'],indirect=True)
@pytest.mark.parametrize('history',['allocation','legacy_dispatch'])
def test_upgrade_rejects_historical_duplicate_stock(restricted_web,pg_databases,tmp_path,history):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(runtime) as db:
        if history=='allocation':
            order=draft(db,admin,[('','1','','0','ART')])
            confirm(db,admin,order)
            receipt,_=receive(db,admin,[('ART','L1','1')],code='SUSPEITA')
            allocation=commercial.allocations(db,receipt)[0][0]
            commercial.record_collection(db,admin,allocation.id,'Recolha registada no livro antigo')
        else:
            _,order=legacy_dispatch(db,admin,operator,code='SUSPEITA')
            inventorying.close_preparation(db,admin,order,'Recolha legada conferida')
    inv,scopes=inventory(runtime,operator)
    count(runtime,operator,scopes['Chão'],[('ART','L1','SUSPEITA','1')])
    submit(runtime,operator,inv)
    approve(runtime,admin,inv)
    folder=tmp_path/'suspeito'
    verify_backup(owner,pg_databases,folder)
    with pytest.raises(ValueError,match='compromisso comercial'):
        apply_upgrade(owner,folder)
    assert_upgrade_rolled_back(owner)
    with Session(runtime) as db:
        assert db.scalar(select(Stock.quantidade).where(Stock.carga=='SUSPEITA',Stock.local=='Chão'))==1
@pytest.mark.parametrize('warehouse',['ddn_0031'],indirect=True)
def test_upgrade_rejects_physical_release_without_collection_in_open_order(restricted_web,pg_databases,tmp_path):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        _,order,pick=staged_pallet(db,admin,operator)
        collection=loading.collect_pick(db,operator,order,pick,'Recolha física')
        assert loading.state(db,order).kind=='confirmed'
    with owner.begin() as conn:
        conn.exec_driver_sql('ALTER TABLE iberbag_pick_collections DISABLE TRIGGER iberbag_pick_collections_immutable')
        conn.execute(IberbagPickCollection.__table__.delete().where(IberbagPickCollection.id==collection))
        conn.exec_driver_sql('ALTER TABLE iberbag_pick_collections ENABLE TRIGGER iberbag_pick_collections_immutable')
    folder=tmp_path/'orfa'
    verify_backup(owner,pg_databases,folder)
    with pytest.raises(ValueError,match='libertação.*sem recolha'):
        apply_upgrade(owner,folder)
    assert_upgrade_rolled_back(owner)



@pytest.mark.parametrize('warehouse',['ddn_0031'],indirect=True)
def test_verified_legacy_compensation_survives_upgrade_and_encrypted_restore(restricted_web,pg_databases,tmp_path):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(runtime) as db:
        stock,order=legacy_dispatch(db,admin,operator,local='Chão',code='COMPENSADA')
    inv,scopes=inventory(runtime,operator)
    count(runtime,operator,scopes['Chão'],[('ART','L1','COMPENSADA','1')])
    submit(runtime,operator,inv)
    approve(runtime,admin,inv,order)
    prior=tmp_path/'original'
    original=verify_backup(owner,pg_databases,prior)
    assert apply_upgrade(owner,prior)['revision']=='ddn_0034'
    final=verify_backup(owner,pg_databases,tmp_path/'atualizado')
    assert original['inventory']==final['inventory']
    with Session(owner) as db:
        assert db.get(Stock,stock).quantidade==1
        assert dispatching.availability(db,'ART','L1')['total']==1


def test_collection_and_release_roll_back_together_and_restore_open_order(restricted_web,pg_databases,tmp_path,monkeypatch):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        _,order,pick=staged_pallet(db,admin,operator)
        release=physical_locations.dispatch_release

        def fail_after_release(*args):
            release(*args)
            raise RuntimeError('Interrupção fictícia após libertação')

        with monkeypatch.context() as patch:
            patch.setattr(physical_locations,'dispatch_release',fail_after_release)
            with pytest.raises(RuntimeError,match='Interrupção'):
                loading.collect_pick(db,operator,order,pick,'Prova sintética')
        assert physical_locations.common_state(db,'A101')['state']=='awaiting_collection'
        assert db.scalar(select(IberbagPickCollection.id)) is None
        original=loading.collect_pick(db,operator,order,pick,'Prova sintética')
        assert loading.collect_pick(db,operator,order,pick,'Prova sintética')==original
        assert loading.state(db,order).kind=='confirmed'
    folder=tmp_path/'aberto'
    verify_backup(owner,pg_databases,folder)
    corrupt_target=pg_databases(restricted=True)

    def restore_without_collection(*args,**kwargs):
        docker_client(*args,**kwargs)
        # A fault injected into the isolated destination after decrypting and restoring.
        with corrupt_target.begin() as conn:
            conn.exec_driver_sql('ALTER TABLE iberbag_pick_collections DISABLE TRIGGER iberbag_pick_collections_immutable')
            conn.execute(IberbagPickCollection.__table__.delete())
            conn.exec_driver_sql('ALTER TABLE iberbag_pick_collections ENABLE TRIGGER iberbag_pick_collections_immutable')

    with pytest.raises(ValueError,match='libertação.*sem recolha'):
        backup.restore(corrupt_target,folder,runner=restore_without_collection,passphrase=BACKUP_PASSWORD)
    with corrupt_target.connect() as conn,pytest.raises(ValueError,match='libertação.*sem recolha'):
        commercial_history.check_database_history(conn)
