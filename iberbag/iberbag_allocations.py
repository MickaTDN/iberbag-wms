"""Physical locations and office decisions for Iberbag material excluded from free stock."""
from collections import Counter, defaultdict
import json
import re
from sqlalchemy import func, inspect, select, text

from . import commercial, iberbag_loading
from .database import (AllocationCollection, Audit, DispatchLine, IberbagAllocationEvent, PendingAllocation,
                       Receipt, ReceiptCorrection, ReceiptLine, context_id, now_utc)
from .inventorying import clock
from .receiving import (ReceivingError, canonical_location, operation, quantity, request_key, required,
                        required_note)
from .stacked import flag
from .transfer import fingerprint

ACTIONS = {'locate', 'move', 'reassign', 'hold', 'release', 'collect', 'resolve'}
OFFICE = ACTIONS - {'move', 'collect'}
PROVEN = {'locate', 'reassign', 'release', 'resolve'}
TERMINAL = {'release', 'collect'}


def available(db):
    if context_id(db) != 1:
        return False
    if 'iberbag_allocations_available' not in db.info:
        connection = db.connection()
        found = inspect(connection).has_table(IberbagAllocationEvent.__tablename__)
        if not found and inspect(connection).has_table('alembic_version') and db.scalar(text(
            "SELECT count(*) FROM alembic_version WHERE version_num IN ('ddn_0034','ddn_0035','ddn_0036','ddn_0037')"
        )):
            raise ReceivingError('A base está sem o livro obrigatório de atribuições físicas.', 503)
        db.info['iberbag_allocations_available'] = found
    return db.info['iberbag_allocations_available'] and db.bind.dialect.name == 'postgresql'


def positions(db, allocation_id):
    return [dict(row) for row in db.execute(text(
        'SELECT pending_id,local,units FROM ddn_iberbag_allocation_positions(:root) ORDER BY local,pending_id'
    ), {'root': allocation_id}).mappings()]


def item(db, allocation_id):
    allocation = db.get(PendingAllocation, allocation_id)
    if not available(db) or not allocation:
        raise ReceivingError('Atribuição Iberbag/Ovar inexistente ou indisponível.', 404)
    line = db.get(ReceiptLine, allocation.receipt_line_id)
    return allocation, line, db.get(Receipt, line.receipt_id)


def compatible(db, line, stacked):
    demands = commercial.pending_rows(db, include_date=True)
    decisions = iberbag_loading.pending_decisions(db, [pending.id for pending, *_ in demands])
    revised_lots = commercial.revised_pending_lots(db, [pending.id for pending, *_ in demands])
    matches = []
    for pending, demand, order, info in demands:
        decision = decisions.get(pending.id)
        lot=revised_lots.get(pending.id,demand.lote)
        if (demand.artigo != line.artigo or lot not in ('', line.lote) or demand.stacked != stacked
                or order.status != 'confirmed' or (decision and decision.kind == 'cancel')):
            continue
        balance = pending.quantidade - commercial.satisfied(db, pending.id)
        if balance > 0:
            matches.append(dict(id=pending.id, order=order.reference, customer=info.customer,
                                lot=lot, date=decision.loading_date if decision else info.loading_date,
                                balance=balance, decision=decision.id if decision else None))
    return matches


def description(db, allocation_id):
    allocation, line, receipt = item(db, allocation_id)
    from .database import CustomerPending
    original = db.get(DispatchLine, db.get(CustomerPending, allocation.pending_id).line_id)
    from .receipt_corrections import open_occurrences
    occurrence_ids = db.scalars(open_occurrences(db).where(ReceiptCorrection.__table__.c.line_id == line.id)).all()
    located = positions(db, allocation.id)
    demand_ids = {row['pending_id'] for row in located} | {allocation.pending_id}
    orders = {pending.id: dict(id=order.id,reference=order.reference,customer=info.customer)
              for pending,_,order,info in commercial.pending_rows(db) if pending.id in demand_ids}
    return dict(allocation=allocation, line=line, receipt=receipt, stacked=original.stacked,
                positions=located, orders=orders, options=compatible(db, line, original.stacked),
                occurrences=occurrence_ids, history=db.scalars(select(IberbagAllocationEvent).where(
                    IberbagAllocationEvent.allocation_id == allocation.id).order_by(IberbagAllocationEvent.id)).all())


