"""Compensating Iberbag receipt revisions under the existing stock lock."""
import hashlib
import json
from types import SimpleNamespace

from sqlalchemy import case, func, inspect, or_, select, text, true

from . import commercial, lots, physical_locations
from .database import (
    Audit, DispatchLine, DispatchOrder, DispatchPick, InventoryCount, InventoryScope, Location, LotResolution,
    PendingAllocation, PhysicalInventory, Putaway, Receipt,
    ReceiptCorrection, ReceiptCorrectionDocument, ReceiptDocument, ReceiptLine, ReceiptOccurrenceProof, ReceiptOccurrenceResolution, Stock,
    StockTransfer, context_id, now_utc,
)
from .receiving import MAX_INT, ReceivingError, office_only, operation, quantity, remaining, request_key, required, required_note


def available(db):
    if context_id(db) != 1:
        return False
    if 'receipt_corrections_available' not in db.info:
        db.info['receipt_corrections_available'] = inspect(db.connection()).has_table('receipt_corrections')
    return db.info['receipt_corrections_available']


def reconciliation_available(db):
    if context_id(db) != 1:
        return False
    if 'receipt_reconciliation_available' not in db.info:
        schema = inspect(db.connection())
        present = schema.has_table('receipt_occurrence_resolutions')
        if not present and schema.has_table('alembic_version') and db.scalar(text(
            "SELECT count(*) FROM alembic_version WHERE version_num IN ('ddn_0029','ddn_0030')"
        )):
            raise ReceivingError('A base está sem o livro obrigatório de reconciliações de entrada.', 503)
        db.info['receipt_reconciliation_available'] = present
    return db.info['receipt_reconciliation_available']


def proof_available(db):
    if not reconciliation_available(db):
        return False
    if 'receipt_proofs_available' not in db.info:
        present = inspect(db.connection()).has_table('receipt_occurrence_proofs')
        if not present and db.scalar(text("SELECT count(*) FROM alembic_version WHERE version_num='ddn_0030'")):
            raise ReceivingError('A base está sem o livro obrigatório de provas físicas.', 503)
        db.info['receipt_proofs_available'] = present
    return db.info['receipt_proofs_available']


def resolution_table(db):
    return ReceiptOccurrenceProof if proof_available(db) else ReceiptOccurrenceResolution


def open_occurrences(db):
    event = ReceiptCorrection.__table__
    resolution = resolution_table(db).__table__
    query = select(event.c.id).where(event.c.kind == 'occurrence', ~select(resolution.c.id).where(
        resolution.c.context_id == event.c.context_id, resolution.c.occurrence_id == event.c.id).exists())
    from .iberbag_allocations import available as allocation_proofs
    if allocation_proofs(db):
        from .database import IberbagAllocationEvent, IberbagDiscountProof
        for model in (IberbagAllocationEvent, IberbagDiscountProof):
            book = model.__table__
            query = query.where(~select(book.c.id).where(book.c.context_id==event.c.context_id,
                                                        book.c.occurrence_id==event.c.id).exists())
    return query


def eligible_stock(db):
    """Match the exact position, or the receipt group when only its line is known."""
    if not reconciliation_available(db):
        return true()
    event, line, receipt, stock = (m.__table__.c for m in (ReceiptCorrection, ReceiptLine, Receipt, Stock))
    legacy_type = select(Putaway.id).where(
        Putaway.context_id == stock.context_id, Putaway.line_id == event.line_id,
        Putaway.stock_id == stock.id, Putaway.status == 'confirmed').correlate(
            Stock.__table__, ReceiptCorrection.__table__).exists()
    group = select(line.id).join(Receipt.__table__, (receipt.id == line.receipt_id) &
                                (receipt.context_id == line.context_id)).where(
        line.context_id == stock.context_id, line.id == event.line_id, receipt.code == stock.carga,
        line.artigo == stock.artigo, line.lote == stock.lote, or_(line.received_stacked == stock.stacked, legacy_type)
    ).correlate(Stock.__table__, ReceiptCorrection.__table__).exists()
    return ~open_occurrences(db).where(event.context_id == stock.context_id,
        or_(event.stock_id == stock.id, event.stock_id.is_(None) & group)).correlate(Stock.__table__).exists()


