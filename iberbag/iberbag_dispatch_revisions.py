"""Office revisions and traced physical operations on confirmed Iberbag dispatches."""
from collections import defaultdict
from hashlib import sha256
import json
from types import SimpleNamespace

from sqlalchemy import inspect, select, text

from . import commercial, dispatching, iberbag_loading
from .database import (Audit, CustomerPending, DispatchDocument, DispatchLine, DispatchOrder, IberbagDispatchMove,
                       IberbagDispatchRevision, PreparationCompensation, Stock, StockIncident, now_utc)
from .inventorying import clock
from .lots import resolve
from .physical_locations import common_state
from .receiving import (ReceivingError, canonical_location, office_only, operation, quantity,
                        request_key, required, required_note)

DOCUMENTS = {'revise', 'partial', 'cancel', 'loaded'}
OFFICE = {'revise', 'partial', 'cancel', 'reopen', 'verify', 'vacate'}


def available(db):
    if db.connection().dialect.name!='postgresql' or not office_only(db):
        return False
    if 'dispatch_revisions_available' not in db.info:
        db.info['dispatch_revisions_available']=inspect(db.connection()).has_table(IberbagDispatchRevision.__tablename__)
    return db.info['dispatch_revisions_available']


def latest(db, order_id):
    if not available(db):
        return None
    return db.scalar(select(IberbagDispatchRevision).where(IberbagDispatchRevision.order_id==order_id)
                     .order_by(IberbagDispatchRevision.id.desc()).limit(1))


def physical_proofs(db):
    if 'dispatch_physical_proofs' not in db.info:
        db.info['dispatch_physical_proofs']=bool(available(db) and db.scalar(
            text("SELECT to_regprocedure('ddn_iberbag_rack_vacancies(integer)') IS NOT NULL")))
    return db.info['dispatch_physical_proofs']


def rows(db, function, order_id):
    return [dict(row) for row in db.execute(text(f'SELECT * FROM {function}(:shipment)'),
                                             {'shipment':order_id}).mappings()]


def describe(db, order_id):
    if not available(db):
        raise ReceivingError('Revisões exclusivas de Iberbag/Ovar.',404)
    order=db.get(DispatchOrder,order_id)
    legacy=iberbag_loading.state(db,order_id)
    original=db.get(DispatchDocument,order_id)
    if not order or order.status!='confirmed' or not order.office or not legacy or not original or not commercial.context(db,order_id):
        raise ReceivingError('É necessário um histórico de saída confirmado e rastreável.',409)
    previous=latest(db,order_id)
    groups=rows(db,'ddn_iberbag_revision_groups',order_id)
    incidents=rows(db,'ddn_iberbag_revision_open',order_id)
    vacancies=rows(db,'ddn_iberbag_rack_vacancies',order_id) if physical_proofs(db) else []
    return dict(order=order,legacy=legacy,previous=previous,original=original,groups=groups,incidents=incidents,
                vacancies=vacancies,
                lines={l.id:l for l in dispatching.lines(db,order_id)},stage=previous.stage if previous else legacy.kind)


def normalize(action, reason, physical, removals=(), additions=()):
    if action not in OFFICE|{'loaded','collect','report'} or len(removals)+len(additions)>40:
        raise ReceivingError('Operação inválida ou mais de 40 alterações.',400)
    items=[]
    keys=set()
    for item in removals:
        key=required(item.get('group'),'Grupo')
        kind=item.get('kind')
        if key in keys or kind not in ('return','missing','collect','report','verify','vacate'):
            raise ReceivingError('Indicar uma operação por grupo.',400)
        keys.add(key)
        pending_lot=(item.get('pending_lot') or '').strip()
        if (kind=='missing' and item.get('outcome')=='pending') != bool(pending_lot):
            raise ReceivingError('O escritório deve indicar expressamente o lote do remanescente.')
        if len(pending_lot)>120:
            raise ReceivingError('Lote do remanescente demasiado longo.')
        items.append(dict(group=key,kind=kind,quantity=quantity(item.get('quantity')),
                          location=(item.get('location') or '').strip(),outcome=item.get('outcome') or '',
                          pending_lot=pending_lot or None,
                          evidence=required_note(item.get('evidence'),'Prova física específica')))
    extra=[dict(line=quantity(item.get('line')),lot=required(item.get('lot'),'Lote autorizado'),
                quantity=quantity(item.get('quantity'))) for item in additions]
    return dict(kind=action,reason=required_note(reason),physical=physical is True,moves=items,additions=extra)


