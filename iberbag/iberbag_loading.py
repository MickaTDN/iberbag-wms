"""Iberbag commercial loading decisions under the authenticated stock transaction."""
from datetime import date

from sqlalchemy import inspect, select, text

from .database import (
    Audit, CustomerPending, DispatchDocument, DispatchLine, DispatchOrder, DispatchPick, IberbagLoadingEvent,
    IberbagPendingDecision, IberbagPickCollection, IberbagPickProof, PreparationCompensation, StockIncident, now_utc,
)
from .receiving import ReceivingError, office_only, operation, request_key, required_note


def available(db):
    if not office_only(db):
        return False
    if 'iberbag_loading' not in db.info:
        schema = inspect(db.connection())
        present = schema.has_table('iberbag_loading_events')
        if not present and schema.has_table('alembic_version') and db.scalar(text(
            "SELECT count(*) FROM alembic_version WHERE version_num IN ('ddn_0031','ddn_0032','ddn_0033','ddn_0034','ddn_0035','ddn_0036','ddn_0037')"
        )):
            raise ReceivingError('A base está sem o livro obrigatório de saídas Iberbag.', 503)
        db.info['iberbag_loading'] = present
    return db.info['iberbag_loading']


def stabilized(db):
    if not available(db) or db.connection().dialect.name!='postgresql':
        return False
    if 'iberbag_dispatch_stabilized' not in db.info:
        db.info['iberbag_dispatch_stabilized']=bool(db.scalar(text(
            "SELECT to_regprocedure('ddn_iberbag_committed(text,text,text,boolean,integer)')"
        )))
    return db.info['iberbag_dispatch_stabilized']


def pending_decisions(db, pending_ids):
    if not pending_ids or not available(db):
        return {}
    events = db.scalars(select(IberbagPendingDecision).where(
        IberbagPendingDecision.pending_id.in_(pending_ids)).order_by(IberbagPendingDecision.id))
    return {event.pending_id:event for event in events}


@operation(administrative=True)
def decide_pending(db, actor, pending_id, version, key, kind, reason, loading_date=None):
    if not available(db):
        raise ReceivingError('Decisão reservada ao escritório Iberbag/Ovar.', 403)
    from .commercial import satisfied

    key, reason = request_key(key), required_note(reason)
    if kind not in ('date','cancel') or (type(loading_date) is date) != (kind == 'date'):
        raise ReceivingError('Escolher uma data válida ou cancelar o saldo por atribuir.', 400)
    retry = db.scalar(select(IberbagPendingDecision).where(IberbagPendingDecision.request_key == key))
    if retry:
        if (retry.pending_id,retry.kind,retry.loading_date,retry.actor_id,retry.reason) != (
            pending_id,kind,loading_date,actor.id,reason
        ):
            raise ReceivingError('A chave já foi utilizada com outra decisão.')
        return retry.id
    item = db.get(CustomerPending, pending_id)
    if not item:
        raise ReceivingError('Pendente inexistente.', 404)
    previous = pending_decisions(db, [pending_id]).get(pending_id)
    if (previous.id if previous else 0) != version:
        raise ReceivingError('A decisão do pendente mudou. Rever o saldo.')
    if (previous and previous.kind == 'cancel') or item.quantidade <= satisfied(db, pending_id):
        raise ReceivingError('Não há saldo por atribuir. As atribuições existentes permanecem registadas.')
    event = IberbagPendingDecision(pending_id=pending_id, request_key=key, kind=kind, loading_date=loading_date,
                                    actor_id=actor.id, reason=reason, created_at=now_utc())
    db.add(event)
    db.add(Audit(username=actor.username, action='DECISAO_PENDENTE', details=f'Pendente {pending_id}. {kind}. {reason}'))
    db.flush()
    return event.id


def state(db, order_id):
    if not available(db):
        return None
    return db.scalar(select(IberbagLoadingEvent).where(IberbagLoadingEvent.order_id==order_id)
                     .order_by(IberbagLoadingEvent.id.desc()).limit(1))


