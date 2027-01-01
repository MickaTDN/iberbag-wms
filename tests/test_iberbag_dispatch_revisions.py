"""Revisions use the restricted runtime and retain the original dispatch."""
from secrets import token_hex
from html import unescape
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from iberbag import backup, commercial, iberbag_dispatch_revisions as revisions, physical_locations, receiving
from iberbag.database import (CustomerPending, DispatchDocument, DispatchLine, IberbagDispatchMove,
                              IberbagDispatchRevision, Stock, User)
from iberbag.privileges import grant_runtime, validate_runtime
from iberbag.schema_upgrade import apply_upgrade
from iberbag.database import PendingAllocation, ReceiptLine
from conftest import BACKUP_PASSWORD
from test_dispatching import add_stock
from test_iberbag_dispatch_phase_two import confirm, draft
from test_iberbag_dispatch_stabilization import staged_pallet
from test_receipt_corrections import receive
from test_iberbag_stacked import place, text_pdf
from test_iberbag_allocations import reconciled
from test_receiving import warehouse
from test_security_regressions import restricted_web
from test_shared_locations import activate
from test_transfer import docker_client, pg_databases


@pytest.mark.parametrize('warehouse',['ddn_0035'],indirect=True)
def test_ddn35_upgrade_requires_maintenance_grants(restricted_web,pg_databases,tmp_path):
    _,owner,runtime,role,_,_=restricted_web
    folder=tmp_path/'backup'
    reconciled(owner,pg_databases,folder)
    assert apply_upgrade(owner,folder)['revision']=='ddn_0037'
    with runtime.connect() as conn, pytest.raises(ValueError,match='Privilégios runtime incompletos'):
        validate_runtime(conn)
    with owner.begin() as conn:
        grant_runtime(conn,role,True)
    with runtime.connect() as conn:
        validate_runtime(conn)
        assert conn.exec_driver_sql("SELECT has_table_privilege('iberbag_dispatch_moves','UPDATE')").scalar() is False


def action(db, actor, order, kind, moves=(), additions=(), physical=False):
    command=revisions.normalize(kind,'Conferência física sintética',physical,moves,additions)
    review=revisions.review(db,db.get(User,actor),order,command)
    key=token_hex(16)
    event=revisions.confirm(db,actor,order,key,command,review['digest'])
    assert revisions.confirm(db,actor,order,key,command,review['digest'])==event
    return event


def move(group, kind, **values):
    return dict(group=group['group_key'],kind=kind,quantity=group['quantity'],location=group['location'],
                evidence='Etiqueta, carga e local conferidos',**values)


@pytest.mark.parametrize('lot',['L1','L2','L3'])
def test_office_selects_remainder_lot_and_original_is_immutable(restricted_web,pg_databases,tmp_path,lot):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    add_stock(owner,'BASE-1',qty=2,artigo='ART',lote='L1')
    add_stock(owner,'BASE-2',qty=1,artigo='ART',lote='L2')
    add_stock(owner,'BASE-3',qty=1,artigo='ART',lote='L3')
    add_stock(owner,'BASE-X',qty=1,artigo='OUTRO',lote='LX')
    with Session(runtime) as db:
        order=draft(db,admin,[('L1','2','')])
        confirm(db,admin,order)
        document=db.get(DispatchDocument,order)
        original=(document.pdf,document.sha256)
        old,=revisions.describe(db,order)['groups']
        returned=move(old,'return')
        returned['quantity']=1
        action(db,admin,order,'revise',[returned],[dict(line=old['line_id'],lot='L2',quantity=1)])
        groups={row['lot']:row for row in revisions.describe(db,order)['groups']}
        action(db,operator,order,'report',[move(groups['L2'],'report')])
        action(db,operator,order,'collect',[move(groups['L1'],'collect')])
        with pytest.raises(receiving.ReceivingError,match='expressamente'):
            revisions.normalize('partial','Conferência',True,[move(groups['L2'],'missing',outcome='pending')])
        bad=revisions.normalize('partial','Conferência',True,[move(groups['L2'],'missing',outcome='pending',pending_lot='LX')])
        with pytest.raises(receiving.ReceivingError,match='lote reconciliado'):
            revisions.review(db,db.get(User,admin),order,bad)
        partial=action(db,admin,order,'partial',[move(groups['L2'],'missing',outcome='pending',pending_lot=lot)],
                       physical=True)
        pending,=db.scalars(select(CustomerPending).where(CustomerPending.line_id==old['line_id'])).all()
        pending_move_id=pending.revision_move_id
        assert pending.quantidade==1 and commercial.satisfied(db,pending.id)==0
        assert commercial.revised_pending_lots(db,[pending.id])=={pending.id:lot}
        assert db.get(DispatchLine,old['line_id']).lote=='L1'
        assert (document.pdf,document.sha256)==original
        assert db.get(IberbagDispatchRevision,partial).pdf.startswith(b'%PDF-')
        assert revisions.describe(db,order)['stage']=='loaded'
    recovered=reconciled(owner,pg_databases,tmp_path/'backup')
    with Session(recovered) as db:
        assert (db.get(DispatchDocument,order).pdf,db.get(DispatchDocument,order).sha256)==original
        assert commercial.revised_pending_lots(db,[pending.id])=={pending.id:lot}
    if lot=='L3':
        with Session(runtime) as db:
            receive(db,admin,[('ART','L2','1'),('ART','L3','1')],code='SATISFEITA')
            allocation,=db.scalars(select(PendingAllocation).where(PendingAllocation.pending_id==pending.id)).all()
            assert db.get(ReceiptLine,allocation.receipt_line_id).lote=='L3'
            assert commercial.satisfied(db,pending.id)==1
        altered=pg_databases(restricted=True)

        def altered_restore(*args,**kwargs):
            docker_client(*args,**kwargs)
            with altered.begin() as conn:
                conn.exec_driver_sql('ALTER TABLE iberbag_dispatch_moves DISABLE TRIGGER iberbag_dispatch_moves_immutable')
                conn.execute(IberbagDispatchMove.__table__.update().where(
                    IberbagDispatchMove.id==pending_move_id).values(pending_lot='L2'))
                conn.exec_driver_sql('ALTER TABLE iberbag_dispatch_moves ENABLE TRIGGER iberbag_dispatch_moves_immutable')

        with pytest.raises(ValueError,match='Histórico de revisão Iberbag'):
            backup.restore(altered,tmp_path/'backup',runner=altered_restore,passphrase=BACKUP_PASSWORD)


