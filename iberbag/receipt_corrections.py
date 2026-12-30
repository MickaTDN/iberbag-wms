"""Compensating Iberbag receipt revisions under the existing stock lock."""
import hashlib
import json
from types import SimpleNamespace

from sqlalchemy import case, func, inspect, or_, select

from . import commercial, lots, physical_locations
from .database import (
    Audit, DispatchLine, DispatchOrder, DispatchPick, Location, LotResolution, Putaway, Receipt,
    ReceiptCorrection, ReceiptCorrectionDocument, ReceiptDocument, ReceiptLine, Stock,
    StockTransfer, context_id, now_utc,
)
from .receiving import MAX_INT, ReceivingError, office_only, operation, quantity, remaining, request_key, required, required_note


def available(db):
    if context_id(db) != 1:
        return False
    if 'receipt_corrections_available' not in db.info:
        db.info['receipt_corrections_available'] = inspect(db.connection()).has_table('receipt_corrections')
    return db.info['receipt_corrections_available']


def latest(db, receipt_id):
    if not available(db):
        return None
    return db.scalar(select(ReceiptCorrection).where(ReceiptCorrection.receipt_id == receipt_id,
                     ReceiptCorrection.revision.is_not(None)).order_by(ReceiptCorrection.revision.desc()).limit(1))


def version(db, receipt_id):
    event = latest(db, receipt_id)
    return event.revision if event else 0


def pending_delta(db, line_id):
    if not available(db):
        return 0
    return db.scalar(select(pending_delta_expression(line_id, context_id(db))))


def pending_delta_expression(line, scope):
    event = ReceiptCorrection.__table__.c
    outgoing = case(((event.line_id == line) & event.stock_id.is_(None),
                    case((event.kind == 'increase', event.quantity), else_=-event.quantity)), else_=0)
    incoming = case((event.target_line_id == line,
                    case((event.stock_id.is_(None),event.quantity),else_=0)
                    - case((event.target_created,event.quantity),else_=0)),else_=0)
    return select(func.coalesce(func.sum(outgoing + incoming),0)).where(
        event.context_id == scope, event.revision.is_not(None),
        or_(event.line_id == line, event.target_line_id == line)
    ).scalar_subquery()


def effective_quantity(db, line):
    if not available(db):
        return line.quantidade
    event = ReceiptCorrection
    incoming = case((event.target_line_id == line.id,
                    event.quantity - case((event.target_created, event.quantity), else_=0)), else_=0)
    outgoing = case((event.line_id == line.id,
                    case((event.kind == 'increase', event.quantity), else_=-event.quantity)), else_=0)
    return line.quantidade + db.scalar(select(func.coalesce(func.sum(incoming + outgoing),0)).where(
        event.revision.is_not(None), or_(event.line_id == line.id, event.target_line_id == line.id)))


def confirmed_picks(db, stock_id):
    return db.scalars(select(DispatchOrder).join(DispatchLine).join(DispatchPick).where(
        DispatchPick.stock_id == stock_id, DispatchOrder.status == 'confirmed').distinct()).all()


def check_stock(db, receipt, line, ident, requested):
    row = db.get(Stock, ident)
    if not row or (row.carga, row.artigo, row.lote) != (receipt.code, line.artigo, line.lote):
        raise ReceivingError('A localização selecionada não pertence ao grupo e à carga desta entrada.')
    if row.stacked != line.received_stacked:
        # Legacy lines may have been classified at putaway. Require a recorded
        # link instead of assuming that every balance of the lot has both types.
        if line.received_stacked or not row.stacked or not db.scalar(select(Putaway.id).where(
            Putaway.line_id == line.id, Putaway.stock_id == row.id, Putaway.stacked.is_(True),
            Putaway.status == 'confirmed').limit(1)):
            raise ReceivingError('O tipo de palete na posição não está comprovado para esta linha.')
    if confirmed_picks(db, row.id):
        return row, 'A preparação confirmada já descontou unidades deste grupo. Exige reconciliação documental e física.'
    if row.quantidade < requested:
        raise ReceivingError('A posição comprovada já não contém a quantidade indicada.')
    location = db.scalar(select(Location).where(Location.codigo == row.local, Location.active.is_(True)))
    if not location:
        raise ReceivingError('A posição não está ativa no catálogo. Reconciliar a localização antes de corrigir.')
    if location.capacidade is not None:
        occupied = db.scalar(select(func.sum(Stock.quantidade)).where(Stock.local == row.local))
        if occupied > location.capacidade:
            raise ReceivingError('A ocupação da posição diverge da capacidade. Reconciliar antes de corrigir.')
    from .inventorying import protect_reservations
    protect_reservations(db, row.artigo, row.lote)
    if db.scalar(select(StockTransfer.id).where(StockTransfer.source_stock_id == row.id,
                                               StockTransfer.status == 'draft').limit(1)):
        raise ReceivingError('O grupo tem transferência pendente. Resolver antes da correção.')
    return row, None


