"""Authenticated server-side FIFO order forms; no editable stock/carga selection."""
import secrets
from datetime import date
from types import SimpleNamespace
from fastapi import APIRouter, Depends, Request, HTTPException
from sqlalchemy import select, func, or_
from sqlalchemy.orm import Session
from .app import database, identity, render, context, redirect
from .valmet_import_upload import upload_form
from .receiving import office_only
from .receiving_routes import receiving_form, form_actor, failure, integer
from .database import DispatchOrder, DispatchDocument, PreparationCompletion, PreparationCompensation, Stock
from . import dispatching as service
from . import commercial
from .database import MercadonaDestination, CommercialPreparation, DispatchLine

router = APIRouter()


def visible(db, ident, user):
    order = db.get(DispatchOrder, ident)
    if order is None or (order.status == 'draft' and order.created_by != user.id and user.role != 'admin'):
        raise HTTPException(404, 'Pedido não encontrado.')
    return order


def lot_options(db):
    from .lots import resolve
    from .database import ReceiptLine, Receipt
    known = select(Stock.lote).union(select(ReceiptLine.lote).join(Receipt).where(Receipt.status == 'confirmed'))
    options = []
    for lote in db.scalars(known.order_by('lote').limit(500)):
        try:
            artigo = resolve(db, lote)
            normal = service.availability(db, artigo, lote)
            stacked = service.availability(db, artigo, lote, True)
            options.append(dict(lote=lote, artigo=artigo, normal=normal['free'], stacked=stacked['free'],
                                label=f"{artigo} · Normais: {normal['free']} · Sobrepostas: {stacked['free']}"))
        except service.DispatchError:
            options.append(dict(lote=lote, label='Reconciliação administrativa necessária', normal=0, stacked=0))
    return options


def destinations(db):
    return db.scalars(select(MercadonaDestination).where(MercadonaDestination.active.is_(True)).order_by(MercadonaDestination.sort_order,MercadonaDestination.name)).all()