def record_confirmation(db, actor, order):
    db.add(IberbagLoadingEvent(order_id=order.id, kind='confirmed', request_key=f'confirm:{order.id}',
                               actor_id=actor.id, reason='Seleção FIFO revista e confirmada.', created_at=order.confirmed_at))


def collections(db, plan):
    if not plan:
        return {}
    return {event.pick_id:event for event in db.scalars(select(IberbagPickCollection).where(
        IberbagPickCollection.pick_id.in_([pick.id for pick in plan])))}


def pick_stock_clear(db, *, include_rack=True):
    from sqlalchemy import func, true
    from .database import Stock
    from .iberbag_dispatch_revisions import physical_proofs

    if not available(db):
        return true()
    if physical_proofs(db):
        return func.ddn_iberbag_dispatch_stock_clear(Stock.__table__.c.id,include_rack)
    incidents=StockIncident.__table__.c
    picks=DispatchPick.__table__.c
    lines=DispatchLine.__table__.c
    events=IberbagLoadingEvent.__table__.c
    return ~select(incidents.id).join(
        DispatchPick.__table__,(picks.context_id==incidents.context_id)&(picks.id==incidents.pick_id)
    ).join(DispatchLine.__table__,(lines.context_id==picks.context_id)&(lines.id==picks.line_id)).join(
        IberbagLoadingEvent.__table__,(events.context_id==lines.context_id)&(events.order_id==lines.order_id)
    ).where(events.kind=='confirmed',incidents.status=='open',picks.context_id==Stock.__table__.c.context_id,
            picks.stock_id==Stock.__table__.c.id).correlate(Stock.__table__).exists()


def require_clear_pick(db, pick):
    from .receipt_corrections import require_stock_clear
    require_stock_clear(db, pick.stock_id)
    from .database import Stock
    # This operation is consuming its own reservation. The position and
    # source are checked separately against the physical projection.
    if db.scalar(select(Stock.id).where(Stock.id==pick.stock_id, ~pick_stock_clear(db,include_rack=False))):
        raise ReceivingError('A palete está bloqueada por divergência de recolha.')


@operation
def collect_pick(db, actor, order_id, pick_id, reason):
    from .inventorying import touch_location
    from .physical_locations import common_state, dispatch_release

    current = state(db, order_id)
    if not current:
        raise ReceivingError('Esta preparação não pertence ao circuito físico Iberbag.', 404)
    order, pick = db.get(DispatchOrder, order_id), db.get(DispatchPick, pick_id)
    if not pick or db.get(DispatchLine, pick.line_id).order_id != order_id:
        raise ReceivingError('Grupo inexistente nesta preparação.', 404)
    reason = required_note(reason,'Prova da presença, identidade e recolha integral deste grupo')
    previous = collections(db, [pick]).get(pick.id)
    if previous:
        if (previous.actor_id,previous.reason)!=(actor.id,reason):
            raise ReceivingError('A recolha já tem outra prova registada.')
        return previous.id
    from .iberbag_dispatch_revisions import latest
    if latest(db,order_id):
        raise ReceivingError('A recolha exige a revisão atual da saída.')
    if current.kind != 'confirmed' or db.get(PreparationCompensation, order.id):
        raise ReceivingError('A preparação não aceita novas recolhas.')
    require_clear_pick(db, pick)
    position = common_state(db,pick.local)
    if position and (position['state'],position['context_id'],position['source_id'],position['stock_id']) != (
        'awaiting_collection',1,order.id,pick.stock_id
    ):
        raise ReceivingError('A posição partilhada já não corresponde ao documento.')
    event = IberbagPickCollection(pick_id=pick.id, actor_id=actor.id, reason=reason, created_at=now_utc())
    db.add(event)
    db.flush()
    dispatch_release(db,actor,order.id,[pick],reason)
    if not position:
        touch_location(db,pick.local)
    db.add(Audit(username=actor.username,action='RECOLHA_SAIDA',details=f'Saída {order.id}, grupo {pick.id}. {reason}'))
    return event.id


