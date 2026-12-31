"""Office inventory, administrative adjustments and incident resolution forms."""
import csv
import json
from collections import defaultdict
from io import StringIO
import secrets
from fastapi import APIRouter, Depends, Request, HTTPException
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from .app import database, identity, context, render, redirect
from .receiving_routes import receiving_form, form_actor, failure, integer
from . import inventorying as service
from .location_rules import is_floor
from .database import (PhysicalInventory, InventoryScope, InventoryCount, StockIncident, StockAdjustment, Location,
                       DispatchPick, DispatchLine, DispatchOrder, Corridor)

router=APIRouter()


@router.get('/inventory')
def index(request:Request,page:int=1,db:Session=Depends(database)):
    user,sess=identity(request,db)
    if not user:return redirect('/login')
    page=max(1,page)
    rows=db.scalars(select(PhysicalInventory).order_by(PhysicalInventory.id.desc()).offset((page-1)*50).limit(50)).all()
    return render(request,'inventory_index.html',context(request,user,sess,rows=rows,page=page,request_key=secrets.token_hex(16),
        corridors=db.scalars(select(Corridor.codigo).order_by(Corridor.codigo)).all()))


@router.post('/inventory/create')
def create(request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data)
    try:
        ident=service.create_inventory(db,user.id,data.get('request_key'),data.get('reference') or None,data.get('kind'),
            [code.strip() for code in data.get('locations','').splitlines() if code.strip()],
            corridors=[field.removeprefix('corridor_') for field,value in data.items()
                       if field.startswith('corridor_') and value == '1'], floor=data.get('floor') == '1')
        return redirect(f'/inventory/{ident}')
    except service.InventoryError as error:return failure(request,user,sess,error)


@router.get('/inventory/incidents')
def incidents(request:Request,page:int=1,db:Session=Depends(database)):
    user,sess=identity(request,db)
    if not user:return redirect('/login')
    page=max(1,page)
    from .iberbag_allocations import available
    phase_two_b=available(db)
    from .iberbag_loading import state as loading_state
    from .database import IberbagDiscountProof, PreparationCompletion, PreparationCompensation
    cases=db.scalars(select(StockIncident).order_by(StockIncident.id.desc()).offset((page-1)*50).limit(50)).all()
    rows=[]
    for case in cases:
        pick=db.get(DispatchPick,case.pick_id) if case.pick_id else None
        line=db.get(DispatchLine,pick.line_id) if pick else None
        scope=db.get(InventoryScope,case.scope_id) if case.scope_id else None
        order=db.get(DispatchOrder,line.order_id) if line else None
        discounted=bool(order and order.office and order.status=='confirmed')
        unproven=bool(phase_two_b and discounted and case.status=='resolved' and not loading_state(db,order.id)
            and not db.get(PreparationCompletion,order.id) and not db.get(PreparationCompensation,order.id)
            and not db.scalar(select(IberbagDiscountProof.id).where(IberbagDiscountProof.incident_id==case.id)))
        rows.append(dict(case=case,pick=pick,line=line,scope=scope,discounted=discounted,unproven=unproven))
    pending=db.scalars(select(DispatchOrder).where(DispatchOrder.status.in_(('draft','ready','checked','blocked'))).order_by(DispatchOrder.id)).all()
    return render(request,'incidents.html',context(request,user,sess,rows=rows,pending=pending,page=page,phase_two_b=phase_two_b))


@router.post('/inventory/incidents')
def report(request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data)
    try:
        service.report_shortage(db,user.id,data.get('request_key'),integer(data.get('pick_id')),data.get('quantidade'),data.get('reason'),data.get('observation',''))
        return redirect('/inventory/incidents')
    except service.InventoryError as error:return failure(request,user,sess,error)


@router.post('/inventory/incidents/{ident}/resolve')
def resolve_incident(ident:int,request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=True)
    try:
        service.resolve_incident(db,user.id,ident,data.get('reason'),integer(data['inventory_id']) if data.get('inventory_id') else None)
        return redirect('/inventory/incidents')
    except service.InventoryError as error:return failure(request,user,sess,error)


@router.post('/inventory/lots/resolve')
def resolve_lot(request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=True)
    try:
        service.resolve_lot(db,user.id,data.get('lote'),data.get('artigo'),data.get('reason'))
        return redirect('/inventory/incidents')
    except service.InventoryError as error:return failure(request,user,sess,error)


@router.post('/inventory/preparations/{ident}/complete')
def complete(ident:int,request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=True)
    try:
        service.close_preparation(db,user.id,ident,data.get('reason'))
        return redirect(f'/dispatches/{ident}')
    except service.InventoryError as error:return failure(request,user,sess,error)


