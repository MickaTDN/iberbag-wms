"""Authenticated server-side FIFO order forms; no editable stock/carga selection."""
import secrets
import json
from datetime import date
from types import SimpleNamespace
from fastapi import APIRouter, Depends, Request, HTTPException
from sqlalchemy import select, func, or_
from sqlalchemy.orm import Session
from .app import database, identity, render, context, redirect
from .valmet_import_upload import upload_form
from .receiving import ReceivingError, office_only
from .receiving_routes import receiving_form, form_actor, failure, integer
from .database import DispatchOrder, DispatchDocument, PreparationCompletion, PreparationCompensation, Stock
from . import dispatching as service
from . import commercial, dispatch_numbering, iberbag_loading, iberbag_dispatch_revisions as revisions
from .database import IberbagDispatchRevision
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


async def mercadona_revision_form(request: Request):
    from .valmet_import_upload import parse_upload
    return await parse_upload(request,extra_fields=('version',))


@router.post('/dispatches/{ident}/mercadona/review-excel')
def review_mercadona_excel(ident: int, request: Request,
                           data: dict=Depends(mercadona_revision_form), db: Session=Depends(database)):
    from .mercadona_excel import read_table

    user,sess=form_actor(request,db,data,administrative=True)
    order=visible(db,ident,user)
    info=commercial.context(db,ident)
    if not iberbag_loading.available(db) or not info or info.channel!='mercadona' or order.created_by!=user.id:
        raise HTTPException(403,'A revisão Excel é reservada ao autor do rascunho Mercadona Iberbag.')
    try:
        if order.status!='draft' or order.version!=integer(data.get('version')) or order.request_key!=data.get('request_key'):
            raise service.DispatchError('O rascunho mudou. Reabrir antes de rever o Excel.')
        existing={}
        for line in service.lines(db,ident):
            key=line.lote,line.destination
            if key in existing or not line.lote:
                raise service.DispatchError('Existem linhas cuja identidade ou tipo requer revisão manual.')
            existing[key]=line
        replacements={}
        for lot,quantity,destination in read_table(data['excel']):
            key=lot,destination
            if key in replacements:
                raise service.DispatchError('Agrupar as linhas repetidas no Excel antes da revisão.')
            previous=existing.get(key)
            replacements[key]=SimpleNamespace(lote=lot,quantidade=int(quantity),destination=destination,
                                               stacked=bool(previous and previous.stacked))
        changes=[]
        for key in sorted(existing.keys()|replacements.keys()):
            old=existing[key].quantidade if key in existing else 0
            new=replacements[key].quantidade if key in replacements else 0
            if old!=new:
                changes.append((*key,old,new))
    except service.DispatchError as error:
        return failure(request,user,sess,error)
    except ValueError as error:
        return failure(request,user,sess,service.DispatchError(str(error),400))
    return render(request,'dispatch_form.html',context(request,user,sess,order=order,
        lines=list(replacements.values()), request_key=order.request_key, lot_options=lot_options(db),
        commercial=info,channel='mercadona',destinations=destinations(db),excel_changes=changes,
        mercadona_draft_revision=True))


@router.get('/dispatches/{ident}/edit')
def edit(ident: int, request: Request, db: Session = Depends(database)):
    user, sess = identity(request, db)
    if not user: return redirect('/login')
    if user.role != 'admin' and office_only(db): raise HTTPException(403, 'Operação reservada ao escritório.')
    order = visible(db, ident, user)
    if not order.office: raise HTTPException(409,'Pedido legado: cancelar administrativamente e recriar uma preparação por lote.')
    if order.status != 'draft' or order.created_by != user.id: raise HTTPException(403)
    return render(request, 'dispatch_form.html', context(request, user, sess, order=order,
        lines=service.lines(db, ident), request_key=order.request_key,lot_options=lot_options(db),commercial=commercial.context(db,ident),mercadona_draft_revision=iberbag_loading.available(db), channel=commercial.context(db,ident).channel if commercial.context(db,ident) else 'normal',destinations=destinations(db)))


@router.get('/dispatches/numbering')
def dispatch_sequence(request: Request, db: Session=Depends(database)):
    from .database import IberbagDispatchSeed, now_utc
    user,sess=identity(request,db)
    if not user:
        return redirect('/login')
    if user.role!='admin' or not iberbag_loading.available(db):
        raise HTTPException(403,'A numeração é configuração do escritório Iberbag/Ovar.')
    seeds=db.scalars(select(IberbagDispatchSeed).order_by(IberbagDispatchSeed.year.desc())).all()
    return render(request,'dispatch_numbering.html',context(request,user,sess,seeds=seeds,year=now_utc().year))