def correct_lot_binding(db, source, receipt, article, lot, units, stock, actor, evidence):
    if lot != source.lote or article == source.artigo:
        lots.assert_lot(db, lot, article)
        lots.resolve(db, lot, required=False)
        return
    known = lots.articles(db, lot)
    previous = db.scalar(select(LotResolution).where(LotResolution.lote == lot)
                         .order_by(LotResolution.id.desc()).limit(1))
    # An article-only correction for a lot must replace ALL units of the old
    # binding, and cannot reinterpret somebody else's historical movement.
    older = db.scalars(select(ReceiptLine).join(Receipt).where(ReceiptLine.lote == lot,
                  ReceiptLine.artigo != article, Receipt.status == 'confirmed', ReceiptLine.id != source.id)).all()
    other_balance = db.scalar(select(Stock.id).where(Stock.lote == lot, Stock.quantidade > 0,
                        Stock.artigo != article, Stock.id != (stock.id if stock else 0)).limit(1))
    commercial_use = db.scalar(select(DispatchLine.id).join(DispatchOrder).where(
        DispatchLine.lote == lot, DispatchLine.artigo != article,
        DispatchOrder.status.in_(('ready','checked','blocked','confirmed'))).limit(1))
    if (known - {source.artigo,article} or (previous and previous.artigo not in {source.artigo,article})
            or other_balance or commercial_use
            or any(effective_quantity(db, other) > 0 for other in older)
            or units != effective_quantity(db, source) or commercial.allocated(db, source.id)
            or (stock and (remaining(db, source) or stock.quantidade != units))):
        raise ReceivingError(f'O lote {lot} continua associado a outro artigo. Conferir os saldos e o histórico.')
    if not previous or previous.artigo != article:
        db.add(LotResolution(lote=lot, artigo=article, reason=f'Correção documentada da entrada {receipt.code}. {evidence}',
                             actor=actor.username))


def candidates(db, line_id, article, lot, units, stacked):
    return commercial.office_incoming_plan(db, [(SimpleNamespace(id=line_id, artigo=article, lote=lot), units, stacked)])


def render_revision(db, receipt, event, actor):
    from .commercial_pdf import render_receipt
    from .contexts import label
    from .stacked import WARNING

    rows = []
    for alloc, _, order_line, order, info, line, _ in commercial.allocations(db, receipt.id):
        rows.append(dict(artigo=line.artigo, lote=line.lote, quantidade=alloc.quantidade,
            destination=info.customer + (' / '+order_line.destination if order_line.destination else ''),
            reference=order.reference, status='Atribuída e descontada contabilisticamente'))
    for line in db.scalars(select(ReceiptLine).where(ReceiptLine.receipt_id == receipt.id).order_by(ReceiptLine.id)):
        total = effective_quantity(db, line) - commercial.allocated(db, line.id)
        if total:
            left = remaining(db, line)
            rows.append(dict(artigo=line.artigo, lote=line.lote, quantidade=total,
                destination='Conjuntos sobrepostos' if line.received_stacked else 'Stock normal', reference='',
                status=f'{left} por arrumar · {total-left} com arrumação registada' +
                    (f' · {WARNING}' if line.received_stacked else '')))
    receipt.ddn_label = label(db)
    added = select(ReceiptCorrection.target_line_id).where(
        ReceiptCorrection.receipt_id == receipt.id, ReceiptCorrection.target_created.is_(True)
    )
    guide = db.scalar(select(func.sum(ReceiptLine.quantidade)).where(
        ReceiptLine.receipt_id == receipt.id, ReceiptLine.id.not_in(added)
    ))
    proof = json.loads(event.details)
    return render_receipt(receipt, rows, revision=[
        f'Revisão {event.revision:02d} · {event.created_at:%d/%m/%Y %H:%M:%S} UTC · {actor.username}',
        f'Quantidade original da guia: {guide} unidades.',
        f'Correção: {event.quantity} unidades · Local da conferência: {proof["location"] or "Por arrumar"}',
        f'Motivo: {event.reason}', 'Usar apenas a revisão atual para novas tarefas de arrumação.',
    ])