def test_shared_rack_revision_http_preview_and_return(restricted_web,pg_databases,tmp_path,monkeypatch):
    app,owner,runtime,_,users,tokens=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    activate(owner,admin,'A101')
    with Session(runtime) as db:
        stock,ident,_=staged_pallet(db,admin,operator)
        row,=revisions.describe(db,ident)['groups']
        token,csrf=tokens['operador']
        with TestClient(app) as client:
            client.cookies.set('wms_session',token)
            route=f'/dispatches/{ident}/revision'
            assert client.get(route).status_code==200
            key=row['group_key']
            result=client.post(route+'/review',data={'csrf':csrf,'context_id':'1','kind':'collect',
                'reason':'Conferido','move.'+key:'collect','quantity.'+key:'1','evidence.'+key:'Etiqueta conferida'})
            assert result.status_code==200 and 'Confirmar revisão' in result.text
            fields={name:unescape(re.search(r'name="'+name+r'" value="([^"]*)"',result.text)[1])
                    for name in ('key','digest','command')}
            fields.update(csrf=csrf,context_id='1',accepted='1')
            unauthorized=revisions.normalize('cancel','Intenção fictícia',False)
            import json
            with monkeypatch.context() as patch:
                def trap(*args):
                    pytest.fail('A autorização HTTP deve recusar antes de chamar o comando transacional.')
                patch.setattr(revisions,'confirm',trap)
                assert client.post(route+'/confirm',data=dict(fields,command=json.dumps(unauthorized)),
                                   follow_redirects=False).status_code==403
            assert client.post(route+'/confirm',data=fields,follow_redirects=False).status_code==303
        db.expire_all()
        assert physical_locations.common_state(db,'A101')['state']=='free'
        row,=revisions.describe(db,ident)['groups']
        action(db,admin,ident,'cancel',[move(row,'return')])
        assert physical_locations.common_state(db,'A101')['state']=='occupied'
        assert db.get(Stock,stock).quantidade==1
    recovered=reconciled(owner,pg_databases,tmp_path/'backup')
    with Session(recovered) as db:
        assert revisions.describe(db,ident)['stage']=='cancelled'