@router.post('/dispatches/numbering')
def initialize_dispatch_sequence(request: Request,data: dict=Depends(receiving_form),db: Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=True)
    try:
        dispatch_numbering.initialize(db,user.id,integer(data.get('year')),integer(data.get('first_number')),data.get('reason'))
        return redirect('/dispatches/numbering')
    except service.DispatchError as error:
        return failure(request,user,sess,error)


@router.get('/dispatches/{ident}')
def detail(ident: int, request: Request, db: Session = Depends(database)):
    user, sess = identity(request, db)
    if not user: return redirect('/login')
    return render_detail(request, db, user, sess, ident)


def render_detail(request, db, user, sess, ident, error=None):
    order = visible(db, ident, user)
    if revisions.latest(db,ident):
        return redirect(f'/dispatches/{ident}/revision')
    lines = service.lines(db, ident)
    plan = service.picks(db,ident)
    loading = iberbag_loading.state(db,ident)
    from .inventorying import clock
    incidents=iberbag_loading.open_incidents(db,plan) if loading else []
    positions={pick.id:clock(db,pick.local) for pick in plan} if incidents and user.role=='admin' else {}
    return render(request, 'office_detail.html' if order.office else 'dispatch_detail.html', context(request, user, sess, order=order, lines=lines,
        commercial=commercial.context(db,ident),prepared={l.id:commercial.line_prepared(db,l.id) for l in lines},
        incident_key=secrets.token_hex(16), document=db.get(DispatchDocument,order.id), completion=db.get(PreparationCompletion,order.id), compensation=db.get(PreparationCompensation,order.id),
        picks=plan, loading=loading, loading_incidents=incidents, proof_clocks=positions, numbering_available=iberbag_loading.available(db), loading_key=secrets.token_hex(16),
        collected=iberbag_loading.collections(db,plan) if loading else {},
        preparation_digest=service.preparation_digest(db,order) if iberbag_loading.available(db) else None,
        by_line={l.id: l for l in lines},
        available={l.id: service.availability(db, l.artigo, l.lote, l.stacked) for l in lines},
        can_revise=bool(loading and order.office and revisions.available(db)),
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
        method(db, user.id, ident, preview_digest=data.get('preview_digest'))
        return redirect(f'/dispatches/{ident}')
    except service.DispatchError as error: return render_detail(request, db, user, sess, ident, error)


@router.get('/dispatches/{ident}/document.pdf')
def document_pdf(ident: int, request: Request, revision: int | None = None, db: Session = Depends(database)):
    from fastapi.responses import Response
    user, sess = identity(request,db)
    if not user: return redirect('/login')
    order = visible(db,ident,user)
    doc = db.get(DispatchDocument,ident)
    if order.status!='confirmed' or doc is None: raise HTTPException(404,'Documento não disponível para este pedido.')
    if revision!=0 and revisions.available(db):
        query=select(IberbagDispatchRevision).where(IberbagDispatchRevision.order_id==ident,
            IberbagDispatchRevision.number.is_not(None))
        if revision is not None:
            query=query.where(IberbagDispatchRevision.number==revision)
        current=db.scalar(query.order_by(IberbagDispatchRevision.number.desc()).limit(1))
        if current:
            doc=current
    if revision not in (None,0) and isinstance(doc,DispatchDocument):
        raise HTTPException(404,'Revisão do documento inexistente.')
    suffix=f'-r{doc.number}' if isinstance(doc,IberbagDispatchRevision) else ''
    return Response(doc.pdf,media_type='application/pdf',headers={'Content-Disposition':f'inline; filename="preparacao-{ident}{suffix}.pdf"','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})


def revision_page(request,db,user,sess,ident,plan=None,command=None):
    view=plan['view'] if plan else revisions.describe(db,ident)
    documents=db.scalars(select(IberbagDispatchRevision).where(IberbagDispatchRevision.order_id==ident,
        IberbagDispatchRevision.number.is_not(None)).order_by(IberbagDispatchRevision.number.desc())).all()
    return render(request,'dispatch_revision.html',context(request,user,sess,view=view,documents=documents,
        plan=plan,command=command,key=secrets.token_hex(16)))


@router.get('/dispatches/{ident}/revision')
def revision_detail(ident: int, request: Request, db: Session = Depends(database)):
    user,sess=identity(request,db)
    if not user:
        return redirect('/login')
    visible(db,ident,user)
    try:
        return revision_page(request,db,user,sess,ident)
    except ReceivingError as error:
        return failure(request,user,sess,error)


@router.post('/dispatches/{ident}/revision/review')
def revision_review(ident: int,request: Request,data: dict=Depends(receiving_form),db: Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=data.get('kind') in revisions.OFFICE)
    visible(db,ident,user)
    try:
        group_fields=('quantity','location','outcome','evidence','pending_lot')
        moves=[dict(group=name[5:],kind=value,**{field:data.get(f'{field}.{name[5:]}') for field in group_fields})
               for name,value in data.items() if name.startswith('move.') and value]
        additions=[dict(line=data.get(f'line.{i}'),lot=data.get(f'lot.{i}'),quantity=data.get(f'add.{i}'))
                   for i in range(1,5) if data.get(f'add.{i}') or data.get(f'lot.{i}')]
        command=revisions.normalize(data.get('kind'),data.get('reason'),data.get('physical')=='1',moves,additions)
        plan=revisions.review(db,user,ident,command)
        return revision_page(request,db,user,sess,ident,plan,json.dumps(command,ensure_ascii=False))
    except ReceivingError as error:
        return failure(request,user,sess,error)


@router.post('/dispatches/{ident}/revision/confirm')
def revision_confirm(ident: int,request: Request,data: dict=Depends(receiving_form),db: Session=Depends(database)):
    user,sess=form_actor(request,db,data)
    visible(db,ident,user)
    try:
        if data.get('accepted')!='1':
            raise ReceivingError('A confirmação explícita da revisão é obrigatória.')
        try:
            raw=json.loads(data.get('command',''))
            command=revisions.normalize(raw['kind'],raw['reason'],raw['physical'],raw['moves'],raw['additions'])
        except (ValueError,TypeError,KeyError,AttributeError) as error:
            raise ReceivingError('Comando de revisão inválido.',400) from error
        if command['kind'] in revisions.OFFICE and user.role!='admin':
            raise HTTPException(403,'Decisão reservada ao escritório Iberbag/Ovar.')
        revisions.confirm(db,user.id,ident,data.get('key'),command,data.get('digest'))
        return redirect(f'/dispatches/{ident}/revision')
    except ReceivingError as error:
        return failure(request,user,sess,error)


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


@router.post('/dispatches/{ident}/picks/{pick_id}/collect')
def collect_pick(ident: int, pick_id: int, request: Request,
                 data: dict=Depends(receiving_form), db: Session=Depends(database)):
    user, sess = form_actor(request,db,data)
    try:
        if data.get('physically_collected')!='1':
            raise service.DispatchError('Confirmar a recolha física integral do grupo.',400)
        iberbag_loading.collect_pick(db,user.id,ident,pick_id,data.get('reason'))
        return redirect(f'/dispatches/{ident}')
    except service.DispatchError as error:
        return render_detail(request,db,user,sess,ident,error)


@router.post('/dispatches/{ident}/loading')
def loading(ident: int, request: Request, data: dict=Depends(receiving_form), db: Session=Depends(database)):
    kind=data.get('kind')
    user, sess = form_actor(request,db,data,require_admin=kind=='reopened')
    try:
        iberbag_loading.loading_action(db,user.id,ident,integer(data.get('version')),data.get('request_key'),
            kind,data.get('reason'),physical=data.get('truck_present' if kind=='reopened' else 'truck_ready')=='1')
        return redirect(f'/dispatches/{ident}')
    except service.DispatchError as error:
        return render_detail(request,db,user,sess,ident,error)




@router.post('/dispatches/{ident}/incidents/{incident_id}/verify')
def verify_dispatch_incident(ident: int, incident_id: int, request: Request,
                             data: dict=Depends(receiving_form), db: Session=Depends(database)):
    user,sess=form_actor(request,db,data,require_admin=True)
    try:
        if data.get('physically_verified')!='1' or data.get('stacked') not in ('0','1'):
            raise service.DispatchError('Confirmar a presença física do grupo e indicar o tipo.',400)
        observed = (data.get('article'), data.get('lot'), data.get('load'), data.get('location'),
                    data.get('stacked')=='1', integer(data.get('quantity')))
        iberbag_loading.verify_pick_incident(db,user.id,ident,incident_id,integer(data.get('position_clock')),
                                            observed,data.get('reason'))
        return redirect(f'/dispatches/{ident}')
    except service.DispatchError as error:
        return render_detail(request,db,user,sess,ident,error)
