"""Reconcile immutable dispatch revisions and their physical evidence after logical restore."""
from collections import defaultdict
from hashlib import sha256
import json

from .iberbag_dispatch_revisions import DOCUMENTS, OFFICE, require_replacement_quantities


def invalid():
    raise ValueError('Histórico de revisão Iberbag divergente do documento, dos movimentos ou da prova física.')


def validate_snapshot(data, *, legacy_rack_releases=False):
    headers=data.get('iberbag_dispatch_revisions',[])
    moves=data.get('iberbag_dispatch_moves',[])
    pending=defaultdict(list)
    by_pending={}
    for row in data['customer_pending']:
        if row.get('revision_move_id') is not None:
            pending[row['revision_move_id']].append(row)
            by_pending[row['id']]=row['revision_move_id']
    rack_events=defaultdict(list)
    for row in data['physical_location_events']:
        if row['kind'] in {'revision_pick','revision_return','revision_release'}:
            rack_events[row['ref_id']].append(row)
    if not headers and not moves and not pending and not rack_events:
        return
    by_revision=defaultdict(list)
    for row in moves:
        by_revision[row['revision_id']].append(row)
    racks={row['id']:row['label'] for row in data['physical_locations']}
    orders={row['id']:row for row in data['dispatch_orders']}
    lines={row['id']:row for row in data['dispatch_lines']}
    stocks={row['id']:row for row in data['stock']}
    receipt_lines={row['id']:row for row in data['receipt_lines']}
    move_ids={row['id']:row for row in moves}
    for allocation in data['pending_allocations']:
        origin_id=by_pending.get(allocation['pending_id'])
        if origin_id is not None:
            move=move_ids.get(origin_id)
            receipt=receipt_lines.get(allocation['receipt_line_id'],{})
            if not move or receipt.get('lote')!=move['pending_lot']:
                invalid()
    allocations={row['id']:row for row in data['pending_allocations']}
    for event in data['iberbag_allocation_events']:
        target=by_pending.get(event['target_pending'])
        if event['kind']=='reassign' and target is not None:
            allocation=allocations.get(event['allocation_id'],{})
            receipt=receipt_lines.get(allocation.get('receipt_line_id'),{})
            move=move_ids.get(target)
            if not move or receipt.get('lote')!=move['pending_lot']:
                invalid()
    actors={row['id']:row['username'] for row in data['users']}
    originals={row['order_id'] for row in data['dispatch_documents']}
    legacy={}
    for row in sorted(data['iberbag_loading_events'],key=lambda item:item['id']):
        legacy[row['order_id']]=row
    collected={row['pick_id'] for row in data['iberbag_pick_collections']}
    groups=defaultdict(dict)
    for row in data['dispatch_picks']:
        line=lines[row['line_id']]
        if row['context_id']==1:
            groups[line['order_id']][f"p:{row['id']}"]=dict(line_id=line['id'],stock_id=row['stock_id'],
                lot=line['lote'],load=row['carga'],location=row['local'],quantity=row['quantidade'],
                collected=row['id'] in collected)
    reports={}
    settled=set()
    incidents={row['id']:row for row in data['stock_incidents']}
    previous={}
    numbers=defaultdict(int)
    active={}
    last_time={}
    unproved={}
    for header in sorted(headers,key=lambda item:item['id']):
        ident,kind,order,actor=map(header.get,('id','kind','order_id','actor_id'))
        base=legacy.get(order)
        flags=orders.get(order,{})
        if (header['context_id']!=1 or order not in originals or not base or base['id']!=header['legacy_version']
                or flags.get('context_id')!=1 or not flags.get('office') or flags.get('status')!='confirmed'
                or actor not in actors or header['previous_id']!=previous.get(order,0)
                or not header['reason'].strip() or header['created_at']<last_time.get(order,base['created_at'])):
            invalid()
        try:
            command=json.loads(header['command'])
        except (ValueError,TypeError):
            invalid()
        if not isinstance(command,dict) or (command.get('kind'),command.get('reason'))!=(kind,header['reason']):
            invalid()
        before=active.get(order,base['kind'])
        stage={'reopen':'reopened','loaded':'loaded','partial':'loaded','cancel':'cancelled'}.get(kind,before)
        if (kind not in OFFICE|{'loaded','collect','report'} or stage!=header['stage']
                or (before!='loaded' if kind=='reopen' else kind!='vacate' and before not in {'confirmed','reopened'})
                or (kind in {'reopen','loaded','partial','vacate'} and command.get('physical') is not True)):
            invalid()
        if kind in DOCUMENTS:
            numbers[order]+=1
            pdf=header['pdf']
            if not pdf or not pdf.startswith(b'%PDF-') or sha256(pdf).hexdigest()!=header['sha256'] or numbers[order]!=header['number']:
                invalid()
        elif any(header[key] is not None for key in ('pdf','sha256','number')):
            invalid()
        current=groups[order]
        batch=sorted(by_revision.pop(ident,[]),key=lambda item:item['id'])
        allowed={'revise':{'missing','return','add'},'partial':{'missing','return'},'cancel':{'missing','return'},
                 'collect':{'collect'},'report':{'report'},'verify':{'verify'},'vacate':{'vacate'},'loaded':set(),'reopen':set()}
        changes=command.get('moves')
        if not isinstance(changes,list) or any(not isinstance(change,dict) for change in changes):
            invalid()
        if (kind in {'collect','report','verify','vacate'} and len(batch)!=1 or kind=='revise' and not batch
                or kind=='partial' and not any(m['kind']=='missing' for m in batch)
                or len(changes)!=sum(m['kind']!='add' for m in batch)):
            invalid()
        for move in batch:
            action,key,line_id,units=map(move.get,('kind','group_key','line_id','quantity'))
            line=lines.get(line_id,{})
            stock=stocks.get(move['stock_id'],{})
            if (move['context_id']!=1 or action not in allowed[kind] or line.get('order_id')!=order or units<=0
                    or (stock.get('context_id'),stock.get('artigo'),stock.get('lote'),stock.get('carga'),stock.get('stacked'))
                       !=(1,line.get('artigo'),move['lot'],move['load'],line.get('stacked'))):
                invalid()
            if action=='add':
                current[f"m:{move['id']}"]={field:move[field] for field in ('line_id','stock_id','lot','load','location','quantity','collected')}
            else:
                group=unproved.pop((order,key),None) if action=='vacate' else current.get(key)
                if (not group or units>group['quantity'] or any(move[f]!=group[f] for f in
                    ('line_id','stock_id','lot','load','location','collected'))):
                    invalid()
                if not any((c.get('group'),c.get('kind'),c.get('quantity'),c.get('pending_lot'),c.get('evidence'),c.get('outcome'))
                           ==(key,action,units,move['pending_lot'],move['evidence'],move['outcome'])
                           and (action!='vacate' or c.get('location')==move['observed_location']==move['location'])
                           for c in changes):
                    invalid()
                if action=='vacate' and (units!=group['quantity'] or move['collected'] or not move['evidence'].strip()):
                    invalid()
                if action=='report':
                    reports[move['id']]=(order,key,units,move['collected'])
                if action=='collect':
                    if group['collected'] or units!=group['quantity']:
                        invalid()
                    group['collected']=True
                if action in ('missing','verify'):
                    reference=(move['incident_id'],move['report_id'])
                    incident=incidents.get(reference[0])
                    if reference in settled or (reference[0] is None)==(reference[1] is None):
                        invalid()
                    if reference[1] is not None:
                        if reports.pop(reference[1],None)!=(order,key,units,move['collected']):
                            invalid()
                    elif not incident or incident['context_id']!=1 or (key,units)!=(f"p:{incident['pick_id']}",incident['quantidade']):
                        invalid()
                    settled.add(reference)
                    if action=='verify' and move['collected'] and (
                        before!='reopened' or command.get('physical') is not True or move['observed_location']!='Chão'
                        or reference[1] is None and (base['kind']!='reopened' or incident['created_at']<base['created_at'])
                    ):
                        invalid()
                    if action=='missing' and not legacy_rack_releases and not move['collected'] and move['location'] in racks.values():
                        unproved[order,key]=move
                if action in ('return','missing'):
                    group['quantity']-=units
                if action=='return':
                    target=stocks.get(move['credit_stock_id'],{})
                    fields=('context_id','artigo','lote','carga','stacked')
                    if (any(target.get(f)!=stock.get(f) for f in fields)
                            or move['observed_location']!=target.get('local')
                            or not move['evidence'].strip()
                            or not move['collected'] and move['observed_location']!=move['location']):
                        invalid()
            links=pending.pop(move['id'],[])
            if action=='missing' and move['outcome']=='pending':
                if (len(links)!=1 or not move['pending_lot'] or
                    (links[0]['context_id'],links[0]['line_id'],links[0]['quantidade'],links[0]['actor'],links[0]['created_at'])
                    !=(1,line_id,units,actors[actor],header['created_at'])):
                    invalid()
            elif links or move['pending_lot'] is not None:
                invalid()
            events=rack_events.pop(move['id'],[])
            event_kind={'add':'revision_pick','return':'revision_return'}.get(action)
            if (action in ('collect','vacate') or legacy_rack_releases and action=='missing') and not move['collected']:
                event_kind='revision_release'
            location=move['observed_location'] if action=='return' else move['location']
            if events:
                if len(events)!=1:
                    invalid()
                event=events[0]
                if (event['context_id'],event['kind'],event['actor_id'],event['created_at'],event['stock_id'],racks.get(event['physical_id']))!=(
                    1,event_kind,actor,header['created_at'],move['credit_stock_id'] or move['stock_id'],location):
                    invalid()
                if action=='vacate':
                    try:
                        previous_rack=json.loads(event['before_state'])
                        released_rack=json.loads(event['after_state'])
                    except (ValueError,TypeError):
                        invalid()
                    source=('dispatch',order) if key.startswith('p:') else ('dispatch_revision',int(key[2:]))
                    if (previous_rack.get('state'),previous_rack.get('context_id'),previous_rack.get('stock_id'),
                        previous_rack.get('source_kind'),previous_rack.get('source_id'))!=(
                            'awaiting_collection',1,move['stock_id'],*source):
                        invalid()
                    if (released_rack.get('state'),released_rack.get('context_id'),released_rack.get('stock_id'))!=('free',None,None):
                        invalid()
            elif event_kind and location in racks.values():
                invalid()
        try:
            require_replacement_quantities(batch,[move for move in batch if move['kind']=='add'])
        except ValueError:
            invalid()
        remaining=[group for group in current.values() if group['quantity']>0]
        if kind in {'loaded','partial'} and (not remaining or any(not group['collected'] for group in remaining)):
            invalid()
        if kind=='cancel' and remaining:
            invalid()
        if kind in {'cancel','loaded','partial'} and any(value[0]==order for value in reports.values()):
            invalid()
        active[order]=stage
        previous[order]=ident
        last_time[order]=header['created_at']
    states={row['physical_id']:row for row in data['physical_location_state']}
    for (order,key),move in unproved.items():
        physical=next((pid for pid,label in racks.items() if label==move['location']),None)
        rack=states.get(physical,{})
        source=('dispatch',order) if key.startswith('p:') else ('dispatch_revision',int(key[2:]))
        if (rack.get('state'),rack.get('context_id'),rack.get('stock_id'),rack.get('source_kind'),rack.get('source_id'))!=(
            'awaiting_collection',1,move['stock_id'],*source):
            invalid()
    if by_revision or pending or rack_events:
        invalid()