def test_revision_rejects_stale_preview_and_rolls_back_failed_pdf(restricted_web,monkeypatch):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    add_stock(owner,'BASE-1',qty=1,artigo='ART',lote='L1')
    earlier=add_stock(owner,'BASE-2',qty=1,artigo='ART',lote='L2')
    later=add_stock(owner,'BASE-3',qty=1,artigo='ART',lote='L2')
    with Session(runtime) as db:
        ident=draft(db,admin,[('L1','1','')])
        confirm(db,admin,ident)
        row,=revisions.describe(db,ident)['groups']
        extra=[dict(line=row['line_id'],lot='L2',quantity=1)]
        change=revisions.normalize('revise','Lote alternativo autorizado',False,additions=extra)
        stale=revisions.review(db,db.get(User,admin),ident,change)
        db.rollback()
        action(db,operator,ident,'report',[move(row,'report')])
        with pytest.raises(receiving.ReceivingError,match='mudou'):
            revisions.confirm(db,admin,ident,token_hex(16),change,stale['digest'])
        action(db,admin,ident,'verify',[move(row,'verify')])
        assert not revisions.describe(db,ident)['incidents']
        review=revisions.review(db,db.get(User,admin),ident,change)
        assert review['additions'][0]['stock_id']==earlier
        with monkeypatch.context() as patch:
            def unavailable(*args):
                raise RuntimeError('Falha sintética de PDF')
            patch.setattr(revisions,'render_revision',unavailable)
            with pytest.raises(RuntimeError,match='PDF'):
                revisions.confirm(db,admin,ident,token_hex(16),change,review['digest'])
        assert db.get(Stock,earlier).quantidade==db.get(Stock,later).quantidade==1
        assert revisions.latest(db,ident).kind=='verify'
    gate=Barrier(2)
    key=token_hex(16)

    def retry():
        with Session(runtime) as db:
            gate.wait(timeout=10)
            return revisions.confirm(db,admin,ident,key,change,review['digest'])

    with ThreadPoolExecutor(max_workers=2) as workers:
        first,second=list(workers.map(lambda _:retry(),range(2)))
    assert first==second
    with Session(runtime) as db:
        assert (db.get(Stock,earlier).quantidade,db.get(Stock,later).quantidade)==(0,1)
        for group in revisions.describe(db,ident)['groups']:
            action(db,operator,ident,'collect',[move(group,'collect')])
        action(db,operator,ident,'loaded',physical=True)
        with pytest.raises(receiving.ReceivingError,match='camião'):
            action(db,admin,ident,'reopen')
        with pytest.raises(receiving.ReceivingError,match='escritório'):
            action(db,operator,ident,'reopen',physical=True)
        action(db,admin,ident,'reopen',physical=True)
        assert revisions.describe(db,ident)['stage']=='reopened'


def test_stacked_shortage_is_cancelled_as_one_guide_unit(restricted_web):
    _,_,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    with Session(runtime) as db:
        _,(normal,paired)=receive(db,admin,[('ART','L1','1'),('ART','L2','1')])
        normal_id,paired_id=normal.id,paired.id
    place(runtime,operator,normal_id,1)
    place(runtime,operator,paired_id,1,stacked=True)
    with Session(runtime) as db:
        order=draft(db,admin,[('L1','1','','0'),('L2','1','','1')])
        confirm(db,admin,order)
        groups={row['lot']:row for row in revisions.describe(db,order)['groups']}
        action(db,operator,order,'report',[move(groups['L2'],'report')])
        action(db,operator,order,'collect',[move(groups['L1'],'collect')])
        ident=action(db,admin,order,'partial',[move(groups['L2'],'missing',outcome='cancel')],physical=True)
        assert db.scalars(select(CustomerPending).where(CustomerPending.line_id==groups['L2']['line_id'])).all()==[]
        assert db.get(Stock,groups['L2']['stock_id']).quantidade==0
        document=text_pdf(db.get(IberbagDispatchRevision,ident).pdf)
        assert 'Cancelado' in document and 'Total de unidades nesta saída: 1' in document


def test_mercadona_revision_keeps_destination_order_shortages_and_one_pdf(restricted_web):
    _,owner,runtime,_,users,_=restricted_web
    admin,operator=users['admin'][0],users['operador'][0]
    add_stock(owner,'BASE-1',qty=1,artigo='ART',lote='L1')
    with Session(runtime) as db:
        commercial.save_destination(db,admin,'DESTINO B',1)
        commercial.save_destination(db,admin,'DESTINO A',2)
        order=commercial.save_preparation(db,admin,token_hex(16),'GUIA FICTÍCIA','Mercadona','mercadona',
            [('L1','1','DESTINO B'),('L1','1','DESTINO A')],loading_date=date(2027,4,5),review=True)
        confirm(db,admin,order)
        group,=revisions.describe(db,order)['groups']
        action(db,operator,order,'collect',[move(group,'collect')])
        latest=action(db,operator,order,'loaded',physical=True)
        report=text_pdf(db.get(IberbagDispatchRevision,latest).pdf)
        assert report.index('DESTINO B')<report.index('DESTINO A')
        assert 'S/ Stock' in report and 'Conf.' in report
        assert 'Total de unidades nesta saída: 1' in report
        assert len(db.scalars(select(IberbagDispatchRevision).where(
            IberbagDispatchRevision.order_id==order,IberbagDispatchRevision.number.is_not(None))).all())==1