@operation
def loading_action(db, actor, order_id, version, key, kind, reason, *, physical=False):
    from .dispatching import picks

    current = state(db, order_id)
    if not current:
        raise ReceivingError('Não existe carregamento Iberbag para esta preparação.',404)
    if kind not in ('loaded','reopened') or not physical:
        raise ReceivingError('Confirmação física explícita obrigatória.',400)
    if kind=='reopened' and actor.role!='admin':
        raise ReceivingError('Só o escritório pode reabrir um carregamento.',403)
    key, reason = request_key(key), required_note(reason,'Comprovação física')
    retry = db.scalar(select(IberbagLoadingEvent).where(IberbagLoadingEvent.request_key==key))
    if retry:
        if (retry.order_id,retry.kind,retry.reason,retry.actor_id)!=(order_id,kind,reason,actor.id):
            raise ReceivingError('A chave pertence a outro registo de carregamento.')
        return retry.id
    from .iberbag_dispatch_revisions import latest
    if latest(db,order_id):
        raise ReceivingError('O carregamento exige a revisão atual da saída.')
    if current.id != version or db.get(PreparationCompensation,order_id):
        raise ReceivingError('O estado do carregamento mudou. Rever antes de continuar.')
    if kind=='reopened':
        if current.kind!='loaded':
            raise ReceivingError('Apenas um carregamento concluído pode ser reaberto.')
    else:
        if current.kind not in ('confirmed','reopened'):
            raise ReceivingError('O carregamento já foi concluído.')
        plan = picks(db, order_id)
        if not plan or len(collections(db,plan))!=len(plan):
            raise ReceivingError('Conferir a recolha de todos os grupos antes de concluir o carregamento.')
        for pick in plan:
            require_clear_pick(db,pick)
    event = IberbagLoadingEvent(order_id=order_id, request_key=key, kind=kind,
                               actor_id=actor.id, reason=reason, created_at=now_utc())
    db.add(event)
    action = 'CONCLUIR_CARREGAMENTO' if kind=='loaded' else 'REABRIR_CAMIAO_NO_ARMAZEM'
    db.add(Audit(username=actor.username,action=action,details=f'Saída {order_id}. {reason}'))
    db.flush()
    return event.id


def open_incidents(db, plan):
    if not plan:
        return []
    return db.scalars(select(StockIncident).where(StockIncident.pick_id.in_([p.id for p in plan]),
                     StockIncident.status=='open').order_by(StockIncident.id)).all()


