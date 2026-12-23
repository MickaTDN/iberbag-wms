"""Server-rendered operational forms; synchronous handlers keep DB locks off the event loop."""
import secrets
from urllib.parse import parse_qs
from fastapi import APIRouter, Request, Depends, HTTPException
from sqlalchemy import select, func, or_
from sqlalchemy.orm import Session, undefer
from .app import database, identity, render, context, redirect, valid_csrf, forbidden
from .database import Receipt, ReceiptLine, Putaway, PendingAllocation, ReceiptDocument
from . import commercial
from . import receiving as service

router = APIRouter()


async def receiving_form(request: Request):
    if request.headers.get('content-type', '').split(';')[0] != 'application/x-www-form-urlencoded':
        raise HTTPException(400, 'Formulário inválido.')
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 65536:
            raise HTTPException(413, 'Formulário demasiado grande.')
    try:
        fields = parse_qs(body.decode('utf-8', 'strict'), keep_blank_values=True)
    except UnicodeDecodeError:
        raise HTTPException(400, 'Codificação do formulário inválida.')
    if any(len(values) != 1 for values in fields.values()):
        raise HTTPException(400, 'Campos repetidos no formulário.')
    return {key: values[0] for key, values in fields.items()}


def form_actor(request, db, data, *, require_admin=False, operational=True):
    user, sess = identity(request, db, data=data, require_admin=require_admin, operational=operational)
    if (not user or user.role not in ('admin', 'operador') or not valid_csrf(data, sess)
            or (require_admin and user.role != 'admin')):
        raise HTTPException(403, 'Operação não autorizada ou sessão/formulário inválido.')
    return user, sess


def failure(request, user, sess, error):
    return render(request, 'message.html', context(request, user, sess,
        title='Operação não confirmada', message=str(error)), error.status)


def integer(value):
    try:
        return int(value)
    except (ValueError, TypeError):
        raise service.ReceivingError('Identificador ou revisão inválidos.', 400)


