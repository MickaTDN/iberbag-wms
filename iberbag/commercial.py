"""Office commercial context, append-only backorders and direct incoming allocation.

All commands share the PostgreSQL operation lock with stock, inventory and settings.
Customer allocation is an accounting dispatch, not stock or a temporary reservation.
"""
import hashlib
import json
from sqlalchemy import select, func, delete
from sqlalchemy.orm import load_only
from .database import (CommercialPreparation, MercadonaDestination, CustomerPending,
    PendingAllocation, AllocationCollection, Receipt, ReceiptLine, ReceiptDocument,
    DispatchOrder, DispatchLine, DispatchPick, IncompleteComposition, Stock, Audit, now_utc)
from .receiving import operation, ReceivingError, required, required_note, request_key, quantity, owned
from .lots import resolve


def context(db, order_id):
    return db.get(CommercialPreparation, order_id)


@operation(administrative=True)
def save_preparation(db, actor, key, reference, customer, channel, rows, order_id=None, version=None, *, carrier=None, loading_date=None, review=False):
    """Rows are lot, whole pallets, destination (blank for ordinary customers)."""
    key = request_key(key)
    reference = required(reference, 'Encomenda') if reference is not None else None
    customer = required(customer, 'Cliente')
    if carrier is not None:
        carrier = required(carrier, 'Transportadora')
    if channel not in ('normal','mercadona'): raise ReceivingError('Tipo de preparação inválido.',400)
    if channel=='mercadona': customer='Mercadona'
    if not 1<=len(rows)<=20: raise ReceivingError('Indicar 1–20 linhas.',400)
    from .stacked import validate, enabled
    from datetime import date
    from .iberbag_loading import available as loading_available

    if loading_available(db) and type(loading_date) is not date:
        raise ReceivingError('Indicar uma data de carregamento válida.', 400)
    typed = enabled(db) and any(len(r) >= 4 for r in rows)
    values = []
    for row in rows:
        lot = str(row[0] or '').strip()
        article = str(row[4] or '').strip() if len(row) == 5 else ''
        if article and lot:
            raise ReceivingError('Indicar lote ou artigo sem lote na mesma linha.',400)
        if article:
            if not enabled(db):
                raise ReceivingError('Pedidos por artigo são exclusivos de Iberbag/Ovar.',400)
            article = required(article, 'Artigo')
        else:
            lot = required(lot, 'Lote')
            article = resolve(db, lot)
        stacked = validate(db, row[3]) if len(row) >= 4 else False
        destination = required(row[2], 'Destino') if channel=='mercadona' else ''
        values.append((article, lot, quantity(row[1]), destination, stacked))
    if len({(a,l,d,t) for a,l,q,d,t in values})!=len(values):
        raise ReceivingError('Agrupar o mesmo artigo/lote/destino numa única linha.',400)
    payload = [reference, customer, channel, [v if len(r)>=4 else v[:4] for r,v in zip(rows,values)]]
    if carrier is not None or loading_date is not None:
        payload += [carrier, loading_date.isoformat() if loading_date else None]
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()
    if order_id is None:
        order=db.scalar(select(DispatchOrder).where(DispatchOrder.request_key==key))
        if order:
            owned(order,actor)
            if order.payload_hash!=digest or not context(db,order.id): raise ReceivingError('Pedido já utilizado com outros dados.')
            return order.id
        order=DispatchOrder(request_key=key,reference=reference or "Saída",payload_hash=digest,created_by=actor.id,office=True,version=1)
        db.add(order);db.flush()
        info=CommercialPreparation(order_id=order.id,customer=customer,channel=channel);db.add(info)
    else:
        order=db.get(DispatchOrder,order_id);owned(order,actor)
        if not order.office or order.status!='draft' or order.version!=version or order.request_key!=key:
            raise ReceivingError('Rascunho desatualizado ou não editável.')
        info=context(db,order.id)
        if info is None:
            info=CommercialPreparation(order_id=order.id,customer=customer,channel=channel);db.add(info)
        db.execute(delete(DispatchPick).where(DispatchPick.line_id.in_(select(DispatchLine.id).where(DispatchLine.order_id==order.id))))
        db.execute(delete(DispatchLine).where(DispatchLine.order_id==order.id))
        order.reference,order.payload_hash,order.reviewed_at=reference or order.reference,digest,None
        order.version+=1
        info.customer,info.channel=customer,channel
    if order_id is None and reference is None:
        order.reference = f'SAÍDA-{order.id:06d}'
    info.carrier, info.loading_date = carrier, loading_date
    order.typed_selection = bool(order.typed_selection) or typed
    db.flush()  # SQL child guards must see the strict parent policy before inserts.
    for artigo,lote,qty,dest,stacked in values:
        option=db.scalar(select(MercadonaDestination).where(MercadonaDestination.name==dest,MercadonaDestination.active.is_(True))) if dest else None
        if channel=='mercadona' and not option: raise ReceivingError('Destino Mercadona inexistente ou inativo. Configurar em Definições.')
        db.add(DispatchLine(order_id=order.id,artigo=artigo,lote=lote,quantidade=qty,destination=dest,stacked=stacked,
            destination_order=option.sort_order if option else 0,destination_highlight=option.highlighted if option else False))
    db.add(Audit(username=actor.username,action='RASCUNHO_COMERCIAL',details=f'Preparação {order.id}; cliente {customer}; {channel}; revisão {order.version}.'))
    if review:
        from .dispatching import review_preparation
        db.flush()
        review_preparation.__wrapped__(db, actor, order.id, order.version, typed_selection=True)
    return order.id