@operation(administrative=True)
def verify_pick_incident(db, actor, order_id, incident_id, expected_clock, identity, reason):
    from .inventorying import clock
    from .physical_locations import common_state
    from .iberbag_dispatch_revisions import latest
    if latest(db,order_id):
        raise ReceivingError('A conferência exige a revisão atual da saída.')

    current=state(db,order_id)
    if not current or current.kind!='confirmed' or db.get(PreparationCompensation,order_id):
        raise ReceivingError('A preparação não aceita reconciliação no local.')
    incident=db.get(StockIncident,incident_id)
    pick=db.get(DispatchPick,incident.pick_id) if incident and incident.pick_id else None
    line=db.get(DispatchLine,pick.line_id) if pick else None
    document=db.get(DispatchDocument,order_id)
    if not line or line.order_id!=order_id or not document:
        raise ReceivingError('Ocorrência inexistente nesta preparação.',404)
    reason=required_note(reason,'Prova da identidade do grupo e da presença física')
    if identity!=(line.artigo,line.lote,pick.carga,pick.local,line.stacked,pick.quantidade):
        raise ReceivingError('A conferência tem de provar a presença integral do grupo e da identidade originais.')
    prior=db.scalar(select(IberbagPickProof).where(IberbagPickProof.incident_id==incident_id))
    if prior and incident.status=='resolved' and (prior.actor_id,prior.position_clock,prior.reason)==(
        actor.id,expected_clock,reason
    ):
        return prior.id
    if incident.status!='open' or collections(db,[pick]) or expected_clock!=clock(db,pick.local):
        raise ReceivingError('A posição ou a ocorrência mudou. Repetir a conferência física.')
    from .database import Location, Stock
    stock=db.get(Stock,pick.stock_id)
    active=db.scalar(select(Location.id).where(Location.codigo==pick.local,Location.active.is_(True)))
    if not stock or not active or (stock.artigo,stock.lote,stock.carga,stock.local,stock.stacked)!=identity[:5]:
        raise ReceivingError('A identidade ou a localização contabilística mudou. Reconciliar a evidência antes de continuar.')
    position=common_state(db,pick.local)
    if position and (position['state'],position['context_id'],position['source_id'],position['stock_id']) != (
        'awaiting_collection',1,order_id,pick.stock_id
    ):
        raise ReceivingError('A estante já não corresponde ao documento.')
    proof=IberbagPickProof(incident_id=incident_id,position_clock=expected_clock,document_hash=document.sha256,
                           actor_id=actor.id,reason=reason,created_at=now_utc())
    db.add(proof)
    db.flush()
    incident.status,incident.resolution,incident.resolved_by='resolved',reason,actor.username
    incident.resolved_at=proof.created_at
    db.add(Audit(username=actor.username,action='VERIFICAR_DIVERGENCIA_RECOLHA',
                 details=f'Saída {order_id}. Ocorrência {incident_id}. {reason}'))
    return proof.id


def validate_pending_history(data, pending, valid_actor):
    """Replay receipts, commercial transfers and balance decisions at their recorded times."""
    from collections import Counter

    balances = Counter()
    cancelled = set()
    last_decision = {}
    journal = []
    for row in data['pending_allocations']:
        if row['context_id']==1:
            journal.append((row['created_at'],0,row['id'],row))
    for row in data.get('iberbag_allocation_events',()):
        if row['kind'] in ('reassign','hold','release'):
            journal.append((row['created_at'],1,row['id'],row))
    for row in data['iberbag_pending_decisions']:
        journal.append((row['created_at'],2,row['id'],row))

    def change(ident, delta, when):
        source = pending.get(ident)
        if (not source or source['context_id']!=1 or when<source['created_at']
                or (delta>0 and ident in cancelled) or not 0<=balances[ident]+delta<=source['quantidade']):
            raise ValueError('Evento comercial Iberbag divergente do saldo e da origem do pendente.')
        balances[ident] += delta

    for when, book, _, event in sorted(journal):
        if book==0:
            change(event['pending_id'],event['quantidade'],when)
        elif book==1:
            if event['source_pending'] is not None:
                change(event['source_pending'],-event['quantity'],when)
            if event['kind']=='reassign':
                change(event['target_pending'],event['quantity'],when)
        else:
            ident,kind = event['pending_id'],event['kind']
            source = pending.get(ident)
            if (not valid_actor(event) or not source or source['context_id']!=1 or ident in cancelled
                    or when<source['created_at'] or kind not in ('date','cancel')
                    or (event['loading_date'] is not None)!=(kind=='date')
                    or balances[ident]>=source['quantidade'] or event['id']<=last_decision.get(ident,0)):
                raise ValueError('Decisão do pendente Iberbag divergente do saldo e da origem.')
            last_decision[ident] = event['id']
            if kind=='cancel':
                cancelled.add(ident)