def require_stock_clear(db, stock_id):
    if reconciliation_available(db) and db.scalar(select(Stock.id).where(
        Stock.id == stock_id, ~eligible_stock(db)
    )):
        raise ReceivingError('O grupo de stock tem uma ocorrência de entrada por reconciliar.')


def require_line_clear(db, line_id):
    if reconciliation_available(db) and db.scalar(open_occurrences(db).where(
        ReceiptCorrection.__table__.c.context_id == context_id(db), ReceiptCorrection.__table__.c.line_id == line_id,
        ReceiptCorrection.__table__.c.stock_id.is_(None)
    ).limit(1)):
        raise ReceivingError('A linha tem uma ocorrência de entrada por reconciliar.')


@operation(administrative=True)
def resolve_occurrence(db, actor, receipt_id, occurrence_id, inventory_id, evidence):
    from .inventorying import clock

    if actor.role != 'admin' or not office_only(db) or not proof_available(db):
        raise ReceivingError('Reconciliação de ocorrências exclusiva do escritório Iberbag/Ovar.', 403)
    evidence = required_note(evidence, 'Prova documental e física da reconciliação')
    occurrence = db.get(ReceiptCorrection, occurrence_id)
    if not occurrence or occurrence.kind != 'occurrence' or occurrence.receipt_id != receipt_id:
        raise ReceivingError('Ocorrência de entrada inexistente.', 404)
    previous = db.scalar(select(ReceiptOccurrenceProof).where(ReceiptOccurrenceProof.occurrence_id == occurrence.id))
    if previous:
        scope = db.get(InventoryScope, db.get(InventoryCount, previous.count_id).scope_id)
        if (scope.inventory_id, previous.actor_id, previous.evidence) == (inventory_id, actor.id, evidence):
            return previous.id
        raise ReceivingError('Ocorrência já reconciliada com outra prova.')
    stock = db.get(Stock, occurrence.stock_id) if occurrence.stock_id else None
    if not stock or not stock.quantidade or db.scalar(select(PendingAllocation.id).where(
        PendingAllocation.receipt_line_id == occurrence.line_id).limit(1)
    ) or db.scalar(select(DispatchPick.id).join(DispatchLine).join(DispatchOrder).where(
        DispatchOrder.status == 'confirmed', DispatchPick.carga == stock.carga, DispatchLine.artigo == stock.artigo,
        DispatchLine.lote == stock.lote, DispatchLine.stacked == stock.stacked).limit(1)
    ):
        raise ReceivingError('O material exige prova específica da identidade e situação física no circuito comercial. A ocorrência mantém-se bloqueada.')
    inventory = db.get(PhysicalInventory, inventory_id)
    if not inventory or inventory.status != 'applied' or inventory.applied_at <= occurrence.created_at:
        raise ReceivingError('Indicar inventário aprovado após a deteção da ocorrência.')
    position = db.scalar(select(InventoryScope).where(
        InventoryScope.inventory_id == inventory.id, InventoryScope.local == stock.local,
        InventoryScope.counted.is_(True), InventoryScope.counted_at >= occurrence.created_at))
    if not position or position.local != json.loads(occurrence.details)['location']:
        raise ReceivingError('Falta conferir a posição afetada após a ocorrência.')
    approval_moves = db.scalar(select(func.ddn_receipt_count_clock(context_id(db), position.local, inventory.id)))
    current_clock = clock(db, position.local)
    if current_clock != position.clock + approval_moves:
        raise ReceivingError('Houve movimentos após a conferência. Aprovar uma nova contagem da posição.')
    counted = db.scalar(select(InventoryCount).where(
        InventoryCount.scope_id == position.id, InventoryCount.artigo == stock.artigo, InventoryCount.lote == stock.lote,
        InventoryCount.carga == stock.carga, InventoryCount.stacked == stock.stacked,
        InventoryCount.pending.is_(False), InventoryCount.quantidade == stock.quantidade))
    if not counted:
        raise ReceivingError('O inventário deve conter prova específica da identidade e quantidade na posição afetada.')
    resolution = ReceiptOccurrenceProof(occurrence_id=occurrence.id, count_id=counted.id,
                                        quantity=counted.quantidade, position_clock=current_clock,
                                        actor_id=actor.id, evidence=evidence, created_at=now_utc())
    db.add(resolution)
    db.add(Audit(username=actor.username, action='RECONCILIAR_OCORRENCIA_ENTRADA',
                 details=f'Ocorrência {occurrence.id}; inventário {inventory.id}; contagem {counted.id}; {evidence}'))
    db.flush()
    return resolution.id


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
        typed_directly = db.scalar(select(Putaway.id).where(
            Putaway.line_id == line.id, Putaway.stock_id == row.id, Putaway.stacked.is_(True),
            Putaway.status == 'confirmed').limit(1))
        if line.received_stacked or not row.stacked or (not typed_directly and not (
            proof_available(db) and db.scalar(select(func.ddn_receipt_transferred_origin(context_id(db), line.id, row.id)))
        )):
            raise ReceivingError('O tipo de palete na posição não está comprovado para esta linha.')
    require_stock_clear(db, row.id)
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
            reference=order.reference, status='Atribuída e descontada contabilisticamente' +
            (f' · {WARNING}' if order_line.stacked else '')))
    for line in db.scalars(select(ReceiptLine).where(ReceiptLine.receipt_id == receipt.id).order_by(ReceiptLine.id)):
        total = effective_quantity(db, line) - commercial.allocated(db, line.id)
        left = remaining(db, line)
        placed = total - left
        classified = db.scalar(select(func.coalesce(func.sum(Putaway.quantidade), 0)).where(
            Putaway.line_id == line.id, Putaway.stacked.is_(True), Putaway.status == 'confirmed'))
        if classified and not line.received_stacked:
            classified -= db.scalar(select(func.coalesce(func.sum(ReceiptCorrection.quantity), 0)).join(
                Stock, Stock.id == ReceiptCorrection.stock_id).where(
                ReceiptCorrection.line_id == line.id, ReceiptCorrection.revision.is_not(None), Stock.stacked.is_(True)))
        for qty, name, status in (
            (placed - classified if not line.received_stacked else 0, 'Stock normal', 'Com arrumação registada'),
            (placed if line.received_stacked else classified, 'Conjuntos sobrepostos', f'Com arrumação registada · {WARNING}'),
            (left, 'Conjuntos sobrepostos' if line.received_stacked else 'Por arrumar',
             WARNING if line.received_stacked else 'Tipo conforme guia; confirmar na arrumação quando aplicável'),
        ):
            if qty > 0:
                rows.append(dict(artigo=line.artigo, lote=line.lote, quantidade=qty, destination=name,
                                 reference='', status=status))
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

    require_line_clear(db, source.id)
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
    if stock and not blocked and reconciliation_available(db):
        if units > before - commercial.allocated(db, source.id):
            blocked = 'A correção compromete unidades atribuídas anteriormente. Reconciliar a origem do saldo.'
        elif units > db.scalar(select(func.ddn_receipt_placed_origin(context_id(db), source.id, stock.id))):
            blocked = 'A origem das unidades arrumadas não está comprovada; conferir ajustes e movimentos posteriores.'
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
        if same:
            require_line_clear(db, same.id)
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
        commercial.save_allocations(db, actor, receipt, plan, correction_id=event.id)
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
            require_stock_clear(db, target_stock.id)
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
    effective = pending.copy()
    by_event = {event['id']:event for event in events}
    inventories = {row['id']:row for row in data['physical_inventories']}
    stocks = {row['id']:row for row in data['stock']}
    next_revision = {}
    for event in sorted(events,key=lambda row:row['id']):
        receipt, line = receipts.get(event['receipt_id']), lines.get(event['line_id'])
        doc = documents.pop(event['id'],None)
        if (not receipt or not line or receipt['status']!='confirmed' or line['receipt_id']!=receipt['id']
                or (event['context_id'],receipt['context_id'],line['context_id'])!=(1,1,1)
                or event['actor_id'] not in actors or event['quantity']<=0):
            raise ValueError('Origem divergente na correção Iberbag.')
        if event['stock_id'] is not None:
            stock = stocks.get(event['stock_id'])
            if not stock or (stock['context_id'],stock['carga'],stock['artigo'],stock['lote']) != (
                1,receipt['code'],line['artigo'],line['lote']
            ):
                raise ValueError('Posição de origem da correção Iberbag divergente.')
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
        delta = units if event['kind']=='increase' else -units
        effective[line['id']] += delta
        if not placed:
            pending[line['id']] += delta
        if event['kind']=='identity':
            target = lines.get(event['target_line_id'])
            if not target or (target['context_id'],target['receipt_id'],target['artigo'],target['lote']) != (
                1,receipt['id'],event['article'],event['lot']):
                raise ValueError('Identidade corrigida Iberbag divergente da entrada.')
            pending[target['id']] += (0 if placed else units) - (units if event['target_created'] else 0)
            if not event['target_created']:
                effective[target['id']] += units
        elif event['target_line_id']:
            raise ValueError('Correção de quantidade não pode introduzir outra identidade.')
    if documents:
        raise ValueError('PDF corrigido sem revisão de entrada.')
    affected = {event['line_id'] for event in events if event['revision']}
    affected.update(event['target_line_id'] for event in events if event['target_line_id'])
    for row in data['putaways']:
        if row['status']=='confirmed' and row['line_id'] in affected:
            pending[row['line_id']] -= row['quantidade']
    revision_units = {}
    for row in data['pending_allocations']:
        line_id = row['receipt_line_id']
        correction_id = row.get('correction_id')
        if line_id in affected:
            pending[line_id] -= row['quantidade']
            effective[line_id] -= row['quantidade']
        if correction_id is not None:
            event = by_event.get(correction_id)
            if not event or row['context_id'] != 1 or event['stock_id'] is not None or not (
                (event['kind'] == 'increase' and event['line_id'] == line_id) or
                (event['kind'] == 'identity' and event['target_line_id'] == line_id)
            ):
                raise ValueError('Atribuição sem origem comprovada na revisão Iberbag.')
            revision_units[correction_id] = revision_units.get(correction_id, 0) + row['quantidade']
    if any(quantity > by_event[ident]['quantity'] for ident, quantity in revision_units.items()):
        raise ValueError('Quantidades atribuídas excedem a revisão Iberbag.')
    if any(pending[line_id] < 0 or effective[line_id] < 0 for line_id in affected):
        raise ValueError('Saldo por arrumar ou saldo efetivo inferior às atribuições numa entrada Iberbag.')
    resolved = set()
    for row in data.get('receipt_occurrence_resolutions', ()):
        event = by_event.get(row['occurrence_id'])
        verification = inventories.get(row['inventory_id'])
        if (row['context_id'] != 1 or not event or event['kind'] != 'occurrence' or event['id'] in resolved
                or not verification or verification['context_id'] != 1 or verification['status'] != 'applied'
                or not event['created_at'] < verification['applied_at'] <= row['created_at']
                or row['actor_id'] not in actors or not row['evidence'].strip()):
            raise ValueError('Resolução sem inventário posterior ou origem comprovada na ocorrência Iberbag.')
        resolved.add(event['id'])


    scopes = {row['id']:row for row in data['inventory_scopes']}
    counts = {row['id']:row for row in data['inventory_counts']}
    picks = {row['id']:row for row in data['dispatch_picks']}
    order_lines = {row['id']:row for row in data['dispatch_lines']}
    orders = {row['id']:row for row in data['dispatch_orders']}
    allocations = data['pending_allocations']
    locations = {row['id']:row['label'] for row in data.get('physical_locations', ())}
    inventory_moves = {}
    for move in data.get('physical_location_events', ()):
        if move['kind'] in ('inventory_hold','inventory_commit'):
            key = (move['context_id'],locations[move['physical_id']],move['ref_id'])
            inventory_moves[key] = inventory_moves.get(key, 0) + 1
    proofs = set()
    for row in data.get('receipt_occurrence_proofs', ()):
        event = by_event.get(row['occurrence_id'])
        item = counts.get(row['count_id'])
        scope = scopes.get(item['scope_id']) if item else None
        inventory = inventories.get(scope['inventory_id']) if scope else None
        stock = stocks.get(event['stock_id']) if event else None
        if (row['context_id'] != 1 or not event or event['kind'] != 'occurrence' or event['id'] in proofs
                or not stock or not item or not scope or not inventory
                or (item['context_id'],scope['context_id'],inventory['context_id']) != (1,1,1)
                or item['pending'] or item['quantidade'] <= 0 or not scope['counted'] or inventory['status'] != 'applied'
                or not scope['counted_at'] or not event['created_at'] <= scope['counted_at'] <= inventory['applied_at'] <= row['created_at']
                or (item['artigo'],item['lote'],item['carga'],item['stacked']) != (
                    stock['artigo'],stock['lote'],stock['carga'],stock['stacked'])
                or scope['local'] != json.loads(event['details'])['location']
                or row['quantity'] != item['quantidade']
                or row['position_clock'] != scope['clock'] + inventory_moves.get((1,scope['local'],inventory['id']),0)
                or row['actor_id'] not in actors or not row['evidence'].strip()):
            raise ValueError('Prova específica divergente na resolução de entrada Iberbag.')
        if any(a['receipt_line_id'] == event['line_id'] and a['created_at'] <= row['created_at'] for a in allocations):
            raise ValueError('Prova de inventário usada para material atribuído Iberbag.')
        for pick in picks.values():
            if pick['context_id'] != 1 or pick['carga'] != item['carga']:
                continue
            line = order_lines[pick['line_id']]
            order = orders[line['order_id']]
            if (line['artigo'],line['lote'],line['stacked']) == (item['artigo'],item['lote'],item['stacked']) and (
                order['status'] == 'confirmed' and order['confirmed_at'] <= row['created_at']
            ):
                raise ValueError('Prova de inventário usada para material descontado Iberbag.')
        proofs.add(event['id'])

    tasks = {row['id']:row for row in data['putaways']}
    holds = {(row['context_id'],row['ref_id']):row for row in data.get('physical_location_events', ())
             if row['kind'] == 'putaway_hold'}
    for row in data.get('receipt_putaway_replacements', ()):
        old = tasks.get(row['old_task_id'])
        new = tasks.get(row['new_task_id'])
        event = by_event.get(row['correction_id'])
        hold = holds.get((row['context_id'],row['new_task_id']))
        old_hold = holds.get((row['context_id'],row['old_task_id']))
        if (row['context_id'] != 1 or not old or not new or not event or not hold or not old_hold
                or (old['context_id'],new['context_id'],event['context_id']) != (1,1,1)
                or old['status'] != 'cancelled' or new['status'] != 'confirmed'
                or old['local'] != new['local'] or old['quantidade'] != 1 or new['quantidade'] != 1
                or event['kind'] != 'identity' or not event['target_created'] or event['quantity'] != 1
                or event['line_id'] != old['line_id'] or event['target_line_id'] != new['line_id']
                or row['actor_id'] not in actors or row['actor_id'] != new['created_by']
                or hold['physical_id'] != old_hold['physical_id'] or hold['actor_id'] != row['actor_id']
                or hold['reason'] != row['evidence']
                or json.loads(hold['before_state'])['source_id'] != old['id']
                or json.loads(hold['before_state'])['state'] != 'pending_putaway'
                or not new['document_pdf']
                or hashlib.sha256(new['document_pdf']).hexdigest() != new['document_sha256']):
            raise ValueError('Reconciliação de arrumação revista divergente do livro físico ou do PDF.')