def pending_balances(db, order_id):
    items=db.scalars(select(CustomerPending).join(DispatchLine,DispatchLine.id==CustomerPending.line_id).where(
        DispatchLine.order_id==order_id)).all()
    decisions=iberbag_loading.pending_decisions(db,[p.id for p in items])
    return [(p,commercial.satisfied(db,p.id),decisions.get(p.id)) for p in items]


def validate_place(db, location, stock, units):
    from .stacked import validate
    validate(db,stock.stacked,location)
    if location!='Chão' and (units!=1 or common_state(db,location) is None):
        raise ReceivingError('Usar uma posição partilhada reconciliada ou o Chão.')
    from .database import Location
    if not db.scalar(select(Location.id).where(Location.codigo==location,Location.active.is_(True))):
        raise ReceivingError('A localização tem de estar ativa no catálogo.')


def review_movements(db, view, command):
    chosen=[]
    groups={g['group_key']:dict(g) for g in view['groups']}
    vacancies={g['group_key']:g for g in view['vacancies']}
    incidents=defaultdict(list)
    for item in view['incidents']:
        incidents[item['group_key']].append(item)
    stock_seen={}
    for item in command['moves']:
        key, kind, amount=item['group'],item['kind'],item['quantity']
        group=vacancies.get(key) if kind=='vacate' else groups.get(key)
        stage=view['stage']
        if not group or group['quantity']<amount:
            raise ReceivingError('A quantidade ou o grupo mudou. Rever a preparação.')
        stock=db.get(Stock,group['stock_id'])
        source=group['location']
        from .receipt_corrections import require_stock_clear
        require_stock_clear(db,stock.id)
        stock_seen[stock.id]=stock.quantidade
        record=dict(group_key=key,line_id=group['line_id'],stock_id=stock.id,quantity=amount,
                    lot=group['lot'],load=group['load'],location=source,kind=kind,collected=group['collected'],
                    evidence=item['evidence'],observed_location=source,outcome=item['outcome'],incident_id=None,report_id=None,
                    pending_lot=item.get('pending_lot'))
        if kind=='vacate':
            if amount!=group['quantity'] or canonical_location(db,item['location'])!=source or item['outcome']:
                raise ReceivingError('A prova de estante vazia deve identificar a posição retida e o grupo original.')
        elif kind=='return':
            target=canonical_location(db,item['location'])
            validate_place(db,target,stock,amount)
            if not group['collected'] and target!=source:
                raise ReceivingError('O grupo não recolhido só pode regressar ao saldo na posição original.')
            state=common_state(db,target)
            if group['collected'] and state and state['state']!='free':
                raise ReceivingError('A posição comprovada para a arrumação está ocupada.')
            record['observed_location']=target
            group['quantity']-=amount
        elif kind in ('missing','verify'):
            matching=[i for i in incidents[key] if i['quantity']==amount]
            already_collected=group['collected']
            observed='Chão' if already_collected and physical_proofs(db) else source
            if len(matching)!=1 or canonical_location(db,item['location'])!=observed:
                raise ReceivingError('Indicar o local da conferência física e a quantidade da divergência em aberto.')
            incident,=matching
            legacy_incident=db.get(StockIncident,incident['incident_id']) if incident['incident_id'] else None
            observed_after_reopening=incident['report_id'] is not None or (
                legacy_incident and view['legacy'].kind=='reopened' and legacy_incident.created_at>=view['legacy'].created_at
            )
            if kind=='verify' and (item['outcome'] or already_collected and not (
                stage=='reopened' and physical_proofs(db) and command['physical'] and observed_after_reopening
            )):
                raise ReceivingError('A verificação após recolha exige uma ocorrência do carregamento reaberto e conferência presencial explícita.')
            if kind=='missing' and item['outcome'] not in ('pending','cancel','replace'):
                raise ReceivingError('Decidir explicitamente o destino da falta.')
            if item['outcome']=='pending' and (
                not item.get('pending_lot') or resolve(db,item['pending_lot'])!=view['lines'][group['line_id']].artigo
            ):
                raise ReceivingError('Indicar explicitamente um lote reconciliado do artigo da encomenda.')
            record.update(incident_id=incident['incident_id'],report_id=incident['report_id'],observed_location=observed)
            incidents[key].remove(incident)
            if kind=='missing':
                group['quantity']-=amount
        elif kind=='collect':
            if group['collected'] or amount!=group['quantity']:
                raise ReceivingError('Confirmar apenas a recolha integral do grupo que consta da revisão atual.')
            group['collected']=True
        else:
            if incidents[key] or (group['collected'] and stage!='reopened'):
                raise ReceivingError('Já existe uma divergência ou o grupo recolhido requer reabertura.')
        if kind in ('return','collect') and incidents[key]:
            raise ReceivingError('Resolver primeiro a divergência do grupo afetado.')
        chosen.append(record)
    return chosen,groups,incidents,stock_seen