def validate_snapshot(data, *, strict=False):
    """Check that the commercial books restore against their immutable source rows."""
    users = {row['id'] for row in data['users']}
    pending = {row['id']:row for row in data['customer_pending']}
    orders = {row['id']:row for row in data['dispatch_orders']}
    commercial = {row['order_id']:row for row in data['commercial_preparations']}
    lines = {row['id']:row for row in data['dispatch_lines']}
    picks = {row['id']:row for row in data['dispatch_picks']}
    seeds = {(row['context_id'],row['year']):row for row in data['iberbag_dispatch_seeds']}
    number_history = {}
    codes = set()
    for issued in data['iberbag_dispatch_numbers']:
        order = orders.get(issued['order_id'])
        key = (issued['context_id'],issued['year'])
        seed = seeds.get(key)
        code = f"{issued['year'] % 100:02d}/{issued['number']:03d}"
        if (key[0]!=1 or not seed or seed['actor_id'] not in users or issued['actor_id'] not in users
                or issued['year']!=issued['created_at'].year or not 1<=seed['first_number']<=issued['number']<=999
                or not order or order['context_id']!=1 or order['status']!='confirmed'
                or order['reference']!=code or issued['reference']!=code or code in codes
                or issued['order_id'] in number_history):
            raise ValueError('Referência de saída Iberbag divergente do livro de numeração.')
        codes.add(code)
        number_history[issued['order_id']]=issued
    def valid_actor(row):
        return row['context_id']==1 and row['actor_id'] in users and bool(row['reason'].strip())

    validate_pending_history(data,pending,valid_actor)

    grouped_picks = {}
    for pick in picks.values():
        grouped_picks.setdefault(lines[pick['line_id']]['order_id'],set()).add(pick['id'])
    collected = {}
    for event in data['iberbag_pick_collections']:
        ident = event['pick_id']
        if not valid_actor(event) or ident not in picks or picks[ident]['context_id']!=1 or ident in collected:
            raise ValueError('Recolha Iberbag divergente do grupo original.')
        collected[ident] = event['created_at']

    transitions = {'confirmed': {None}, 'loaded': {'confirmed','reopened'}, 'reopened': {'loaded'}}
    stages = {}
    starts = {}
    for event in sorted(data['iberbag_loading_events'],key=lambda row:row['id']):
        ident = event['order_id']
        order = orders.get(ident)
        channel = commercial.get(ident)
        kind = event['kind']
        previous = stages.get(ident)
        plan = grouped_picks.get(ident,set())
        if (not valid_actor(event) or not order or not order['office'] or order['status']!='confirmed'
                or not channel or (order['context_id'],channel['context_id'])!=(1,1) or not channel['loading_date']
                or event['created_at']<order['confirmed_at'] or kind not in transitions
                or (previous['kind'] if previous else None) not in transitions[kind]
                or (previous and event['created_at']<previous['created_at'])
                or (kind=='loaded' and (not plan or any(pick not in collected or collected[pick]>event['created_at'] for pick in plan)))):
            raise ValueError('Histórico Iberbag de carregamento divergente da preparação ou da recolha.')
        stages[ident]=event
        if kind=='confirmed':
            if ident not in number_history:
                raise ValueError('Saída Iberbag sem número oficial arquivado.')
            starts[ident]=event['created_at']
    for ident, when in collected.items():
        order = lines[picks[ident]['line_id']]['order_id']
        if order not in starts or when<starts[order]:
            raise ValueError('Recolha Iberbag anterior à confirmação da preparação.')


    incidents={row['id']:row for row in data['stock_incidents']}
    documents={row['order_id']:row for row in data['dispatch_documents']}
    for row in data['iberbag_pick_proofs']:
        incident=incidents.get(row['incident_id'])
        pick=picks.get(incident['pick_id']) if incident else None
        order=lines[pick['line_id']]['order_id'] if pick else None
        document=documents.get(order)
        if (not valid_actor(row) or not incident or incident['context_id']!=1 or incident['status']!='resolved'
                or row['created_at']!=incident['resolved_at'] or row['reason']!=incident['resolution']
                or order not in starts or not document or document['sha256']!=row['document_hash']):
            raise ValueError('Prova específica da divergência Iberbag sem ocorrência ou documento correspondente.')

    if strict:
        validate_stabilized_snapshot(data, orders, commercial, picks, lines, starts, number_history)