@router.get('/dispatches')
def index(request: Request, page: int = 1, customer: str = '', destination: str = '', channel: str = '', db: Session = Depends(database)):
    user, sess = identity(request, db)
    if not user: return redirect('/login')
    query = select(DispatchOrder).outerjoin(CommercialPreparation).where(or_(DispatchOrder.status != 'draft', DispatchOrder.created_by == user.id))
    if customer:query=query.where(CommercialPreparation.customer.ilike('%'+customer+'%'))
    if channel in ('normal','mercadona'):query=query.where(CommercialPreparation.channel==channel)
    if destination:query=query.where(DispatchOrder.id.in_(select(DispatchLine.order_id).where(DispatchLine.destination==destination)))
    count = db.scalar(select(func.count()).select_from(query.subquery()))
    page = max(1, min(page, 100000))
    orders = db.scalars(query.order_by(DispatchOrder.id.desc()).offset((page - 1) * 50).limit(50)).all()
    return render(request, 'dispatches.html', context(request, user, sess, orders=orders,
        page=page, total_pages=max(1, (count + 49) // 50),customer=customer,destination=destination,channel=channel,commercial={o.id:commercial.context(db,o.id) for o in orders}))


@router.get('/dispatches/new')
def new(request: Request, channel: str = 'normal', db: Session = Depends(database)):
    user, sess = identity(request, db)
    if not user: return redirect('/login')
    if user.role != 'admin' and office_only(db): raise HTTPException(403, 'Operação reservada ao escritório.')
    return render(request, 'dispatch_form.html', context(request, user, sess, order=None, lines=[], request_key=secrets.token_hex(16),lot_options=lot_options(db),commercial=None,channel=channel if channel in ('normal','mercadona') else 'normal',destinations=destinations(db)))


@router.post('/dispatches/save')
def save(request: Request, data: dict = Depends(receiving_form), db: Session = Depends(database)):
    user, sess = form_actor(request, db, data, administrative=True)
    channel = data.get('channel')
    rows = [(data.get(f'lote_{i}', ''), data.get(f'quantidade_{i}', ''),
             data.get(f'destination_{i}', ''), data.get(f'stacked_{i}', '0'), data.get(f'artigo_sem_lote_{i}', '')) for i in range(20)]
    rows = [row for row in rows if row[0].strip() or row[1].strip() not in ('', '1') or row[3] != '0' or row[4].strip()]
    order = None
    try:
        if data.get('order_id'):
            order = visible(db, integer(data['order_id']), user)
        loading = data.get('loading_date')
        try:
            loading_date = date.fromisoformat(loading) if loading is not None else None
        except ValueError:
            raise service.DispatchError('Indicar uma data de carregamento válida.', 400)
        ident = commercial.save_preparation(
            db, user.id, data.get('request_key'), data.get('reference') or None,
            data.get('customer'), channel, rows, order.id if order else None,
            integer(data['version']) if data.get('version') else None,
            carrier=data.get('carrier') if channel == 'normal' else None,
            loading_date=loading_date, review=data.get('action') == 'review')
        return redirect(f'/dispatches/{ident}')
    except service.DispatchError as error:
        submitted = SimpleNamespace(customer=data.get('customer'), carrier=data.get('carrier'),
                                    loading_date=data.get('loading_date'))
        return render(request, 'dispatch_form.html', context(request, user, sess,
            order=order, lines=[SimpleNamespace(lote=l, quantidade=q, destination=d, stacked=t=='1', artigo=a)
                                for l,q,d,t,a in rows],
            request_key=data.get('request_key'), lot_options=lot_options(db), commercial=submitted,
            channel=channel, destinations=destinations(db), form_error=str(error),
            submitted_version=data.get('version')), status=error.status)


@router.post('/dispatches/mercadona/import')
def import_mercadona(request: Request, data: dict = Depends(upload_form), db: Session = Depends(database)):
    from .mercadona_excel import read_table

    user, sess = form_actor(request, db, data, administrative=True)
    try:
        rows = [SimpleNamespace(lote=lot, quantidade=qty, destination=dest, stacked=False)
                for lot, qty, dest in read_table(data['excel'])]
        error = None
    except ValueError as exc:
        rows, error = [], str(exc)
    return render(request, 'dispatch_form.html', context(request, user, sess, order=None,
        lines=rows, request_key=data.get('request_key'), lot_options=lot_options(db), commercial=None,
        channel='mercadona', destinations=destinations(db), form_error=error), status=400 if error else 200)


@router.get('/dispatches/{ident}/edit')
def edit(ident: int, request: Request, db: Session = Depends(database)):
    user, sess = identity(request, db)
    if not user: return redirect('/login')
    if user.role != 'admin' and office_only(db): raise HTTPException(403, 'Operação reservada ao escritório.')
    order = visible(db, ident, user)
    if not order.office: raise HTTPException(409,'Pedido legado: cancelar administrativamente e recriar uma preparação por lote.')
    if order.status != 'draft' or order.created_by != user.id: raise HTTPException(403)
    return render(request, 'dispatch_form.html', context(request, user, sess, order=order,
        lines=service.lines(db, ident), request_key=order.request_key,lot_options=lot_options(db),commercial=commercial.context(db,ident),channel=commercial.context(db,ident).channel if commercial.context(db,ident) else 'normal',destinations=destinations(db)))


@router.get('/dispatches/{ident}')
def detail(ident: int, request: Request, db: Session = Depends(database)):
    user, sess = identity(request, db)
    if not user: return redirect('/login')
    return render_detail(request, db, user, sess, ident)


def render_detail(request, db, user, sess, ident, error=None):
    order = visible(db, ident, user)
    lines = service.lines(db, ident)
    return render(request, 'office_detail.html' if order.office else 'dispatch_detail.html', context(request, user, sess, order=order, lines=lines,
        commercial=commercial.context(db,ident),prepared={l.id:commercial.line_prepared(db,l.id) for l in lines},
        incident_key=secrets.token_hex(16), document=db.get(DispatchDocument,order.id), completion=db.get(PreparationCompletion,order.id), compensation=db.get(PreparationCompensation,order.id),
        picks=service.picks(db, ident), by_line={l.id: l for l in lines},
        available={l.id: service.availability(db, l.artigo, l.lote, l.stacked) for l in lines},
        form_error=str(error) if error else None), status=error.status if error else 200)


@router.post('/dispatches/{ident}/review')
def review(ident: int, request: Request, data: dict = Depends(receiving_form), db: Session = Depends(database)):
    user, sess = form_actor(request, db, data, administrative=True)
    try:
        order = visible(db,ident,user)
        if not order.office: raise HTTPException(409,'Pedido legado: cancelar administrativamente e recriar a preparação.')
        method = service.review_preparation
        method(db, user.id, ident, integer(data.get('version')), typed_selection=True)
        return redirect(f'/dispatches/{ident}')
    except service.DispatchError as error: return render_detail(request, db, user, sess, ident, error)


@router.post('/dispatches/{ident}/check')
def check(ident: int, request: Request, data: dict = Depends(receiving_form), db: Session = Depends(database)):
    user, sess = form_actor(request, db, data, administrative=True)
    raise HTTPException(409,'A confirmação da preparação é feita no escritório; não existe segundo passo de recolha. Resolver pedidos legados administrativamente.')


@router.post('/dispatches/{ident}/confirm')
def confirm(ident: int, request: Request, data: dict = Depends(receiving_form), db: Session = Depends(database)):
    user, sess = form_actor(request, db, data, administrative=True)
    try:
        order = visible(db,ident,user)
        if not order.office: raise HTTPException(409,'Pedido legado: resolver/cancelar administrativamente; não retomar recolha antiga.')
        method = service.confirm_preparation
        method(db, user.id, ident)
        return redirect(f'/dispatches/{ident}')
    except service.DispatchError as error: return render_detail(request, db, user, sess, ident, error)


@router.get('/dispatches/{ident}/document.pdf')
def document_pdf(ident: int, request: Request, db: Session = Depends(database)):
    from fastapi.responses import Response
    user, sess = identity(request,db)
    if not user: return redirect('/login')
    order = visible(db,ident,user)
    doc = db.get(DispatchDocument,ident)
    if order.status!='confirmed' or doc is None: raise HTTPException(404,'Documento não disponível para este pedido.')
    return Response(doc.pdf,media_type='application/pdf',headers={'Content-Disposition':f'inline; filename="preparacao-{ident}.pdf"','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})


@router.post('/dispatches/{ident}/cancel')
def cancel(ident: int, request: Request, data: dict = Depends(receiving_form), db: Session = Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=True)
    try:
        service.cancel_order(db,user.id,ident,data.get('reason'),data.get('returned')=='1')
        return redirect(f'/dispatches/{ident}')
    except service.DispatchError as error: return failure(request,user,sess,error)


@router.post('/dispatches/{ident}/archive-document')
def archive_legacy(ident:int,request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data,administrative=True)
    try:
        service.archive_legacy_document(db,user.id,ident)
        return redirect(f'/dispatches/{ident}')
    except service.DispatchError as error:return failure(request,user,sess,error)