def fields(db, actor, data):
    kind = data.get('kind')
    if kind not in ACTIONS or (kind in OFFICE and actor.role != 'admin'):
        raise ReceivingError('A decisão comercial é reservada ao escritório Iberbag/Ovar.', 403)
    source = data.get('source') or ''
    if source:
        source = canonical_location(db, source)
    destination = canonical_location(db, data.get('destination')) if kind in ('move', 'locate') else source
    source_pending = quantity(data['source_pending']) if data.get('source_pending') else None
    if kind in ('hold', *TERMINAL):
        target_pending = None
    elif kind == 'reassign':
        target_pending = quantity(data.get('target_pending'))
    else:
        target_pending = source_pending
    observed = {}
    if kind in PROVEN:
        observed = dict(article=required(data.get('article'), 'Artigo observado'), lot=required(data.get('lot'), 'Lote observado'),
                        load=required(data.get('load'), 'Carga comprovada'), position=required(data.get('position'), 'Posição observada'),
                        stacked=flag(data.get('stacked')), quantity=quantity(data.get('observed_quantity')),
                        reference=required_note(data.get('reference'), 'Referência da prova física e comercial'))
    return dict(kind=kind, source=source, destination=destination, source_pending=source_pending,
                target_pending=target_pending, quantity=quantity(data.get('quantity')),
                occurrence_id=quantity(data.get('occurrence_id')) if kind=='resolve' else None,
                reason=required_note(data.get('reason')), evidence=json.dumps(observed, ensure_ascii=False, sort_keys=True))


def reviewed(db, actor, allocation_id, values):
    view = description(db, allocation_id)
    matching = next((p for p in view['positions'] if (p['pending_id'],p['local']) == (
        values['source_pending'],values['source'])), None)
    if not matching or matching['units'] < values['quantity']:
        raise ReceivingError('O grupo já mudou ou a quantidade indicada excede a atribuição.')
    if values['kind'] == 'reassign' and not any(option['id']==values['target_pending'] and
            option['id']!=values['source_pending'] and option['balance'] >= values['quantity'] for option in view['options']):
        raise ReceivingError('A encomenda escolhida é incompatível ou já não tem saldo suficiente.')
    if values['kind'] in PROVEN:
        proof = json.loads(values['evidence'])
        position = values['destination'] if values['kind']=='locate' else values['source']
        if (proof['article'],proof['lot'],proof['load'],proof['position'],proof['stacked'],proof['quantity']) != (
                view['line'].artigo,view['line'].lote,view['receipt'].code,position,view['stacked'],values['quantity']):
            raise ReceivingError('A prova física deve identificar a posição, artigo, lote, carga, tipo e quantidade atribuída.')
    revision = dict(previous_id=view['history'][-1].id if view['history'] else 0,
                    source_clock=clock(db, values['source']), target_clock=clock(db, values['destination']))
    options = view['options'] if values['kind']=='reassign' else []
    payload = [allocation_id, actor.id, values, revision, view['positions'], view['occurrences'], options]
    if values['kind']=='collect' and values['source_pending'] is not None:
        pending_id = values['source_pending']
        decision = iberbag_loading.pending_decisions(db,[pending_id]).get(pending_id)
        payload.append((view['orders'].get(pending_id),decision.id if decision else None))
    digest = fingerprint(payload)
    return view, revision, digest


def review(db, actor, allocation_id, data):
    values = fields(db, actor, data)
    view, _, digest = reviewed(db, actor, allocation_id, values)
    return view, values, digest


def _apply(db, actor, allocation_id, key, values, digest):
    key = request_key(key)
    prior = db.scalar(select(IberbagAllocationEvent).where(IberbagAllocationEvent.request_key==key))
    if prior:
        if (prior.actor_id,prior.allocation_id,prior.reviewed_digest)!=(actor.id,allocation_id,digest) or any(
            getattr(prior, name)!=value for name,value in values.items()
        ):
            raise ReceivingError('Este pedido já foi utilizado com outros dados.')
        return prior.id
    view, revision, expected = reviewed(db, actor, allocation_id, values)
    if digest!=expected:
        raise ReceivingError('A atribuição ou a posição mudou desde a revisão. Rever antes de confirmar.')
    if view['occurrences'] and values['kind'] in {'move','reassign','release','collect'}:
        raise ReceivingError('A atribuição tem uma ocorrência por reconciliar.')
    event = IberbagAllocationEvent(allocation_id=allocation_id, request_key=key, reviewed_digest=digest,
                                   actor_id=actor.id, created_at=now_utc(), **values, **revision)
    db.add(event)
    db.flush()
    db.add(Audit(username=actor.username, action='DECISAO_ATRIBUICAO_IBERBAG', details=(
        f'Atribuição {allocation_id}, evento {event.id}: {event.kind}. {event.quantity} unidades. {event.reason}')))
    return event.id