def review_additions(db, view, command, stock_seen):
    picked=[]
    consumed={}
    for request in command['additions']:
        line=view['lines'].get(request['line'])
        if not line or resolve(db,request['lot'])!=line.artigo:
            raise ReceivingError('O lote alternativo tem de pertencer ao mesmo artigo e tipo.')
        wanted=SimpleNamespace(artigo=line.artigo,lote=request['lot'],stacked=line.stacked,quantidade=request['quantity'])
        if dispatching.other_active(db,wanted,view['order'].id):
            raise ReceivingError('Há reservas antigas para o lote alternativo.')
        for stock,_,units in dispatching.fifo(db,wanted,consumed=consumed):
            validate_place(db,stock.local,stock,units)
            stock_seen[stock.id]=stock.quantidade
            picked.append(dict(group_key='',line_id=line.id,stock_id=stock.id,quantity=units,lot=stock.lote,
                load=stock.carga,location=stock.local,kind='add',collected=False,evidence='',observed_location='',
                outcome='',incident_id=None,report_id=None))
    return picked


def require_replacement_quantities(chosen, additions):
    substituted=defaultdict(int)
    replaced_by_line=defaultdict(int)
    for item in chosen:
        if item['outcome']=='replace':
            substituted[item['line_id'],item['lot']]+=item['quantity']
            replaced_by_line[item['line_id']]+=item['quantity']
    added_by_line=defaultdict(int)
    for item in additions:
        added_by_line[item['line_id']]+=item['quantity']
    if (any(added_by_line[line]<units for line,units in replaced_by_line.items())
        or any(sum(row['quantity'] for row in additions if row['line_id']==line and row['lot']!=lot)<units
               for (line,lot),units in substituted.items())):
        raise ReceivingError('A substituição exige a quantidade autorizada de um lote diferente do mesmo artigo.')