@operation(operational=False, administrative=True)
def correct(db, actor, receipt_id, line_id, revision, key, kind, units, reason, evidence,
            *, article=None, lot=None, stock_id=None, stock_clock=None, rack_empty=False, choices=()):
    if not office_only(db) or actor.role != 'admin' or not available(db):
        raise ReceivingError('Correções confirmadas são exclusivas do escritório Iberbag/Ovar.',403)
    key, units = request_key(key), quantity(units)
    reason, evidence = required_note(reason), required_note(evidence, 'Prova documental ou física')
    if kind not in ('identity','increase','decrease'):
        raise ReceivingError('Escolher uma correção de identidade ou uma alteração de quantidade.',400)
    if kind == 'identity':
        article, lot = required(article, 'Artigo corrigido'), required(lot, 'Lote corrigido')
    elif article or lot or (kind == 'increase' and stock_id):
        raise ReceivingError('A correção de quantidade conserva a identidade. Aumentos seguem para arrumação.',400)
    payload = (receipt_id, line_id, revision, kind, units, reason, evidence, article, lot,
               stock_id, stock_clock, rack_empty is True, list(choices))
    digest = hashlib.sha256(json.dumps(payload,ensure_ascii=False).encode()).hexdigest()
    old = db.scalar(select(ReceiptCorrection).where(ReceiptCorrection.request_key == key))
    if old:
        if old.digest != digest or old.actor_id != actor.id:
            raise ReceivingError('Pedido já utilizado com dados ou responsável diferentes.')
        return old.id
    receipt, source = db.get(Receipt, receipt_id), db.get(ReceiptLine, line_id)
    if not receipt or receipt.status != 'confirmed' or not source or source.receipt_id != receipt.id:
        raise ReceivingError('Entrada confirmada ou linha inexistente neste contexto.',404)
    if version(db, receipt.id) != revision:
        raise ReceivingError('A revisão da entrada mudou. Reabrir e conferir os saldos.')
    if not db.get(ReceiptDocument, receipt.id):
        raise ReceivingError('O PDF original arquivado é necessário para corrigir esta entrada.')
    if kind == 'identity' and (article, lot) == (source.artigo, source.lote):
        raise ReceivingError('Indicar uma identidade diferente. Alterações à quantidade têm operação própria.')

    stock, blocked = check_stock(db, receipt, source, stock_id, units) if stock_id else (None, None)
    if stock:
        from .inventorying import clock
        if type(stock_clock) is not int or clock(db,stock.local) != stock_clock:
            raise ReceivingError('Houve movimentos na posição desde a revisão. Conferir fisicamente e voltar a rever.')
    left, before = remaining(db,source), effective_quantity(db,source)
    if not stock and kind != 'increase' and units > left:
        if commercial.allocated(db, source.id):
            blocked = 'A entrada tem unidades atribuídas e já descontadas. A correção excede o saldo não atribuído.'
        else:
            raise ReceivingError('Quantidade por arrumar insuficiente. Indicar a posição comprovada das unidades arrumadas.')
    if kind == 'increase' and before + units > MAX_INT:
        raise ReceivingError('A quantidade efetiva excede o limite técnico.')
    stamped = now_utc()
    cutoff = db.scalar(select(func.coalesce(func.max(Putaway.id),0)).join(ReceiptLine).where(ReceiptLine.receipt_id == receipt.id))
    details = dict(article=source.artigo, lot=source.lote, type='sobreposta' if (stock.stacked if stock else source.received_stacked) else 'normal',
                   pending_before=left, received_before=before, location=stock.local if stock else None,
                   stock_before=stock.quantidade if stock else None, requested_kind=kind, blocked=blocked)
    event = ReceiptCorrection(receipt_id=receipt.id, line_id=source.id, stock_id=stock_id,
        revision=None if blocked else revision+1, putaway_cutoff=cutoff, request_key=key, digest=digest,
        kind='occurrence' if blocked else kind, quantity=units, article=article, lot=lot, reason=reason,
        evidence=evidence, details='', actor_id=actor.id, created_at=stamped)
    if blocked:
        event.details = json.dumps(details, ensure_ascii=False)
        db.add(event)
        db.add(Audit(username=actor.username, action='OCORRENCIA_ENTRADA',details=f'{receipt.code}; {blocked}; {reason}'))
        db.flush()
        return event.id
    if kind != 'increase' and units > before:
        raise ReceivingError('A quantidade excede o total efetivo da linha.')
    if kind == 'decrease' and stock:
        from .location_rules import is_floor
        if not is_floor(stock.local) and rack_empty is not True:
            raise ReceivingError('Confirmar expressamente que a posição de estante está fisicamente vazia.')
    from .inventorying import protect_reservations
    protect_reservations(db, source.artigo, source.lote)
    if kind == 'identity':
        protect_reservations(db, article, lot)
        correct_lot_binding(db, source, receipt, article, lot, units, stock, actor, evidence)
        same = db.scalar(select(ReceiptLine).where(ReceiptLine.receipt_id == receipt.id,
            ReceiptLine.artigo == article, ReceiptLine.lote == lot,
            ReceiptLine.received_stacked == (stock.stacked if stock else source.received_stacked)))
        if same and effective_quantity(db,same)+units>MAX_INT:
            raise ReceivingError('A quantidade do grupo corrigido excede o limite técnico.')
    elif kind == 'increase':
        lots.assert_lot(db, source.lote, source.artigo)
    plan = []
    if kind in ('identity','increase'):
        target = SimpleNamespace(id=source.id, artigo=article or source.artigo, lote=lot or source.lote)
        if stock:
            if any(row.get('pending') or row.get('choices') for row in candidates(db, source.id, target.artigo,
                                                                  target.lote, units, stock.stacked)):
                raise ReceivingError('A identidade corrigida tem pedidos compatíveis. Reconciliar a posição antes de a disponibilizar.')
        else:
            plan = commercial.office_incoming_plan(db, [(target, units, source.received_stacked)],
                                                   {source.id: choices} if choices else {}, preview=False)
    if choices and not any(row.get('pending') for row in plan):
        raise ReceivingError('A seleção de encomendas deixou de ser aplicável.')
    allocated = sum(row['quantidade'] for row in plan if row.get('pending'))
    details.update(received_after=before + (units if kind=='increase' else -units),
                   pending_after=left + (0 if stock else units-allocated if kind=='increase' else -units),
                   stock_after=stock.quantidade-units if stock else None,
                   additional_allocated=allocated, rack_empty=rack_empty is True)
    event.details = json.dumps(details,ensure_ascii=False)
    db.add(event)
    db.flush()
    target_line = db.get(ReceiptLine, event.target_line_id) if kind == 'identity' else source
    if stock:
        reclassify_stock(db, actor, event, stock, target_line)
    for row in plan:
        row['line'] = target_line
    if plan:
        commercial.save_allocations(db, actor, receipt, plan)
    pdf = render_revision(db, receipt, event, actor)
    db.add(ReceiptCorrectionDocument(correction_id=event.id, pdf=pdf, sha256=hashlib.sha256(pdf).hexdigest()))
    db.add(Audit(username=actor.username,action='CORRIGIR_ENTRADA',
                 details=f'{receipt.code}; revisão {event.revision}; linha {source.id}; {kind}; {units} unidades; {reason}'))
    return event.id


