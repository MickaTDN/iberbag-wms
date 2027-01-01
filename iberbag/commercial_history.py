"""Reconcile Iberbag commercial commitments and their shared-rack events."""
from collections import Counter, defaultdict
import json

from sqlalchemy import inspect, select


def check_database_history(connection):
    """Read only the historical evidence needed by upgrade and server startup."""
    from .database import Base

    fields = {
        'dispatch_orders': 'id status confirmed_at office',
        'dispatch_lines': 'id order_id artigo lote stacked',
        'dispatch_picks': 'id line_id carga local stock_id quantidade',
        'dispatch_documents': 'order_id stock_versions',
        'pending_allocations': 'receipt_line_id pending_id created_at',
        'customer_pending': 'id line_id',
        'receipts': 'id code',
        'receipt_lines': 'id receipt_id artigo lote',
        'stock_adjustments': 'id inventory_id stock_id artigo lote carga local stacked delta after actor created_at',
        'preparation_compensations': 'order_id inventory_id actor created_at',
        'physical_inventories': 'id status applied_by',
        'inventory_scopes': 'id inventory_id local clock counted',
        'inventory_counts': 'scope_id artigo lote carga stacked quantidade pending',
        'iberbag_loading_events': 'order_id kind',
        'iberbag_pick_collections': 'pick_id actor_id reason created_at',
        'physical_location_events': 'id physical_id kind ref_id stock_id actor_id reason before_state after_state created_at',
        'physical_locations': 'id label review_id',
        'physical_location_access': 'context_id physical_id',
        'physical_sharing_reviews': 'id confirmed_at',
    }
    inspector=inspect(connection)
    if inspector.has_table('iberbag_allocation_events'):
        fields.update(
            iberbag_allocation_events='kind credited_stock_id source quantity created_at',
            stock_transfers='source_stock_id status confirmed_at quantidade',
            receipt_corrections='stock_id kind quantity created_at',
        )
    if inspector.has_table('iberbag_dispatch_revisions'):
        fields.update(iberbag_dispatch_revisions='id order_id created_at',
                      iberbag_dispatch_moves='revision_id kind line_id lot load')
    data = {}
    for name, names in fields.items():
        table = Base.metadata.tables[name]
        columns = [table.c[column] for column in names.split()]
        query = select(*columns)
        if 'context_id' in table.c:
            if 'context_id' not in names.split():
                query = query.add_columns(table.c.context_id)
            query = query.where(table.c.context_id == 1)
        if name == 'physical_location_events':
            query = query.where(table.c.kind.in_(('dispatch_pending','dispatch_release')))
        if name == 'iberbag_allocation_events':
            query = query.where(table.c.kind=='release')
        data[name] = connection.execute(query).mappings().all()
    validate_history(data)


def iberbag_rows(data, name):
    return (row for row in data.get(name,()) if row['context_id']==1)


def validate_history(data):
    orders = {row['id']:row for row in iberbag_rows(data,'dispatch_orders') if row['status']=='confirmed'}
    lines = {row['id']:row for row in iberbag_rows(data,'dispatch_lines')}
    picks = {row['id']:row for row in iberbag_rows(data,'dispatch_picks')}
    validate_commitments(data,orders,lines,picks)
    validate_releases(data,lines,picks)