def line_prepared(db,line_id):
    return db.scalar(select(func.coalesce(func.sum(DispatchPick.quantidade),0)).where(DispatchPick.line_id==line_id))


def satisfied(db,pending_id):
    from .iberbag_allocations import available
    if available(db):
        return db.scalar(select(func.ddn_iberbag_pending_balance(1,pending_id)))
    return db.scalar(select(func.coalesce(func.sum(PendingAllocation.quantidade),0)).where(PendingAllocation.pending_id==pending_id))


def allocated(db,line_id):
    return db.scalar(select(func.coalesce(func.sum(PendingAllocation.quantidade),0)).where(PendingAllocation.receipt_line_id==line_id))


def pending_rows(db, *, include_date=False):
    columns = [CommercialPreparation.customer, CommercialPreparation.channel]
    if include_date:
        columns.append(CommercialPreparation.loading_date)
    return db.execute(select(CustomerPending,DispatchLine,DispatchOrder,CommercialPreparation).join(
        DispatchLine,DispatchLine.id==CustomerPending.line_id).join(DispatchOrder,DispatchOrder.id==DispatchLine.order_id).join(
        CommercialPreparation,CommercialPreparation.order_id==DispatchOrder.id).options(
        load_only(*columns, raiseload=True)).order_by(CustomerPending.created_at,CustomerPending.id)).all()


def revised_pending_lots(db, pending_ids):
    from sqlalchemy import inspect
    from .database import IberbagDispatchMove

    if not pending_ids:
        return {}
    if 'revised_pending_schema' not in db.info:
        db.info['revised_pending_schema']=inspect(db.connection()).has_table(IberbagDispatchMove.__tablename__)
    if not db.info['revised_pending_schema']:
        return {}
    return dict(db.execute(select(CustomerPending.id,IberbagDispatchMove.pending_lot).join(
        IberbagDispatchMove,(IberbagDispatchMove.id==CustomerPending.revision_move_id)
        & (IberbagDispatchMove.context_id==CustomerPending.context_id)).where(
        CustomerPending.id.in_(pending_ids),IberbagDispatchMove.pending_lot.is_not(None))).all())