@router.get('/receipts')
def receipts(request: Request, page: int = 1, db: Session = Depends(database)):
    user, sess = identity(request, db)
    if not user:
        return redirect('/login')
    page = max(1, page)
    query = select(Receipt)
    if user.role != 'admin':
        query = query.where(or_(Receipt.status == 'confirmed', Receipt.created_by == user.id))
    count = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(query.order_by(Receipt.id.desc()).offset((page - 1) * 50).limit(50)).all()
    return render(request, 'receipts.html', context(request, user, sess, rows=rows,
        page=page, total_pages=max(1, (count + 49) // 50)))


@router.get('/receipts/new')
def new_receipt(request: Request, db: Session = Depends(database)):
    user, sess = identity(request, db)
    if not user:
        return redirect('/login')
    return render(request, 'receipt_form.html', context(request, user, sess, receipt=None,
        lines=[], request_key=secrets.token_hex(16)))


@router.get('/receipts/container')
def container_receipt(request: Request, db: Session=Depends(database)):
    from .stacked import enabled

    user, sess = identity(request, db)
    if not user:
        return redirect('/login')
    if not enabled(db):
        raise HTTPException(403, 'A entrada por contentor é exclusiva de Iberbag/Ovar.')
    from .database import ContainerReceipt
    receipts = db.scalars(select(ContainerReceipt).order_by(ContainerReceipt.id.desc()).limit(50)).all()
    return render(request, 'container_receipt.html', context(
        request, user, sess, report=None, submitted={}, receipts=receipts))


@router.post('/receipts/container/preview')
def container_preview(request: Request, data: dict=Depends(receiving_form), db: Session=Depends(database)):
    from .container_receiving import preview, fingerprint
    from .stacked import enabled

    user, sess = form_actor(request, db, data, operational=False)
    if not enabled(db):
        raise HTTPException(403, 'A entrada por contentor é exclusiva de Iberbag/Ovar.')
    try:
        report = preview(data.get('reference'), data.get('single_measure', ''), data.get('mixed', ''))
    except service.ReceivingError as error:
        return failure(request, user, sess, error)
    return render(request, 'container_receipt.html', context(
        request, user, sess, report=report, submitted=data, digest=fingerprint(report), key=secrets.token_hex(16)))


@router.post('/receipts/container/confirm')
def container_confirm(request: Request, data: dict=Depends(receiving_form), db: Session=Depends(database)):
    from .container_receiving import preview, register

    user, sess = form_actor(request, db, data)
    try:
        report = preview(data.get('reference'), data.get('single_measure', ''), data.get('mixed', ''))
        ident = register(db, user.id, data.get('request_key'), report, data.get('digest'))
        return redirect(f'/receipts/container/{ident}')
    except service.ReceivingError as error:
        return failure(request, user, sess, error)


@router.get('/receipts/container/{ident}')
def container_detail(ident: int, request: Request, db: Session=Depends(database)):
    import json
    from .database import ContainerMovement, ContainerReceipt, ContainerPallet
    from .stacked import enabled

    user, sess = identity(request, db)
    if not user:
        return redirect('/login')
    if not enabled(db):
        raise HTTPException(403, 'A entrada por contentor é exclusiva de Iberbag/Ovar.')
    header = db.get(ContainerReceipt, ident)
    if not header:
        raise HTTPException(404, 'Contentor inexistente.')
    pallets = db.scalars(select(ContainerPallet).where(ContainerPallet.receipt_id == ident)
                         .order_by(ContainerPallet.ordinal)).all()
    state = {}
    observations = {}
    for move in db.scalars(select(ContainerMovement).join(ContainerPallet).where(ContainerPallet.receipt_id == ident)
                           .order_by(ContainerMovement.id)):
        if move.kind.startswith('count_'):
            observations[move.pallet_id] = move
        else:
            state[move.pallet_id] = move
    return render(request, 'container_receipt.html', context(
        request, user, sess, header=header, submitted={}, observations=observations, pallets=[
            dict(id=pallet.id, kind=pallet.kind, components=json.loads(pallet.components),
                 state=state.get(pallet.id), key=secrets.token_hex(16)) for pallet in pallets
        ]))


@router.post('/receipts/container/pallets/{ident}/move')
def container_move(ident: int, request: Request, data: dict=Depends(receiving_form), db: Session=Depends(database)):
    from .container_receiving import move

    user, sess = form_actor(request, db, data)
    try:
        receipt = move(db, user.id, data.get('request_key'), ident, data.get('kind'),
                       reason=data.get('reason'), local=data.get('local'))
        return redirect(f'/receipts/container/{receipt}')
    except service.ReceivingError as error:
        return failure(request, user, sess, error)


@router.get('/receipts/{receipt_id}/edit')
def edit_receipt(receipt_id: int, request: Request, db: Session = Depends(database)):
    user, sess = identity(request, db)
    if not user:
        return redirect('/login')
    receipt = db.get(Receipt, receipt_id)
    if not receipt or receipt.created_by != user.id or receipt.status != 'draft':
        return forbidden(request, user, sess)
    lines = db.scalars(select(ReceiptLine).where(ReceiptLine.receipt_id == receipt.id).order_by(ReceiptLine.id)).all()
    return render(request, 'receipt_form.html', context(request, user, sess, receipt=receipt,
        lines=lines, received_pairs=service.received_pairs(db, receipt.id), request_key=receipt.request_key))


@router.post('/receipts/review')
def review_receipt(request: Request, data: dict = Depends(receiving_form), db: Session = Depends(database)):
    user, sess = form_actor(request, db, data)
    try:
        rows = [(data.get(f'artigo_{i}', ''), data.get(f'lote_{i}', ''), data.get(f'quantidade_{i}', ''),
                 data.get(f'received_stacked_{i}', '')) for i in range(20)]
        rows = [row for row in rows if any(value.strip() for value in row)]
        receipt_id = service.save_receipt(db, user.id, data.get('request_key'), data.get('code'),
            data.get('received_on'), rows, integer(data['receipt_id']) if data.get('receipt_id') else None,
            integer(data['version']) if data.get('version') else None)
        return redirect(f'/receipts/{receipt_id}')
    except service.ReceivingError as error:
        return failure(request, user, sess, error)


@router.get('/receipts/{receipt_id}')
def receipt_detail(receipt_id: int, request: Request, db: Session = Depends(database)):
    user, sess = identity(request, db)
    if not user:
        return redirect('/login')
    receipt = db.get(Receipt, receipt_id)
    if not receipt or (receipt.status == 'draft' and receipt.created_by != user.id and user.role != 'admin'):
        raise HTTPException(404, 'Entrada não encontrada.')
    lines = db.scalars(select(ReceiptLine).where(ReceiptLine.receipt_id == receipt.id).order_by(ReceiptLine.id)).all()
    events = db.scalars(select(Putaway).join(ReceiptLine).where(ReceiptLine.receipt_id == receipt.id,
        Putaway.status == 'confirmed').order_by(Putaway.id)).all()
    preview=[];preview_error=None
    if receipt.status=='draft':
        try:preview=commercial.incoming_plan(db,receipt.id)
        except service.ReceivingError as error:preview_error=str(error)
    return render(request, 'receipt_detail.html', context(request, user, sess, receipt=receipt,
        lines=lines,received_pairs=service.received_pairs(db, receipt.id),preview=preview,preview_error=preview_error,allocations=commercial.allocations(db,receipt.id),document=db.get(ReceiptDocument,receipt.id),pending={line.id: service.remaining(db, line) for line in lines}, events=events))


@router.post('/receipts/{receipt_id}/confirm')
def confirm_receipt(receipt_id: int, request: Request, data: dict = Depends(receiving_form), db: Session = Depends(database)):
    user, sess = form_actor(request, db, data)
    try:
        choices = {integer(name.removeprefix('pending_order_')): integer(value)
                   for name, value in data.items() if name.startswith('pending_order_') and value}
        service.confirm_receipt(db, user.id, receipt_id, integer(data.get('version')), choices)
        return redirect(f'/receipts/{receipt_id}')
    except service.ReceivingError as error:
        return failure(request, user, sess, error)


@router.get('/putaway')
def pending_putaway(request: Request, page: int = 1, db: Session = Depends(database)):
    user, sess = identity(request, db)
    if not user:
        return redirect('/login')
    totals = select(Putaway.line_id, func.sum(Putaway.quantidade).label('placed')).where(
        Putaway.status == 'confirmed').group_by(Putaway.line_id).subquery()
    allocations=select(PendingAllocation.receipt_line_id,func.sum(PendingAllocation.quantidade).label('allocated')).group_by(PendingAllocation.receipt_line_id).subquery()
    balance = ReceiptLine.quantidade - func.coalesce(totals.c.placed, 0)-func.coalesce(allocations.c.allocated,0)
    query = select(ReceiptLine, Receipt, balance.label('pending')).options(undefer(ReceiptLine.received_stacked)).join(Receipt).outerjoin(
        totals, totals.c.line_id == ReceiptLine.id).outerjoin(allocations,allocations.c.receipt_line_id==ReceiptLine.id).where(Receipt.status == 'confirmed', balance > 0)
    count = db.scalar(select(func.count()).select_from(query.subquery()))
    page = max(1, page)
    rows = db.execute(query.order_by(Receipt.received_on, ReceiptLine.id).offset((page - 1) * 50).limit(50)).all()
    return render(request, 'putaway.html', context(request, user, sess, rows=rows, page=page,
        received_pairs={line.id for line, receipt, _ in rows if line.received_stacked},
        total_pages=max(1, (count + 49) // 50), request_keys={line.id: secrets.token_hex(16) for line, receipt, balance in rows}))


@router.post('/putaway/review')
def review_putaway(request: Request, data: dict = Depends(receiving_form), db: Session = Depends(database)):
    user, sess = form_actor(request, db, data)
    try:
        operation = service.review_putaway(db, user.id, data.get('request_key'), integer(data.get('line_id')),
            data.get('local'), data.get('quantidade'), data.get('stacked', '0'))
        return redirect(f'/putaway/{operation}')
    except service.ReceivingError as error:
        return failure(request, user, sess, error)


@router.get('/putaway/{operation_id}')
def putaway_detail(operation_id: int, request: Request, db: Session = Depends(database)):
    user, sess = identity(request, db)
    if not user:
        return redirect('/login')
    operation = db.get(Putaway, operation_id)
    from .physical_locations import shared_location
    shared=bool(operation and shared_location(db,operation.local))
    if not operation or (operation.status == 'draft' and operation.created_by != user.id and not (user.role=='admin' and shared)):
        raise HTTPException(404, 'Arrumação não encontrada.')
    line = db.get(ReceiptLine, operation.line_id)
    receipt = db.get(Receipt, line.receipt_id)
    return render(request, 'putaway_detail.html', context(request, user, sess, operation=operation,
        line=line, receipt=receipt,shared_position=shared))


@router.post('/putaway/batch/review')
def review_batch(request: Request, data: dict = Depends(receiving_form), db: Session = Depends(database)):
    user, sess = form_actor(request, db, data)
    locations = [data[f'local_{index}'].strip() for index in range(50)
                 if data.get(f'local_{index}', '').strip()]
    line_id = integer(data.get('line_id'))
    try:
        identifiers = service.review_putaway_batch(db, user.id, data.get('request_key'), line_id, locations)
    except service.ReceivingError as error:
        return render(request, 'putaway_batch.html', context(request, user, sess,
            line=db.get(ReceiptLine, line_id), locations=locations, request_key=data.get('request_key'),
            error=str(error), operations=[]), status=error.status)
    return render(request, 'putaway_batch.html', context(request, user, sess,
        operations=[db.get(Putaway, ident) for ident in identifiers]))


@router.post('/putaway/batch/confirm')
def confirm_batch(request: Request, data: dict = Depends(receiving_form), db: Session = Depends(database)):
    user, sess = form_actor(request, db, data)
    try:
        identifiers = [integer(data[f'id_{index}']) for index in range(50) if f'id_{index}' in data]
        service.confirm_putaway_batch(db, user.id, identifiers)
        return redirect('/putaway')
    except service.ReceivingError as error:
        return failure(request, user, sess, error)


@router.post('/putaway/{operation_id}/confirm')
def confirm_putaway(operation_id: int, request: Request, data: dict = Depends(receiving_form), db: Session = Depends(database)):
    user, sess = form_actor(request, db, data)
    try:
        service.confirm_putaway(db, user.id, operation_id)
        return redirect(f'/putaway/{operation_id}')
    except service.ReceivingError as error:
        return failure(request, user, sess, error)


@router.get('/receipts/{receipt_id}/document.pdf')
def receipt_pdf(receipt_id:int,request:Request,db:Session=Depends(database)):
    from fastapi.responses import Response
    user,sess=identity(request,db)
    if not user:return redirect('/login')
    receipt=db.get(Receipt,receipt_id);doc=db.get(ReceiptDocument,receipt_id)
    if not receipt or receipt.status!='confirmed' or not doc:raise HTTPException(404,'Documento não disponível.')
    return Response(doc.pdf,media_type='application/pdf',headers={'Content-Disposition':f'inline; filename="entrada-{receipt_id}.pdf"','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})


@router.post('/receipts/{receipt_id}/archive-document')
def receipt_archive(receipt_id:int,request:Request,data:dict=Depends(receiving_form),db:Session=Depends(database)):
    user,sess=form_actor(request,db,data)
    try:
        commercial.archive_legacy_receipt(db,user.id,receipt_id)
        return redirect(f'/receipts/{receipt_id}')
    except service.ReceivingError as error:return failure(request,user,sess,error)


@router.get('/putaway/{operation_id}/document.pdf')
def putaway_pdf(operation_id: int, request: Request, db: Session = Depends(database)):
    from fastapi.responses import Response
    user, sess = identity(request, db)
    if not user: return redirect('/login')
    item = db.get(Putaway, operation_id)
    if not item or item.status != 'confirmed' or not item.document_pdf:
        raise HTTPException(404, 'Documento de arrumação não disponível.')
    return Response(item.document_pdf, media_type='application/pdf', headers={
        'Content-Disposition': f'inline; filename="arrumacao-{operation_id}.pdf"',
        'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