def validate_commitments(data, orders, lines, picks):
    historical = defaultdict(list)
    plan = defaultdict(Counter)
    for pick in picks.values():
        line=lines[pick['line_id']]
        order=orders.get(line['order_id'])
        if order:
            key=(line['artigo'],line['lote'],pick['carga'],line['stacked'])
            historical[key].append((order['id'],order['confirmed_at']))
            plan[order['id']][(*key,pick['local'])]+=pick['quantidade']
    pending={row['id']:row for row in iberbag_rows(data,'customer_pending')}
    receipts={row['id']:row for row in iberbag_rows(data,'receipts')}
    received={row['id']:row for row in iberbag_rows(data,'receipt_lines')}
    for alloc in iberbag_rows(data,'pending_allocations'):
        demand=lines[pending[alloc['pending_id']]['line_id']]
        origin=received[alloc['receipt_line_id']]
        load=receipts[origin['receipt_id']]['code']
        historical[(origin['artigo'],origin['lote'],load,demand['stacked'])].append((None,alloc['created_at']))
    revisions={row['id']:row for row in iberbag_rows(data,'iberbag_dispatch_revisions')}
    for move in iberbag_rows(data,'iberbag_dispatch_moves'):
        if move['kind']=='add':
            line=lines[move['line_id']]
            revised=revisions[move['revision_id']]
            historical[(line['artigo'],move['lot'],move['load'],line['stacked'])].append(
                (revised['order_id'],revised['created_at']))

    credits=defaultdict(list)
    for row in iberbag_rows(data,'stock_adjustments'):
        credits[row['inventory_id']].append(row)
    compensated=validated_compensations(data,orders,plan,credits)
    if any(revision['order_id'] in compensated and revision['created_at']<=compensated[revision['order_id']]['created_at']
           for revision in revisions.values()):
        raise ValueError('Compensação legada incompatível com a revisão comercial da saída.')
    by_inventory={proof['inventory_id']:order for order,proof in compensated.items()}
    releases, reductions = release_movements(data)
    ineligible = {
        event['order_id'] for event in iberbag_rows(data,'iberbag_loading_events')
        if event['kind'] in ('loaded','reopened')
    }
    ineligible.update(lines[picks[event['pick_id']]['line_id']]['order_id']
                      for event in iberbag_rows(data,'iberbag_pick_collections'))
    ineligible.update(lines[row['line_id']]['order_id'] for row in pending.values())
    stock_picks = defaultdict(list)
    for pick in picks.values():
        order = orders.get(lines[pick['line_id']]['order_id'])
        if order:
            stock_picks[pick['stock_id']].append((order,pick['quantidade']))
    for group in credits.values():
        for row in group:
            if row['delta']<=0:
                continue
            key=(row['artigo'],row['lote'],row['carga'],row['stacked'])
            for order, start in historical.get(key,()):
                if start is not None and start>row['created_at']:
                    continue
                compensation_order = by_inventory.get(row['inventory_id'])
                if (order is None and compensation_order not in ineligible and restored_release(
                    row,orders.get(compensation_order),releases,reductions,stock_picks,compensated
                )):
                    continue
                proof=compensated.get(order)
                if not proof or (proof['inventory_id']!=row['inventory_id'] and proof['created_at']>row['created_at']):
                    raise ValueError(f'Ajuste Iberbag #{row["id"]} sem reconciliação do compromisso comercial.')


def release_movements(data):
    releases, reductions = defaultdict(list), defaultdict(list)
    for row in iberbag_rows(data,'iberbag_allocation_events'):
        if row['kind']=='release':
            releases[row['credited_stock_id']].append((row['created_at'],row['source'],row['quantity']))
    if releases:
        for row in iberbag_rows(data,'stock_transfers'):
            if row['status']=='confirmed':
                reductions[row['source_stock_id']].append((row['confirmed_at'],row['quantidade']))
        for row in iberbag_rows(data,'stock_adjustments'):
            if row['delta']<0:
                reductions[row['stock_id']].append((row['created_at'],-row['delta']))
        for row in iberbag_rows(data,'receipt_corrections'):
            if row['kind'] in ('identity','decrease') and row['stock_id'] is not None:
                reductions[row['stock_id']].append((row['created_at'],row['quantity']))
    return releases,reductions


def restored_release(row, order, releases, reductions, stock_picks, compensated):
    """Conservative credit bound at the discount, limited to its immutable stock row."""
    if not order or not order['office'] or not order['confirmed_at']:
        return False
    stock = row['stock_id']
    ordered = order['confirmed_at']
    events = [(when,qty) for when,local,qty in releases[stock] if local==row['local'] and when<ordered]
    if not events or sum(qty for pick_order,qty in stock_picks[stock] if pick_order['id']==order['id'])!=row['delta']:
        return False
    first = min(when for when,_ in events)
    spent = sum(qty for when,qty in reductions[stock] if when is not None and first<=when<=ordered)
    for prior, qty in stock_picks[stock]:
        if prior['id']==order['id'] or not prior['confirmed_at'] or not first<=prior['confirmed_at']<=ordered:
            continue
        proof = compensated.get(prior['id'])
        if not proof or proof['created_at']>=ordered:
            spent += qty
    return sum(qty for _,qty in events)-spent>=row['delta']