@router.get('/inventory/adjustments')
def adjustments(request:Request,page:int=1,db:Session=Depends(database)):
    user,sess=identity(request,db)
    if not user:return redirect('/login')
    rows=db.scalars(select(StockAdjustment).order_by(StockAdjustment.id.desc()).offset((max(1,page)-1)*50).limit(50)).all()
    return render(request,'adjustments.html',context(request,user,sess,rows=rows,page=max(1,page)))


@router.get('/inventory/scope/{ident}')
def scope(ident:int,request:Request,db:Session=Depends(database)):
    user, sess = identity(request, db)
    if not user:
        return redirect('/login')
    return render_scope(request, user, sess, db, ident)


def render_scope(request, user, sess, db, ident, *, submitted=None, error=None):
    item = db.get(InventoryScope, ident)
    if not item:
        raise HTTPException(404)
    rows = service.counts(db, item.id)
    baseline = json.loads(item.baseline)
    unit_rack = (db.scalar(select(Location.capacidade).where(Location.codigo == item.local)) == 1
                 and sum(row['quantidade'] for row in baseline) <= 1
                 and sum(row.quantidade for row in rows) <= 1)
    output = StringIO()
    writer = csv.writer(output, delimiter=';', lineterminator='\n')
    for row in rows:
        writer.writerow([row.artigo or '', row.lote or '', row.carga or '', row.quantidade,
                         'sobrepostas' if row.stacked else 'normal'])
    floor_rows = []
    if is_floor(item.local):
        submitted_count = (submitted or {}).get('row_count', '')
        if submitted and submitted.get('action') == 'floor' and len(submitted_count) <= 4 and submitted_count.isdecimal():
            floor_rows = [{field: submitted.get(f'{field}_{idx}', '') for field in ('article','lot','load','quantity','type')}
                          for idx in range(min(1000, int(submitted_count)))]
        else:
            observed = ([dict(artigo=r.artigo, lote=r.lote, carga=r.carga, quantidade=r.quantidade, stacked=r.stacked)
                         for r in rows] if item.counted else baseline)
            floor_rows = [dict(article=row['artigo'] or '', lot=row['lote'] or '', load=row['carga'] or '',
                               quantity=row['quantidade'], type='1' if row.get('stacked') else '0')
                          for row in observed]
            floor_rows.append({})
    return render(request, 'inventory_scope.html', context(request, user, sess, scope=item,
        inv=db.get(PhysicalInventory,item.inventory_id), baseline=baseline, unit_rack=unit_rack,
        rack_count=rows[0] if unit_rack and rows else None, physical=output.getvalue(),
        floor_rows=floor_rows, floor=is_floor(item.local),
        stale=service.clock(db,item.local)!=item.clock, pending=any(row.pending for row in rows),
        submitted=submitted, form_error=str(error) if error else None),
        status=error.status if error else 200)


@router.post('/inventory/scope/{ident}')
def count(ident:int,request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data)
    try:
        rows=[]
        for row in csv.reader(StringIO(data.get('physical','')),delimiter=';'):
            if not any(value.strip() for value in row):continue
            if len(row) not in (4,5):raise service.InventoryError('Cada linha deve ter artigo;lote;carga;unidades;tipo (normal/sobrepostas).',400)
            values=[value.strip() for value in row]
            if len(values)==5:
                if values[4] not in ('normal','sobrepostas'):raise service.InventoryError('Tipo deve ser normal ou sobrepostas.',400)
                values[4]=values[4]=='sobrepostas'
            rows.append(tuple(values))
        empty = data.get('empty') == '1'
        if data.get('action') == 'floor':
            item = db.get(InventoryScope, ident)
            if item is None:
                raise HTTPException(404)
            if not is_floor(item.local):
                raise service.InventoryError('Este formulário aplica-se à contagem do Chão.', 400)
            from .stacked import flag
            count = integer(data.get('row_count'))
            if not 1 <= count <= 1000:
                raise service.InventoryError('Número de grupos fora do limite do formulário.', 400)
            rows = []
            if not empty:
                for idx in range(count):
                    article, lot, load, qty = (data.get(f'{name}_{idx}', '').strip()
                                               for name in ('article','lot','load','quantity'))
                    if not any((article, lot, load, qty)):
                        continue
                    if qty == '0':
                        continue
                    rows.append((article, lot, load, qty, flag(data.get(f'type_{idx}', '0'))))
                empty = not rows
        if data.get('action') == 'rack':
            item = db.get(InventoryScope, ident)
            if item is None:
                raise HTTPException(404)
            if db.scalar(select(Location.capacidade).where(Location.codigo == item.local)) != 1:
                raise service.InventoryError('A confirmação de uma palete exige uma posição de capacidade 1.', 400)
            artigo, lote = data.get('article', '').strip(), data.get('lot', '').strip()
            baseline = json.loads(item.baseline)
            matching = [row['carga'] for row in baseline if (row['artigo'], row['lote']) == (artigo, lote)]
            carga = matching[0] if len(matching) == 1 else ''
            rows = [] if empty else [(artigo, lote, carga, '1', False)]
        if data.get('action') == 'baseline':
            item = db.get(InventoryScope, ident)
            if item is None:
                raise HTTPException(404)
            expected = json.loads(item.baseline)
            rows = [(r['artigo'], r['lote'], r['carga'], str(r['quantidade']), r.get('stacked', False))
                    for r in expected]
            empty = not rows
        inv=service.save_count(db,user.id,ident,integer(data.get('version')),rows,data.get('note',''),empty)
        return redirect(f'/inventory/{inv}')
    except (csv.Error,service.InventoryError) as error:
        if isinstance(error,csv.Error):error=service.InventoryError('Formato de contagem inválido.',400)
        return render_scope(request,user,sess,db,ident,submitted=data,error=error)