def incoming_plan(db, receipt_id, choices=None, *, preview=True):
    """Keep the other contexts' workflow while enforcing Iberbag phase-one rules."""
    from .receiving import office_only, received_pairs
    if office_only(db):
        pairs = received_pairs(db, receipt_id)
        lines = db.scalars(select(ReceiptLine).where(ReceiptLine.receipt_id == receipt_id).order_by(ReceiptLine.id))
        return office_incoming_plan(db, [(line, line.quantidade, line.id in pairs) for line in lines],
                                    choices, preview=preview)
    choices = choices or {}
    used_choices = set()
    demands = []
    for pending, line, order, info in pending_rows(db):
        balance = pending.quantidade - satisfied(db, pending.id)
        if balance > 0:
            demands.append([pending, line, order, info, balance])
    # Keep the reviewed candidate set stable across multiple lines in this
    # receipt. Filling one candidate must not silently select another later.
    article_orders = {}
    for _, old, order, info, balance in demands:
        if not old.lote:
            key = (old.artigo, old.stacked)
            orders = article_orders.setdefault(key, {})
            choice = orders.setdefault(order.id, dict(id=order.id, reference=order.reference,
                                                       customer=info.customer, balance=0))
            choice['balance'] += balance
    from .receiving import received_pairs
    pairs = received_pairs(db, receipt_id)
    result = []
    for line in db.scalars(select(ReceiptLine).where(ReceiptLine.receipt_id == receipt_id).order_by(ReceiptLine.id)):
        left = line.quantidade
        typed = [item for item in demands if item[1].stacked == (line.id in pairs)]
        exact = [item for item in typed if item[1].lote == line.lote and item[4]]

        def allocate(items, left):
            for item in items:
                pending, old, order, info, balance = item
                if old.artigo != line.artigo:
                    raise ReceivingError('Pendente com artigo/lote contraditório; reconciliação administrativa necessária.')
                take = min(left, balance)
                if take:
                    result.append(dict(line=line, dispatch_line=old, pending=pending, order=order,
                                       customer=info.customer, destination=old.destination, quantidade=take))
                    left -= take
                    item[4] -= take
            return left

        left = allocate(exact, left)
        article = [item for item in typed if not item[1].lote and item[1].artigo == line.artigo and item[4]]
        options = article_orders.get((line.artigo, line.id in pairs), {})
        if left and len(options) > 1:
            if preview:
                result.append(dict(line=line, choices=list(options.values()), quantidade=left))
                continue
            selected = choices.get(line.id)
            if selected not in options:
                raise ReceivingError('Selecionar administrativamente uma encomenda pendente válida para a linha recebida.')
            used_choices.add(line.id)
            article = [item for item in article if item[2].id == selected]
        if left:
            left = allocate(article, left)
        if left:
            result.append(dict(line=line, pending=None, order=None, customer='', destination='', quantidade=left))
    if choices.keys() - used_choices:
        raise ReceivingError('As encomendas disponíveis mudaram. Rever a entrada.')
    return result


