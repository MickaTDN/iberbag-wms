"""Authenticated office screens for commercial pending and documentary compositions."""
from datetime import date
import json
import secrets
from fastapi import APIRouter, Request, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session
from .app import database,identity,render,context,redirect
from .receiving_routes import receiving_form,form_actor,failure,integer
from .database import MercadonaDestination,AllocationCollection,IncompleteComposition,IberbagDispatchNumber
from . import commercial as service, iberbag_allocations, iberbag_discount_proofs, iberbag_loading
from .receiving import ReceivingError

router=APIRouter()


@router.get('/pending')
def pending(request:Request,page:int=1,customer:str='',lote:str='',reference:str='',state:str='all',db:Session=Depends(database)):
    user,sess=identity(request,db)
    if not user:return redirect('/login')
    rows=[]
    phase_two=iberbag_loading.available(db)
    pending_rows=service.pending_rows(db,include_date=phase_two)
    decisions=iberbag_loading.pending_decisions(db,[item.id for item,*_ in pending_rows])
    revised_lots=service.revised_pending_lots(db,[item.id for item,*_ in pending_rows])
    order_ids={order.id for _,_,order,_ in pending_rows}
    numbers={row.order_id:row for row in db.scalars(select(IberbagDispatchNumber).where(
        IberbagDispatchNumber.order_id.in_(order_ids)))} if phase_two and order_ids else {}
    for item,line,order,info in pending_rows:
        done=service.satisfied(db,item.id)
        decision=decisions.get(item.id)
        cancelled=bool(decision and decision.kind=='cancel')
        loading_date=(decision.loading_date if decision and not cancelled else info.loading_date) if phase_two else None
        balance=0 if cancelled else item.quantidade-done
        if customer and customer.casefold() not in info.customer.casefold():continue
        effective_lot=revised_lots.get(item.id,line.lote)
        if lote and lote!=effective_lot:continue
        issued=numbers.get(order.id)
        original=issued.customer_reference if issued else order.reference
        if reference and not any(reference.casefold() in ref.casefold() for ref in (original,order.reference)):continue
        if state=='open' and balance==0:continue
        rows.append(dict(item=item,line=line,order=order,info=info,done=done,balance=balance,decision=decision,
                         cancelled=cancelled,loading_date=loading_date,original_reference=original,key=secrets.token_hex(16),
                         effective_lot=effective_lot))
    total_pages=max(1,(len(rows)+49)//50);page=max(1,min(page,total_pages))
    return render(request,'customer_pending.html',context(request,user,sess,rows=rows[(page-1)*50:page*50],
        page=page,total_pages=total_pages,customer=customer,lote=lote,reference=reference,state=state,phase_two=phase_two))


@router.get('/pending/allocations')
def allocations(request:Request,page:int=1,db:Session=Depends(database)):
    user,sess=identity(request,db)
    if not user:return redirect('/login')
    rows=list(reversed(service.allocations(db)));total_pages=max(1,(len(rows)+49)//50);page=max(1,min(page,total_pages))
    selected=rows[(page-1)*50:page*50]
    return render(request,'customer_allocations.html',context(request,user,sess,rows=selected,page=page,total_pages=total_pages,
        collections={item.id:db.get(AllocationCollection,item.id) for item,*_ in selected},
        physical=iberbag_allocations.available(db)))


@router.get('/pending/allocations/{ident}')
def allocation_detail(ident:int,request:Request,db:Session=Depends(database)):
    user,sess=identity(request,db)
    if not user:return redirect('/login')
    try:
        detail=iberbag_allocations.description(db,ident)
    except ReceivingError as error:
        return failure(request,user,sess,error)
    return render(request,'iberbag_allocation.html',context(request,user,sess,detail=detail))


@router.post('/pending/allocations/{ident}/review')
def allocation_review(ident:int,request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=data.get('kind') in iberbag_allocations.OFFICE)
    try:
        detail,values,digest=iberbag_allocations.review(db,user,ident,data)
        # Send only the fields used for confirmation, plus the digest of the reviewed state.
        inputs={name:data[name] for name in (
            'kind','source','source_pending','destination','target_pending','quantity','reason',
            'occurrence_id','article','lot','load','position','stacked','observed_quantity','reference'
        ) if name in data}
        return render(request,'iberbag_allocation.html',context(request,user,sess,detail=detail,
            review=values, proof=json.loads(values['evidence']), inputs=inputs, digest=digest, key=secrets.token_hex(16)))
    except ReceivingError as error:
        return failure(request,user,sess,error)


@router.post('/pending/allocations/{ident}/confirm')
def allocation_confirm(ident:int,request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=data.get('kind') in iberbag_allocations.OFFICE)
    try:
        iberbag_allocations.confirm(db,user.id,ident,data.get('request_key'),data,data.get('digest'))
        return redirect(f'/pending/allocations/{ident}')
    except ReceivingError as error:
        return failure(request,user,sess,error)


@router.get('/pending/proof/{kind}/{ident}')
def discount_detail(kind:str,ident:int,request:Request,db:Session=Depends(database)):
    user,sess=identity(request,db)
    if not user:return redirect('/login')
    try:
        detail=iberbag_discount_proofs.describe(db,user,kind,ident)
        return render(request,'iberbag_discount_proof.html',context(request,user,sess,detail=detail,kind=kind))
    except ReceivingError as error:
        return failure(request,user,sess,error)


@router.post('/pending/proof/{kind}/{ident}/review')
def discount_review(kind:str,ident:int,request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=True)
    try:
        reason,proof=iberbag_discount_proofs.values(data)
        detail,_,digest=iberbag_discount_proofs.reviewed(db,user,kind,ident,reason,proof)
        inputs={name:data[name] for name in ('article','lot','load','position','stacked','quantity','reason','reference') if name in data}
        return render(request,'iberbag_discount_proof.html',context(request,user,sess,detail=detail,kind=kind,
            inputs=inputs,digest=digest,key=secrets.token_hex(16)))
    except ReceivingError as error:
        return failure(request,user,sess,error)


@router.post('/pending/proof/{kind}/{ident}/confirm')
def discount_confirm(kind:str,ident:int,request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=True)
    try:
        iberbag_discount_proofs.confirm(db,user.id,kind,ident,data.get('request_key'),data,data.get('digest'))
        return redirect('/inventory/incidents' if kind=='incident' else '/pending/allocations')
    except ReceivingError as error:
        return failure(request,user,sess,error)


@router.post('/pending/allocations/{ident}/collect')
def collection(ident:int,request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=True)
    try:
        service.record_collection(db,user.id,ident,data.get('reason'),key=data.get('request_key'),
                                  data=data,digest=data.get('digest'))
        return redirect('/pending/allocations')
    except ReceivingError as error:return failure(request,user,sess,error)


@router.get('/settings/mercadona')
def destinations(request:Request,db:Session=Depends(database)):
    user,sess=identity(request,db)
    if not user:return redirect('/login')
    if user.role!='admin':raise HTTPException(403,'Só Administrador pode configurar destinos.')
    rows=db.scalars(select(MercadonaDestination).order_by(MercadonaDestination.sort_order,MercadonaDestination.name)).all()
    return render(request,'mercadona_destinations.html',context(request,user,sess,rows=rows))


@router.post('/settings/mercadona')
def destination_save(request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=True)
    try:
        service.save_destination(db,user.id,data.get('name'),data.get('sort_order'),data.get('active')=='1',data.get('highlighted')=='1',
            integer(data['ident']) if data.get('ident') else None)
        return redirect('/settings/mercadona')
    except ReceivingError as error:return failure(request,user,sess,error)


@router.get('/compositions')
def compositions(request:Request,page:int=1,db:Session=Depends(database)):
    user,sess=identity(request,db)
    if not user:return redirect('/login')
    page=max(1,min(page,100000))
    rows=db.scalars(select(IncompleteComposition).order_by(IncompleteComposition.id.desc()).offset((page-1)*50).limit(51)).all()
    return render(request,'compositions.html',context(request,user,sess,rows=rows[:50],more=len(rows)>50,page=page,
        components={r.id:json.loads(r.components) for r in rows},request_key=secrets.token_hex(16)))


@router.post('/compositions')
def composition_save(request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data)
    try:
        rows=[]
        for raw in data.get('components','').splitlines():
            if not raw.strip():continue
            parts=raw.split(';')
            if len(parts)!=2:raise ReceivingError('Usar medida;caixas, uma medida por linha.',400)
            rows.append(tuple(p.strip() for p in parts))
        service.save_composition(db,user.id,data.get('request_key'),data.get('reference'),rows,data.get('observation'),
            integer(data['receipt_line_id']) if data.get('receipt_line_id') else None)
        return redirect('/compositions')
    except ReceivingError as error:return failure(request,user,sess,error)


@router.post('/pending/{ident}/decisions')
def pending_decision(ident: int, request: Request, data: dict=Depends(receiving_form),
                     db: Session=Depends(database)):
    user, sess = form_actor(request,db,data,require_admin=True)
    try:
        kind = data.get('kind')
        when = date.fromisoformat(data.get('loading_date','')) if kind=='date' else None
        iberbag_loading.decide_pending(db,user.id,ident,integer(data.get('version')),data.get('request_key'),
                                       kind,data.get('reason'),when)
        return redirect('/pending')
    except ReceivingError as error:
        return failure(request,user,sess,error)
    except ValueError:
        return failure(request,user,sess,ReceivingError('Indicar uma data de carregamento válida.',400))