def review(db, actor, order_id, command):
    from .transfer import fingerprint

    action=command['kind']
    if action in OFFICE and actor.role!='admin':
        raise ReceivingError('Decisão reservada ao escritório Iberbag/Ovar.',403)
    view=describe(db,order_id)
    before=view['stage']
    if db.get(PreparationCompensation,order_id):
        raise ReceivingError('Saída compensada. O histórico fica disponível para consulta.')
    if action=='reopen':
        if before!='loaded' or not command['physical']:
            raise ReceivingError('Confirmar expressamente que o camião ainda não saiu.')
    elif action=='vacate':
        if not physical_proofs(db) or not command['physical']:
            raise ReceivingError('Confirmar expressamente no local que a estante está totalmente vazia.')
    elif before not in ('confirmed','reopened'):
        raise ReceivingError('O carregamento exige reabertura autorizada ou já está cancelado.')
    if action in ('partial','loaded') and not command['physical']:
        raise ReceivingError('Confirmar fisicamente o carregamento revisto.')
    allowed={'revise':{'missing','return'},'partial':{'missing','return'},'cancel':{'missing','return'},
             'collect':{'collect'},'report':{'report'},'verify':{'verify'},'vacate':{'vacate'},'loaded':set(),'reopen':set()}
    if any(item['kind'] not in allowed[action] for item in command['moves']) or (command['additions'] and action!='revise'):
        raise ReceivingError('Os movimentos não correspondem à operação revista.')
    if action in ('collect','report','verify','vacate') and len(command['moves'])!=1:
        raise ReceivingError('Selecionar apenas um grupo para a ação física.')
    if action=='revise' and not (command['moves'] or command['additions']):
        raise ReceivingError('Indicar os movimentos que devem mudar.')
    chosen,groups,incidents,stock_seen=review_movements(db,view,command)
    additions=review_additions(db,view,command,stock_seen)
    require_replacement_quantities(chosen, additions)
    remaining=[g for g in groups.values() if g['quantity']>0]
    if action=='partial' and not any(m['kind']=='missing' for m in chosen):
        raise ReceivingError('A expedição parcial exige uma falta com decisão explícita.')
    if action in ('loaded','partial') and (not remaining or any(not g['collected'] for g in remaining) or any(incidents.values())):
        raise ReceivingError('Concluir apenas após recolha integral do remanescente e resolução das divergências.')
    if action=='cancel' and (remaining or any(incidents.values()) or any(m['outcome'] not in ('','cancel') for m in chosen)):
        raise ReceivingError('O cancelamento exige decisão para todos os grupos e divergências da saída.')
    pending=pending_balances(db,order_id)
    if action=='cancel' and any(balance for _,balance,_ in pending):
        raise ReceivingError('Reconciliar primeiro as atribuições comerciais em Pendentes.')
    places={m['observed_location'] or m['location'] for m in chosen+additions}|{g['location'] for g in view['groups']}
    clocks={local:clock(db,local) for local in sorted(places)}
    version=view['previous'].id if view['previous'] else 0
    evidence=[order_id,actor.id,view['legacy'].id,version,command,view['groups'],view['incidents'],view['vacancies'],
              chosen,additions,clocks,stock_seen,[(p.id,b,d.id if d else None) for p,b,d in pending]]
    return dict(view=view,chosen=chosen,additions=additions,remaining=remaining,pending=pending,
                digest=fingerprint(evidence),version=version)


def credit_stock(db, move):
    source=db.get(Stock,move['stock_id'])
    local=move['observed_location']
    target=db.scalar(select(Stock).where(Stock.artigo==source.artigo,Stock.lote==source.lote,Stock.carga==source.carga,
                                         Stock.stacked==source.stacked,Stock.local==local))
    if not target:
        target=Stock(artigo=source.artigo,lote=source.lote,carga=source.carga,stacked=source.stacked,local=local,quantidade=0)
        db.add(target)
        db.flush()
    return target.id


def render_revision(db, actor, plan, stamp, number, command):
    from .commercial_pdf import document
    from .stacked import WARNING

    view=plan['view']
    order=view['order']
    info=commercial.context(db,order.id)
    rows_by_destination=defaultdict(list)
    def append(line,units,lot,place,status):
        destination=f'◆ {line.destination}' if line.destination_highlight else line.destination
        rows_by_destination[line.destination_order,line.destination].append(
            (destination,line.artigo,units,lot,place,status))

    groups=plan['remaining']+plan['additions']
    for group in sorted(groups,key=lambda g:(view['lines'][g['line_id']].destination_order,
                                            view['lines'][g['line_id']].destination,g['location'],g['lot'])):
        line=view['lines'][group['line_id']]
        state='Expedido' if command['kind'] in ('loaded','partial') else ('Recolhido' if group['collected'] else 'A recolher')
        place=group['location']+(' · '+WARNING if line.stacked else '')
        append(line,group['quantity'],group['lot'],place,state)
    history=db.scalars(select(IberbagDispatchMove).join(IberbagDispatchRevision).where(
        IberbagDispatchRevision.order_id==order.id,IberbagDispatchMove.kind=='missing').order_by(IberbagDispatchMove.id)).all()
    dispositions={'pending':'Pendente','cancel':'Cancelado','replace':'Lote substituído'}
    for line_id,lot,qty,outcome,pending_lot in [(m.line_id,m.lot,m.quantity,m.outcome,m.pending_lot) for m in history]+[
        (m['line_id'],m['lot'],m['quantity'],m['outcome'],m['pending_lot']) for m in plan['chosen'] if m['kind']=='missing'
    ]:
        line=view['lines'][line_id]
        state=dispositions[outcome]
        if pending_lot:
            state+=f' · lote {pending_lot}'
        append(line,qty,lot,'S/ Stock',state)
    if command['kind']!='cancel':
        for pending,balance,decision in plan['pending']:
            if not pending.revision_move_id and not (decision and decision.kind=='cancel') and balance<pending.quantidade:
                line=view['lines'][pending.line_id]
                append(line,pending.quantidade-balance,line.lote,'S/ Stock','Pendente original')
    rows=[]
    destination_groups=[]
    for destination in sorted(rows_by_destination):
        first=len(rows)+1
        rows.extend(rows_by_destination[destination])
        destination_groups.append((first,len(rows)))
    totals=sum(g['quantity'] for g in groups)
    title={'cancel':'Saída cancelada','loaded':'Carregamento concluído','partial':'Expedição parcial','revise':'Folha de preparação revista'}[command['kind']]
    subtitle=[order.reference,f'Revisão {number:02d}',info.customer,stamp.strftime('%d/%m/%Y %H:%M:%S UTC'),
              f'Responsável: {actor.username}',command['reason']]
    status_column='Conf.' if info.channel=='mercadona' else 'Estado'
    if info.channel=='mercadona':
        title=f'MERCADONA · {title}'
    return document(title,subtitle,[('',('Destino','Artigo','N.º de paletes','Lote','Localização',status_column),rows,
                                      f'Total de unidades nesta saída: {totals}',False)],
                    groups=destination_groups if info.channel=='mercadona' else (),
                    column_widths=(26,23,23,22,32,42))