def office_incoming_plan(db, groups, choices=None, *, preview=True):
    from sqlalchemy import inspect

    choices = choices or {}
    demands = []
    if 'pending_loading_date' not in db.info:
        db.info['pending_loading_date'] = any(
            column['name'] == 'loading_date'
            for column in inspect(db.connection()).get_columns('commercial_preparations')
        )
    dated = db.info['pending_loading_date']
    from .iberbag_loading import pending_decisions

    rows = pending_rows(db, include_date=dated)
    decisions = pending_decisions(db, [pending.id for pending, *_ in rows])
    revised_lots = revised_pending_lots(db, [pending.id for pending, *_ in rows])
    for pending, line, order, info in rows:
        decision = decisions.get(pending.id)
        if decision and decision.kind=='cancel':
            continue
        balance = pending.quantidade - satisfied(db, pending.id)
        if balance > 0:
            loading_date = decision.loading_date if decision else (info.loading_date if dated else None)
            demands.append(dict(pending=pending, line=line, order=order, info=info, balance=balance,
                                date=loading_date, lot=revised_lots.get(pending.id,line.lote)))
    result = []
    used = set()
    for received, left, stacked in groups:
        supplied = choices.get(received.id, ())
        supplied = [supplied] if type(supplied) is int else list(supplied)
        while left:
            matching = [d for d in demands if d['balance'] > 0 and d['line'].stacked == stacked
                        and (d['lot'] == received.lote or (not d['lot'] and d['line'].artigo == received.artigo))]
            if any(d['line'].artigo != received.artigo for d in matching):
                raise ReceivingError('Pendente com artigo/lote contraditório. Reconciliar a identidade.')
            if not matching:
                result.append(dict(line=received, pending=None, order=None, customer='', destination='', quantidade=left))
                break
            orders = {d['order'].id for d in matching}
            broad_conflict = len({bool(d['lot']) for d in matching}) > 1 or any(not d['date'] for d in matching)
            if broad_conflict:
                eligible = orders
            else:
                first_date = min(d['date'] for d in matching)
                eligible = {d['order'].id for d in matching if d['date'] == first_date}
            manual = len(eligible) > 1 or (broad_conflict and len({bool(d['lot']) for d in matching}) > 1)
            if manual:
                if preview and not supplied:
                    options = [dict(id=d['order'].id, reference=d['order'].reference, customer=d['info'].customer,
                                    date=d['date'], lot=d['lot'], destination=d['line'].destination,
                                    line_id=d['line'].id,balance=d['balance'],
                                    eligible=d['order'].id in eligible) for d in matching]
                    result.append(dict(line=received, choices=options, quantidade=left))
                    return result
                selection = supplied.pop(0) if supplied else None
                selected, selected_line = selection if isinstance(selection, tuple) else (selection,None)
                if selected not in eligible or (selected_line is not None and not any(
                    d['order'].id==selected and d['line'].id==selected_line for d in matching
                )):
                    raise ReceivingError('Rever e selecionar administrativamente uma encomenda pendente elegível.')
                used.add(received.id)
                if selected_line is None and len({bool(d['lot']) for d in matching if d['order'].id == selected}) > 1:
                    raise ReceivingError('Há linhas por artigo e por lote na mesma encomenda. Selecionar a linha explicitamente.')
            else:
                selected = next(iter(eligible))
                selected_line = None
            for d in matching:
                if d['order'].id != selected or (selected_line is not None and d['line'].id != selected_line) or not left:
                    continue
                take = min(left, d['balance'])
                left -= take
                d['balance'] -= take
                result.append(dict(line=received, dispatch_line=d['line'], pending=d['pending'],
                                   order=d['order'], customer=d['info'].customer,
                                   destination=d['line'].destination, quantidade=take))
        if supplied:
            raise ReceivingError('As encomendas disponíveis mudaram. Rever a entrada.')
    if choices.keys() - used:
        raise ReceivingError('As encomendas disponíveis mudaram. Rever a entrada.')
    return result


def reviewed_plan_digest(plan):
    rows = [(row['line'].id, row['pending'].id if row['pending'] else None, row['quantidade']) for row in plan]
    return hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest()


def allocations(db,receipt_id=None):
    query=select(PendingAllocation,CustomerPending,DispatchLine,DispatchOrder,CommercialPreparation,ReceiptLine,Receipt).join(
        CustomerPending,CustomerPending.id==PendingAllocation.pending_id).join(DispatchLine,DispatchLine.id==CustomerPending.line_id).join(
        DispatchOrder,DispatchOrder.id==DispatchLine.order_id).join(CommercialPreparation,CommercialPreparation.order_id==DispatchOrder.id).join(
        ReceiptLine,ReceiptLine.id==PendingAllocation.receipt_line_id).join(Receipt,Receipt.id==ReceiptLine.receipt_id)
    if receipt_id is not None:query=query.where(Receipt.id==receipt_id)
    return db.execute(query.options(
        load_only(CommercialPreparation.customer, CommercialPreparation.channel, raiseload=True)
    ).order_by(PendingAllocation.id)).all()


def allocate_incoming(db,actor,receipt,choices=None, *, preview_digest=None):
    """Called inside reception confirmation, before commit; never creates Stock rows."""
    plan = incoming_plan(db,receipt.id,choices,preview=False)
    from .receiving import office_only
    if (office_only(db) or preview_digest is not None) and preview_digest != reviewed_plan_digest(plan):
        raise ReceivingError('A atribuição mudou desde a pré-visualização. Reabrir e rever a entrada.')
    save_allocations(db, actor, receipt, plan)
    archive_receipt(db,receipt)