def reclassify_stock(db, actor, event, stock, target):
    shared = physical_locations.common_state(db,stock.local)
    if shared:
        physical_locations._emit(db,actor,stock.local,'receipt_correction_hold',event.id,
                                 stock_id=stock.id,reason=event.evidence)
    stock.quantidade -= event.quantity
    db.flush()
    target_stock = None
    if event.kind == 'identity':
        target_stock = db.scalar(select(Stock).where(Stock.artigo == target.artigo, Stock.lote == target.lote,
            Stock.carga == stock.carga, Stock.local == stock.local, Stock.stacked == stock.stacked))
        if target_stock:
            target_stock.quantidade += event.quantity
            if target_stock.quantidade > MAX_INT:
                raise ReceivingError('Quantidade superior ao limite do grupo nessa posição.')
        else:
            target_stock = Stock(artigo=target.artigo,lote=target.lote,carga=stock.carga,
                                local=stock.local,quantidade=event.quantity,stacked=stock.stacked)
            db.add(target_stock)
        db.flush()
    if shared:
        physical_locations._emit(db,actor,stock.local,'receipt_correction_commit',event.id,
                                 stock_id=target_stock.id if target_stock else None,reason=event.evidence)


def validate_snapshot(data):
    """Reconcile source lineage, revision chain, effective balances and PDF bytes."""
    events = data.get('receipt_corrections', [])
    documents = {row['correction_id']:row for row in data.get('receipt_correction_documents', [])}
    receipts = {row['id']:row for row in data['receipts']}
    lines = {row['id']:row for row in data['receipt_lines']}
    actors = {row['id'] for row in data['users']}
    pending = {ident:row['quantidade'] for ident,row in lines.items()}
    next_revision = {}
    for event in sorted(events,key=lambda row:row['id']):
        receipt, line = receipts.get(event['receipt_id']), lines.get(event['line_id'])
        doc = documents.pop(event['id'],None)
        if (not receipt or not line or receipt['status']!='confirmed' or line['receipt_id']!=receipt['id']
                or (event['context_id'],receipt['context_id'],line['context_id'])!=(1,1,1)
                or event['actor_id'] not in actors or event['quantity']<=0):
            raise ValueError('Origem divergente na correção Iberbag.')
        if event['kind']=='occurrence':
            if doc or event['revision'] is not None:
                raise ValueError('Ocorrência Iberbag sem movimentos exige histórico separado do PDF revisto.')
            continue
        revision = next_revision.get(receipt['id'],1)
        next_revision[receipt['id']] = revision+1
        if (event['revision']!=revision or not doc or doc['context_id']!=1
                or hashlib.sha256(doc['pdf']).hexdigest()!=doc['sha256']):
            raise ValueError('Histórico ou bytes do PDF corrigido Iberbag divergentes.')
        units = event['quantity']
        placed = event['stock_id'] is not None
        if not placed:
            pending[line['id']] += units if event['kind']=='increase' else -units
        if event['kind']=='identity':
            target = lines.get(event['target_line_id'])
            if not target or (target['context_id'],target['receipt_id'],target['artigo'],target['lote']) != (
                1,receipt['id'],event['article'],event['lot']):
                raise ValueError('Identidade corrigida Iberbag divergente da entrada.')
            pending[target['id']] += (0 if placed else units) - (units if event['target_created'] else 0)
        elif event['target_line_id']:
            raise ValueError('Correção de quantidade não pode introduzir outra identidade.')
    if documents:
        raise ValueError('PDF corrigido sem revisão de entrada.')
    affected = {event['line_id'] for event in events if event['revision']}
    affected.update(event['target_line_id'] for event in events if event['target_line_id'])
    for row in data['putaways']:
        if row['status']=='confirmed' and row['line_id'] in affected:
            pending[row['line_id']] -= row['quantidade']
    for row in data['pending_allocations']:
        if row['receipt_line_id'] in affected:
            pending[row['receipt_line_id']] -= row['quantidade']
    if any(pending[line_id]<0 for line_id in affected):
        raise ValueError('Saldo por arrumar negativo numa entrada Iberbag corrigida.')