def validated_compensations(data, orders, plan, credits):
    docs={row['order_id']:row for row in iberbag_rows(data,'dispatch_documents')}
    inventory={row['id']:row for row in iberbag_rows(data,'physical_inventories')}
    scopes={(row['inventory_id'],row['local']):row for row in iberbag_rows(data,'inventory_scopes')}
    observed={(row['scope_id'],row['artigo'],row['lote'],row['carga'],row['stacked']):row['quantidade']
              for row in iberbag_rows(data,'inventory_counts') if not row['pending']}
    confirmed={}
    for proof in iberbag_rows(data,'preparation_compensations'):
        order=proof['order_id']
        ident=proof['inventory_id']
        expected=plan.get(order)
        docket=docs.get(order)
        used=inventory.get(ident)
        confirmed_at = orders.get(order,{}).get('confirmed_at')
        if (not expected or not docket or not used or used['status']!='applied' or used['applied_by']!=proof['actor']
                or (confirmed_at is not None and proof['created_at']<confirmed_at)):
            raise ValueError(f'Compensação Iberbag #{order} sem inventário aprovado e documento de origem.')
        versions=json.loads(docket['stock_versions'])
        actual=Counter()
        for row in credits[ident]:
            key=(row['artigo'],row['lote'],row['carga'],row['stacked'])
            scope=scopes.get((ident,row['local']))
            if (row['delta']<=0 or row['actor']!=proof['actor'] or not scope or not scope['counted']
                    or versions.get(row['local'])!=scope['clock']
                    or observed.get((scope['id'],*key))!=row['after']):
                raise ValueError(f'Compensação Iberbag #{order} sem prova física correspondente.')
            actual[(*key,row['local'])]+=row['delta']
        if expected!=actual:
            raise ValueError(f'Compensação Iberbag #{order} diverge dos grupos da saída original.')
        confirmed[order]=proof
    return confirmed


def validate_releases(data, lines, picks):
    modern={row['order_id'] for row in iberbag_rows(data,'iberbag_loading_events') if row['kind']=='confirmed'}
    positions={row['id']:row for row in data['physical_locations']}
    access={row['physical_id'] for row in iberbag_rows(data,'physical_location_access')}
    reviews={row['id']:row for row in data['physical_sharing_reviews']}
    shared_at={positions[ident]['label']:reviews[positions[ident]['review_id']]['confirmed_at'] for ident in access}
    holds=defaultdict(list)
    releases=defaultdict(list)
    for event in iberbag_rows(data,'physical_location_events'):
        if event['ref_id'] not in modern or event['kind'] not in ('dispatch_pending','dispatch_release'):
            continue
        key=(event['ref_id'],event['stock_id'])
        (holds if event['kind']=='dispatch_pending' else releases)[key].append(event)

    matched=set()
    for collection in iberbag_rows(data,'iberbag_pick_collections'):
        pick=picks[collection['pick_id']]
        order=lines[pick['line_id']]['order_id']
        key=(order,pick['stock_id'])
        since=shared_at.get(pick['local'])
        if not holds.get(key) and (not since or since>collection['created_at']):
            continue
        if key in matched or order not in modern or len(holds.get(key,()))!=1 or len(releases.get(key,()))!=1:
            raise ValueError(f'Recolha Iberbag #{collection["pick_id"]} sem libertação correspondente e exclusiva.')
        hold,=holds[key]
        release,=releases[key]
        before=json.loads(release['before_state'])
        after=json.loads(release['after_state'])
        if (pick['quantidade']!=1 or hold['physical_id'] not in access
                or positions[hold['physical_id']]['label']!=pick['local']
                or release['physical_id']!=hold['physical_id'] or release['id']<=hold['id']
                or release['actor_id']!=collection['actor_id'] or release['reason']!=collection['reason']
                or not hold['created_at']<=collection['created_at']<=release['created_at']
                or (before['state'],before['context_id'],before['stock_id'],before['source_kind'],before['source_id'])
                    !=('awaiting_collection',1,pick['stock_id'],'dispatch',order)
                or (after['state'],after['context_id'],after['stock_id'],after['source_kind'],after['source_id'])
                    !=('free',None,None,None,None)):
            raise ValueError(f'Recolha Iberbag #{collection["pick_id"]} sem libertação correspondente e exclusiva.')
        matched.add(key)
    if releases.keys()-matched:
        raise ValueError('Evento de libertação Iberbag sem recolha física correspondente.')