def save_allocations(db, actor, receipt, plan, *, correction_id=None):
    from .dispatching import other_active
    from .receipt_corrections import reconciliation_available, require_line_clear

    grouped = {}
    for item in plan:
        if not item['pending']:
            continue
        line, demand = item['line'], item['pending']
        require_line_clear(db, line.id)
        if item['dispatch_line'].lote and other_active(db, item['dispatch_line'], -1):
            raise ReceivingError('Reservas antigas interferem com pendentes deste lote. Resolver administrativamente antes da entrada.')
        key = (demand.id, line.id)
        grouped[key] = grouped.get(key, 0) + item['quantidade']
    allocation_revision = {'correction_id': correction_id} if reconciliation_available(db) else {}
    new_allocations = []
    for (pending_id, line_id), units in grouped.items():
        allocation = PendingAllocation(pending_id=pending_id, receipt_line_id=line_id, quantidade=units,
                                       actor=actor.username, **allocation_revision)
        db.add(allocation)
        new_allocations.append(allocation)
        db.add(Audit(username=actor.username, action='ATRIBUIR_PENDENTE',
                     details=f'Pendente {pending_id}; entrada {receipt.id}; linha {line_id}; {units} paletes carregadas contabilisticamente; separadas a aguardar recolha.'))
    db.flush()
    for allocation in new_allocations:
        invalidate_group_counts(db, allocation)


def archive_receipt(db,receipt):
    from .commercial_pdf import render_receipt
    if db.get(ReceiptDocument,receipt.id): return
    from .receiving import received_pairs
    from .stacked import WARNING
    pairs = received_pairs(db, receipt.id)
    rows=[]
    for alloc,pending,line,order,info,received,header in allocations(db,receipt.id):
        rows.append(dict(artigo=received.artigo,lote=received.lote,quantidade=alloc.quantidade,
            destination=info.customer+(' / '+line.destination if line.destination else ''),reference=order.reference,
            status='Cliente — carregada contabilisticamente; separar para recolha' + (f' · {WARNING}' if line.stacked else '')))
    for line in db.scalars(select(ReceiptLine).where(ReceiptLine.receipt_id==receipt.id).order_by(ReceiptLine.id)):
        qty=line.quantidade-allocated(db,line.id)
        if qty:
            stacked = line.id in pairs
            rows.append(dict(artigo=line.artigo,lote=line.lote,quantidade=qty,
                destination='Conjuntos sobrepostos' if stacked else 'Stock normal', reference='',
                status=f'Chão · {WARNING}' if stacked else 'Arrumação normal — registar localização no WMS'))
    from .contexts import label
    receipt.ddn_label=label(db)
    pdf=render_receipt(receipt,rows)
    db.add(ReceiptDocument(receipt_id=receipt.id,pdf=pdf,sha256=hashlib.sha256(pdf).hexdigest()))


@operation(administrative=True)
def archive_legacy_receipt(db,actor,receipt_id):
    receipt=db.get(Receipt,receipt_id)
    if receipt is None or receipt.status!='confirmed':raise ReceivingError('Entrada confirmada não encontrada.',404)
    archive_receipt(db,receipt)
    db.add(Audit(username=actor.username,action='PDF_ENTRADA',details=f'Entrada {receipt_id}; documento histórico sem novos movimentos.'))
    return receipt_id


def outstanding_group(db,artigo,lote,carga):
    from .iberbag_allocations import available
    query = select(PendingAllocation.id).join(ReceiptLine,ReceiptLine.id==PendingAllocation.receipt_line_id).join(
        Receipt,Receipt.id==ReceiptLine.receipt_id).outerjoin(AllocationCollection,AllocationCollection.allocation_id==PendingAllocation.id).where(
        ReceiptLine.artigo==artigo,ReceiptLine.lote==lote,Receipt.code==carga,AllocationCollection.allocation_id.is_(None))
    if available(db):
        marked = func.ddn_iberbag_allocation_positions(PendingAllocation.id).table_valued('pending_id','local','units')
        query = query.where(select(marked.c.units).correlate(PendingAllocation).exists())
    return db.scalar(query.limit(1))