@router.get('/inventory/{ident}/count-sheet.pdf')
def count_sheet(ident: int, request: Request, db: Session = Depends(database)):
    from fastapi.responses import Response
    from .commercial_pdf import document
    from .location_rules import is_floor

    user, _ = identity(request, db)
    if not user:
        return redirect('/login')
    inv = db.get(PhysicalInventory, ident)
    if inv is None:
        raise HTTPException(404)
    rows = []
    for item in service.scopes(db, ident):
        groups = json.loads(item.baseline)
        if groups:
            for group in groups:
                expected_qty = group['quantidade'] if is_floor(item.local) else ''
                rows.append((item.local, group['artigo'], group['lote'], expected_qty, ''))
        else:
            rows.append((item.local, 'Vazia', '', '', ''))
    pdf = document('IBERBAG — CONTAGEM', [inv.reference],
                   [('', ('Localização', 'Artigo', 'Lote', 'Qtd. Chão', 'Confirmar / corrigir'), rows, '', False)],
                   closing=('Data: __________________  Colaborador: __________________',))
    return Response(pdf, media_type='application/pdf', headers={'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff', 'Content-Disposition': 'inline; filename="contagem.pdf"'})


@router.get('/inventory/{ident}')
def detail(ident:int,request:Request,page:int=1,db:Session=Depends(database)):
    user,sess=identity(request,db)
    if not user:return redirect('/login')
    inv=db.get(PhysicalInventory,ident)
    if not inv:raise HTTPException(404)
    all_scopes=service.scopes(db,ident); page=max(1,page)
    grouped=defaultdict(list)
    for row in db.scalars(select(InventoryCount).join(InventoryScope).where(InventoryScope.inventory_id==ident)):
        grouped[row.scope_id].append(row)
    totals={scope.id:dict(system=sum(r['quantidade'] for r in json.loads(scope.baseline)),physical=sum(r.quantidade for r in grouped[scope.id]) if scope.counted else None,pending=any(r.pending for r in grouped[scope.id])) for scope in all_scopes}
    for scope in all_scopes:
        expected = {(row['artigo'], row['lote'], row['carga'], row.get('stacked', False)): row['quantidade']
                    for row in json.loads(scope.baseline)}
        observed = {(row.artigo, row.lote, row.carga, row.stacked): row.quantidade for row in grouped[scope.id]}
        totals[scope.id]['corrected'] = expected != observed
    summary=dict(system=sum(row['system'] for row in totals.values()),physical=sum(row['physical'] for row in totals.values()) if all(s.counted for s in all_scopes) else None)
    return render(request,'inventory_detail.html',context(request,user,sess,inv=inv,
        scopes=all_scopes[(page-1)*50:page*50],page=page,totals=totals,summary=summary,total_pages=max(1,(len(all_scopes)+49)//50),
        uncounted=sum(not scope.counted for scope in all_scopes),differences=service.differences(db,ident),
        pending_rows=[(scope,row) for scope in all_scopes for row in grouped[scope.id] if row.pending]))


@router.post('/inventory/{ident}/submit')
def submit(ident:int,request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data)
    try:
        service.submit_inventory(db,user.id,ident)
        return redirect(f'/inventory/{ident}')
    except service.InventoryError as error:return failure(request,user,sess,error)


@router.post('/inventory/{ident}/approve')
def approve(ident:int,request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=True)
    try:
        service.approve_inventory(db,user.id,ident,data.get('reason'),integer(data['compensate_order']) if data.get('compensate_order') else None)
        return redirect(f'/inventory/{ident}')
    except service.InventoryError as error:return failure(request,user,sess,error)