@operation
def confirm(db, actor, order_id, key, command, digest):
    if not available(db):
        raise ReceivingError('Revisões exclusivas de Iberbag/Ovar.',403)
    if command['kind'] in OFFICE and actor.role!='admin':
        raise ReceivingError('Decisão reservada ao escritório Iberbag/Ovar.',403)
    key=request_key(key)
    raw=json.dumps(command,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    prior=db.scalar(select(IberbagDispatchRevision).where(IberbagDispatchRevision.request_key==key))
    if prior:
        if (prior.order_id,prior.actor_id,prior.command,prior.digest)!=(order_id,actor.id,raw,digest):
            raise ReceivingError('A chave já foi utilizada com outra revisão ou prova.')
        return prior.id
    if not digest:
        raise ReceivingError('Confirmar o digest da revisão apresentada.')
    plan=review(db,actor,order_id,command)
    if digest!=plan['digest']:
        raise ReceivingError('A revisão ou a situação física mudou. Rever antes de confirmar.')
    view=plan['view']
    action=command['kind']
    stage={'partial':'loaded','loaded':'loaded','cancel':'cancelled','reopen':'reopened'}.get(action,view['stage'])
    stamp=now_utc()
    number=pdf=pdf_hash=None
    if action in DOCUMENTS:
        from sqlalchemy import func
        number=(db.scalar(select(func.max(IberbagDispatchRevision.number)).where(
            IberbagDispatchRevision.order_id==order_id)) or 0)+1
        pdf=render_revision(db,actor,plan,stamp,number,command)
        pdf_hash=sha256(pdf).hexdigest()
    event=IberbagDispatchRevision(order_id=order_id,previous_id=plan['version'],legacy_version=view['legacy'].id,
         kind=action,stage=stage,number=number,request_key=key,digest=digest,command=raw,actor_id=actor.id,
         reason=command['reason'],created_at=stamp,pdf=pdf,sha256=pdf_hash)
    db.add(event)
    db.flush()
    if action=='cancel':
        for pending,balance,decision in plan['pending']:
            if balance<pending.quantidade and not (decision and decision.kind=='cancel'):
                iberbag_loading.decide_pending.__wrapped__(db,actor,pending.id,decision.id if decision else 0,
                    sha256(f'cancel-revision:{event.id}:{pending.id}'.encode()).hexdigest()[:32],'cancel',event.reason)
    for move in plan['chosen']+plan['additions']:
        target=credit_stock(db,move) if move['kind']=='return' else None
        db.add(IberbagDispatchMove(revision_id=event.id,credit_stock_id=target,**move))
        db.flush()
    db.add(Audit(username=actor.username,action='REVISAO_SAIDA_IBERBAG',
                 details=f'Saída {view["order"].reference}, evento {event.id}, {action}. {event.reason}'))
    return event.id