def invalidate_group_counts(db,allocation):
    from .inventorying import touch_location
    line=db.get(ReceiptLine,allocation.receipt_line_id);receipt=db.get(Receipt,line.receipt_id)
    locations=set(db.scalars(select(Stock.local).where(Stock.artigo==line.artigo,Stock.lote==line.lote,Stock.carga==receipt.code)))
    for local in locations|{'Chão'}:touch_location(db,local)


@operation
def record_collection(db,actor,allocation_id,reason,*,key=None,data=None,digest=None):
    if actor.role!='admin':raise ReceivingError('Só Administrador pode registar a resolução física.',403)
    reason=required_note(reason,'Comprovação da recolha integral')
    item=db.get(PendingAllocation,allocation_id)
    if not item:raise ReceivingError('Atribuição inexistente.',404)
    from . import iberbag_allocations
    if iberbag_allocations.available(db):
        submission = {**(data or {}), 'kind':'collect', 'reason':reason}
        iberbag_allocations.confirm.__wrapped__(db,actor,allocation_id,key,submission,digest)
        return allocation_id
    if db.get(AllocationCollection,allocation_id):return allocation_id
    from .receipt_corrections import require_line_clear
    require_line_clear(db, item.receipt_line_id)
    db.add(AllocationCollection(allocation_id=allocation_id,reason=reason,actor=actor.username))
    invalidate_group_counts(db,item)
    db.add(Audit(username=actor.username,action='RECOLHA_PENDENTE',details=f'Atribuição {allocation_id}; {reason}; sem movimento de stock.'))
    return allocation_id


@operation
def save_destination(db,actor,name,sort_order,active=True,highlighted=False,ident=None):
    if actor.role!='admin':raise ReceivingError('Só Administrador pode configurar destinos.',403)
    name=required(name,'Destino')
    try:rank=int(sort_order)
    except (ValueError,TypeError):raise ReceivingError('Ordem inválida.',400)
    if not -100000<=rank<=100000:raise ReceivingError('Ordem inválida.',400)
    item=db.get(MercadonaDestination,ident) if ident else MercadonaDestination()
    if item is None:raise ReceivingError('Destino inexistente.',404)
    item.name,item.sort_order,item.active,item.highlighted=name,rank,active,highlighted
    db.add(item);db.flush()
    db.add(Audit(username=actor.username,action='DESTINO_MERCADONA',details=f'Destino {item.id}; {name}; ordem {rank}; ativo {active}; destaque {highlighted}.'))
    return item.id


@operation
def save_composition(db,actor,key,reference,rows,observation,receipt_line_id=None):
    key=request_key(key);reference=required(reference,'Referência do dossiê');observation=required_note(observation,'Observação')
    if not 1<=len(rows)<=30:raise ReceivingError('Indicar 1–30 medidas/caixas.',400)
    components=[]
    for measure,boxes in rows:
        try:box_count=quantity(boxes)
        except ReceivingError:raise ReceivingError('Caixas: indicar um número inteiro positivo, sem conversões.',400)
        components.append((required(measure,'Medida'),box_count))
    if len({m for m,b in components})!=len(components):raise ReceivingError('Agrupar cada medida numa linha.',400)
    payload=json.dumps(components,ensure_ascii=False)
    old=db.scalar(select(IncompleteComposition).where(IncompleteComposition.request_key==key))
    if old:
        if (old.reference,old.components,old.observation,old.receipt_line_id)!=(reference,payload,observation,receipt_line_id):raise ReceivingError('Pedido já usado com outros dados.')
        return old.id
    if receipt_line_id:
        line=db.get(ReceiptLine,receipt_line_id)
        if not line or line.quantidade!=1 or db.get(Receipt,line.receipt_id).status!='confirmed':raise ReceivingError('Referenciar apenas uma linha real confirmada de uma palete.')
    record=IncompleteComposition(request_key=key,reference=reference,components=payload,observation=observation,
        receipt_line_id=receipt_line_id,physical_pallets=1,actor=actor.username)
    db.add(record);db.flush()
    db.add(Audit(username=actor.username,action='COMPOSICAO_RASCUNHO',details=f'Dossiê {record.id}; uma palete; sem conversão ou movimento de stock.'))
    return record.id