def validate_stabilized_snapshot(data, orders, commercial, picks, lines, starts, numbers):
    from collections import Counter, defaultdict
    import json
    import re

    owners={row['id']:row['client_id'] for row in data['storage_contexts']}
    issued={row['reference'] for row in numbers.values()}
    for order in orders.values():
        reference=order['reference']
        if (order['status'] in ('confirmed','cancelled') and owners.get(order['context_id'])==1
                and order['id'] not in commercial and re.fullmatch(r'[0-9]{2}[-/][0-9]{3}',reference)
                and reference.replace('-','/') in issued):
            raise ValueError('Número oficial Iberbag coincide com uma referência histórica.')

    positions={row['id']:row for row in data['physical_locations']}
    access={row['physical_id'] for row in data['physical_location_access'] if row['context_id']==1}
    reviews={row['id']:row for row in data['physical_sharing_reviews']}
    shared_at={positions[ident]['label']:reviews[positions[ident]['review_id']]['confirmed_at'] for ident in access}
    holds=defaultdict(list)
    releases=defaultdict(list)
    for event in data['physical_location_events']:
        if event['context_id']==1 and event['kind'] in ('dispatch_pending','dispatch_release'):
            key=(event['ref_id'],event['stock_id'])
            (holds if event['kind']=='dispatch_pending' else releases)[key].append(event)
    for collection in data['iberbag_pick_collections']:
        pick=picks[collection['pick_id']]
        order=lines[pick['line_id']]['order_id']
        key=(order,pick['stock_id'])
        when=collection['created_at']
        shared_since=shared_at.get(pick['local'])
        if shared_since and shared_since<=when and not holds.get(key):
            raise ValueError('Recolha Iberbag sem atribuição física original.')
        for hold in holds.get(key,()):
            matched=any(
                release['physical_id']==hold['physical_id'] and release['id']>hold['id']
                and release['actor_id']==collection['actor_id'] and release['reason']==collection['reason']
                and release['created_at']>=when
                and json.loads(release['before_state'])['state']=='awaiting_collection'
                and json.loads(release['before_state'])['source_id']==order
                and json.loads(release['before_state'])['stock_id']==pick['stock_id']
                and json.loads(release['after_state'])['state']=='free'
                for release in releases.get(key,())
            )
            if not matched:
                raise ValueError('Recolha Iberbag sem libertação correspondente da estante.')

    expected=defaultdict(Counter)
    committed=defaultdict(set)
    for pick in picks.values():
        line=lines[pick['line_id']]
        if line['order_id'] not in starts:
            continue
        key=(line['artigo'],line['lote'],pick['carga'],line['stacked'])
        committed[key].add(line['order_id'])
        expected[line['order_id']][(*key,pick['local'])]+=pick['quantidade']

    proof_by_order={row['order_id']:row for row in data['preparation_compensations']}
    adjustments=defaultdict(Counter)
    for row in data['stock_adjustments']:
        if row['context_id']!=1:
            continue
        key=(row['artigo'],row['lote'],row['carga'],row['stacked'])
        adjustments[row['inventory_id']][(*key,row['local'])]+=row['delta']
        for order in committed.get(key,()):
            compensation=proof_by_order.get(order)
            if (row['delta']>0 and starts[order]<=row['created_at'] and not (
                compensation and (compensation['inventory_id']==row['inventory_id']
                                  or compensation['created_at']<=row['created_at'])
            )):
                raise ValueError('Ajuste positivo de grupo comercial Iberbag por reconciliar.')
    for order, proof in proof_by_order.items():
        if order in starts and (not expected[order] or expected[order]!=adjustments[proof['inventory_id']]):
            raise ValueError('Compensação Iberbag sem ajustes físicos que reproduzam a preparação.')