@operation
def confirm(db, actor, allocation_id, key, data, digest):
    if not available(db):
        raise ReceivingError('Operação exclusiva de Iberbag/Ovar.', 403)
    if not isinstance(digest,str) or not re.fullmatch(r'[0-9a-f]{64}',digest):
        raise ReceivingError('Rever e reconciliar a posição. A confirmação exige o digest da revisão apresentada.')
    return _apply(db, actor, allocation_id, key, fields(db, actor, data), digest)


def validate_snapshot(data):
    """Replay assignment events and reconcile the independent shared-rack ledger."""
    revisions={row['id']:row for row in data.get('iberbag_dispatch_revisions',())}
    changes={row['id']:row for row in data.get('iberbag_dispatch_moves',()) if row['kind']=='missing'}
    ledger = data['iberbag_allocation_events']
    rack_events = defaultdict(list)
    for row in data['physical_location_events']:
        if row['kind'] in {'allocation_in', 'allocation_out', 'allocation_stock'}:
            rack_events[row['ref_id']].append(row)
    if not ledger and not rack_events:
        return
    allocations = {a['id']: a for a in data['pending_allocations'] if a['context_id']==1}
    pending = {p['id']: p for p in data['customer_pending'] if p['context_id']==1}
    lines = {l['id']: l for l in data['dispatch_lines'] if l['context_id']==1}
    received = {l['id']: l for l in data['receipt_lines'] if l['context_id']==1}
    receipts = {r['id']: r for r in data['receipts'] if r['context_id']==1}
    docs = {r['receipt_id'] for r in data['receipt_documents'] if r['context_id']==1}
    legacy_collections = {c['allocation_id'] for c in data['allocation_collections'] if c['context_id']==1}
    corrections = {c['id']: c for c in data['receipt_corrections'] if c['context_id']==1}
    racks = {r['id']: r['label'] for r in data['physical_locations']}
    stock = {s['id']: s for s in data['stock'] if s['context_id']==1}
    actors = {u['id'] for u in data['users']}
    balances = Counter()
    slices = defaultdict(Counter)
    previous = {}
    positions = {}
    proof_ids = set()
    for root, allocation in allocations.items():
        balances[allocation['pending_id']] += allocation['quantidade']
        if root not in legacy_collections:
            slices[root][(allocation['pending_id'],'')] = allocation['quantidade']

    def invalid(event):
        raise ValueError(f'Histórico de atribuição Iberbag divergente no evento #{event}.')

    keys = set()
    for event in sorted(ledger, key=lambda row: row['id']):
        root, ident, kind = event['allocation_id'], event['id'], event['kind']
        old, new = event['source_pending'], event['target_pending']
        source, destination, amount = event['source'],event['destination'],event['quantity']
        expected = []
        allocation = allocations.get(root)
        if (event['context_id']!=1 or not allocation or event['actor_id'] not in actors or kind not in ACTIONS|{'receive'}
                or event['previous_id']!=previous.get(root,0) or event['created_at']<allocation['created_at']
                or amount<=0 or slices[root][old,source]<amount or event['request_key'] in keys
                or (bool(event['occurrence_id']))!=(kind=='resolve')):
            invalid(ident)
        keys.add(event['request_key'])
        previous[root] = ident
        origin = received[allocation['receipt_line_id']]
        stacked = lines[pending[allocation['pending_id']]['line_id']]['stacked']
        if (stacked and (source not in ('','Chão') or destination not in ('','Chão'))
                or (source not in ('','Chão') and amount!=1) or (destination not in ('','Chão') and amount!=1)):
            invalid(ident)
        if kind in PROVEN:
            proof = json.loads(event['evidence'])
            place = destination if kind=='locate' else source
            if (proof.get('article'),proof.get('lot'),proof.get('load'),proof.get('stacked'),proof.get('quantity'),proof.get('position')) != (
                origin['artigo'],origin['lote'],receipts[origin['receipt_id']]['code'],stacked,amount,place
            ) or not str(proof.get('reference','')).strip() or origin['receipt_id'] not in docs:
                invalid(ident)
        if kind=='receive' and (source!='' or destination!='Chão' or new!=old or old!=allocation['pending_id']
                or event['previous_id'] or amount!=allocation['quantidade']):
            invalid(ident)
        if kind in ('move','locate') and (source==destination or not destination or (kind=='locate')!=(not source) or old!=new):
            invalid(ident)
        if kind not in ('receive','move','locate') and source!=destination:
            invalid(ident)
        if kind in ('collect','hold','release') and (new is not None or (kind!='release' and old is None)):
            invalid(ident)
        if kind in TERMINAL|{'reassign','resolve'} and not source:
            invalid(ident)
        if kind=='release':
            credit = stock.get(event['credited_stock_id'])
            if (not credit or event['credit_before'] is None or not 0<=event['credit_before']<=2147483647-amount
                or (credit['artigo'],credit['lote'],credit['carga'],credit['stacked'],credit['local'])!=(
                    origin['artigo'],origin['lote'],receipts[origin['receipt_id']]['code'],stacked,source)):
                invalid(ident)
        elif event['credited_stock_id'] is not None or event['credit_before'] is not None:
            invalid(ident)
        if kind=='resolve':
            proof_id = event['occurrence_id']
            correction = corrections.get(proof_id)
            if (not correction or correction['kind']!='occurrence' or correction['stock_id'] is not None
                    or correction['line_id']!=origin['id'] or amount!=allocation['quantidade'] or old!=new
                    or correction['quantity']!=amount or origin['quantidade']!=amount
                    or old!=allocation['pending_id'] or proof_id in proof_ids or event['created_at']<correction['created_at']):
                invalid(ident)
            proof_ids.add(proof_id)
        else:
            slices[root][old,source]-=amount
            if kind not in TERMINAL:
                slices[root][new,destination]+=amount
        if old is not None and kind in ('reassign','hold','release'):
            balances[old]-=amount
        if kind=='reassign':
            target = pending.get(new)
            if not target or old==new or target['created_at']>event['created_at']:
                invalid(ident)
            target_line = lines[target['line_id']]
            effective_lot=target_line['lote']
            if target.get('revision_move_id') is not None:
                change=changes.get(target['revision_move_id'])
                header=revisions.get(change['revision_id']) if change else None
                if (not change or not header or change['context_id']!=1 or change['line_id']!=target_line['id']
                        or change['outcome']!='pending' or not change['pending_lot']
                        or target['created_at']!=header['created_at'] or header['created_at']>event['created_at']):
                    invalid(ident)
                effective_lot=change['pending_lot']
            if (target_line['artigo']!=origin['artigo'] or effective_lot not in ('',origin['lote'])
                    or target_line['stacked']!=stacked):
                invalid(ident)
            balances[new]+=amount
        if source not in ('','Chão') and kind in TERMINAL|{'move'}:
            if positions.pop(source,None)!=root:
                invalid(ident)
            expected.append(('allocation_stock' if kind=='release' else 'allocation_out',source))
        if destination not in ('','Chão') and kind in ('locate','move'):
            if destination in positions:
                invalid(ident)
            positions[destination]=root
            expected.append(('allocation_in', destination))
        events = rack_events.pop(ident,[])
        if Counter(expected)!=Counter((r['kind'],racks.get(r['physical_id'])) for r in events) or any(
            (r['context_id'],r['actor_id'],r['reason'],r['created_at']) != (1,event['actor_id'],event['reason'],event['created_at'])
            for r in events
        ):
            invalid(ident)
        for row in events:
            before, after = json.loads(row['before_state']),json.loads(row['after_state'])
            if row['kind']=='allocation_in':
                if before['state']!='free' or (after['state'],after['source_kind'],after['source_id'],after['stock_id']) != (
                    'pending_putaway','iberbag_allocation',root,None
                ):
                    invalid(ident)
            elif (before['state'],before['source_kind'],before['source_id']) != ('pending_putaway','iberbag_allocation',root):
                invalid(ident)
            elif row['kind']=='allocation_stock':
                if (after['state'],after['source_kind'],after['stock_id'],row['stock_id'])!=(
                    'occupied','stock',event['credited_stock_id'],event['credited_stock_id']
                ):
                    invalid(ident)
            elif after['state']!='free':
                invalid(ident)
    current = {racks[r['physical_id']]:r['source_id'] for r in data['physical_location_state']
               if r['source_kind']=='iberbag_allocation' and r['context_id']==1}
    if rack_events or current!=positions or any(balance<0 or balance>pending[key]['quantidade'] for key,balance in balances.items()):
        raise ValueError('Saldos e ocupação física das atribuições Iberbag por reconciliar.')
