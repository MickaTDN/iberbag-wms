"""Confer discounted material against its original, still-committed dispatch."""
import json
from sqlalchemy import select

from . import iberbag_allocations, iberbag_loading
from .database import (Audit, DispatchDocument, DispatchLine, DispatchOrder, DispatchPick, IberbagDiscountProof,
                       PreparationCompensation, PreparationCompletion, ReceiptCorrection, StockIncident, now_utc)
from .inventorying import clock
from .receiving import ReceivingError, operation, quantity, request_key, required, required_note
from .stacked import flag
from .transfer import fingerprint


def describe(db, actor, kind, ident):
    if not iberbag_allocations.available(db) or actor.role!='admin':
        raise ReceivingError('A conferência comercial é reservada ao escritório Iberbag/Ovar.',403)
    if kind=='incident':
        occurrence = db.get(StockIncident, ident)
        candidates = [db.get(DispatchPick,occurrence.pick_id)] if occurrence and occurrence.pick_id else []
    elif kind=='receipt':
        occurrence = db.get(ReceiptCorrection,ident)
        candidates = db.scalars(select(DispatchPick).join(DispatchLine).join(DispatchOrder).where(
            DispatchPick.stock_id==occurrence.stock_id,DispatchOrder.status=='confirmed',DispatchOrder.office.is_(True)
        )).all() if occurrence and occurrence.kind=='occurrence' and occurrence.stock_id else []
    else:
        raise ReceivingError('Ocorrência comercial inexistente.',404)
    if not occurrence or len(candidates)!=1 or not candidates[0]:
        raise ReceivingError('A origem descontada não é identificável de forma única. A ocorrência mantém-se bloqueada.')
    pick = candidates[0]
    line = db.get(DispatchLine,pick.line_id)
    order = db.get(DispatchOrder,line.order_id)
    document = db.get(DispatchDocument,order.id)
    state = iberbag_loading.state(db,order.id)
    if (order.status!='confirmed' or not order.office or not document or db.get(PreparationCompletion,order.id)
        or db.get(PreparationCompensation,order.id) or (state and state.kind!='confirmed')
        or iberbag_loading.collections(db,[pick])):
        raise ReceivingError('O estado do carregamento exige reconciliação de saída. O compromisso mantém-se bloqueado.')
    return dict(pick=pick,line=line,order=order,occurrence=occurrence,document_hash=document.sha256)


def values(data):
    evidence = dict(article=required(data.get('article'),'Artigo observado'),lot=required(data.get('lot'),'Lote observado'),
                    load=required(data.get('load'),'Carga comprovada'),position=required(data.get('position'),'Posição observada'),
                    stacked=flag(data.get('stacked')),quantity=quantity(data.get('quantity')),
                    reference=required_note(data.get('reference'),'Referência da prova física e comercial'))
    return required_note(data.get('reason')), evidence


def reviewed(db, actor, kind, ident, reason, evidence):
    view = describe(db,actor,kind,ident)
    pick,line = view['pick'],view['line']
    if (evidence['article'],evidence['lot'],evidence['load'],evidence['position'],evidence['stacked'],evidence['quantity']) != (
            line.artigo,line.lote,pick.carga,pick.local,line.stacked,pick.quantidade):
        raise ReceivingError('A prova deve identificar a posição original, artigo, lote, carga, tipo e quantidade integral.')
    version = clock(db,pick.local)
    digest = fingerprint([actor.id,kind,ident,pick.id,version,view['document_hash'],reason,evidence])
    return view,version,digest


@operation(administrative=True)
def confirm(db, actor, kind, ident, key, data, digest):
    if not iberbag_allocations.available(db):
        raise ReceivingError('Decisão reservada a Iberbag/Ovar.',403)
    key = request_key(key)
    reason,evidence = values(data)
    raw = json.dumps(evidence, ensure_ascii=False, sort_keys=True)
    origin = (ident,None) if kind=='receipt' else (None,ident)
    prior = db.scalar(select(IberbagDiscountProof).where(IberbagDiscountProof.request_key==key))
    if prior:
        if (prior.occurrence_id,prior.incident_id)!=origin or (prior.actor_id,prior.reason,prior.evidence,prior.reviewed_digest)!=(
            actor.id, reason,raw,digest
        ):
            raise ReceivingError('Este pedido já foi usado com outra prova.')
        return prior.id
    view,version,expected = reviewed(db,actor,kind,ident,reason,evidence)
    if digest!=expected:
        raise ReceivingError('A prova está desatualizada. Rever a posição e o compromisso comercial.')
    proof = IberbagDiscountProof(occurrence_id=origin[0],incident_id=origin[1],pick_id=view['pick'].id,
                                 actor_id=actor.id,position_clock=version,document_sha256=view['document_hash'],
                                 request_key=key,reviewed_digest=digest,reason=reason,evidence=raw,created_at=now_utc())
    db.add(proof)
    db.flush()
    if kind=='incident' and view['occurrence'].status=='open':
        incident = view['occurrence']
        db.refresh(proof, ['created_at'])
        incident.status,incident.resolution,incident.resolved_by,incident.resolved_at = (
            'resolved',reason,actor.username,proof.created_at)
    db.add(Audit(username=actor.username,action='PROVA_MATERIAL_DESCONTADO',details=(
        f'Prova {proof.id}; {kind} {ident}; grupo {proof.pick_id}; posição {view["pick"].local}. {reason}')))
    return proof.id


def validate_snapshot(data):
    proofs = data['iberbag_discount_proofs']
    if not proofs:
        return
    docs = {d['order_id']: d for d in data['dispatch_documents'] if d['context_id']==1}
    picks = {p['id']: p for p in data['dispatch_picks'] if p['context_id']==1}
    lines = {l['id']: l for l in data['dispatch_lines'] if l['context_id']==1}
    receipts = {r['id']:r for r in data['receipts'] if r['context_id']==1}
    received = {l['id']:l for l in data['receipt_lines'] if l['context_id']==1}
    occurrences = {o['id']: o for o in data['receipt_corrections'] if o['context_id']==1}
    incidents = {i['id']: i for i in data['stock_incidents'] if i['context_id']==1}
    actors = {u['id']:u['username'] for u in data['users']}
    for proof in proofs:
        pick = picks[proof['pick_id']]
        line = lines[pick['line_id']]
        document = docs.get(line['order_id'])
        incident = incidents.get(proof['incident_id'])
        occurrence = occurrences.get(proof['occurrence_id'])
        evidence = json.loads(proof['evidence'])
        if (proof['context_id']!=1 or not document or document['sha256']!=proof['document_sha256']
                or proof['actor_id'] not in actors or bool(incident)==bool(occurrence)
                or proof['position_clock']<0 or not str(evidence.get('reference','')).strip()
                or (evidence.get('article'),evidence.get('lot'),evidence.get('load'),evidence.get('position'),
                    evidence.get('stacked'),evidence.get('quantity')) != (
                    line['artigo'],line['lote'],pick['carga'],pick['local'],line['stacked'],pick['quantidade'])):
            raise ValueError(f'Prova comercial #{proof["id"]} divergente do documento de saída.')
        if incident:
            if not incident['resolved_at']:
                valid_resolution = False
            elif proof['inherited_resolution']:
                valid_resolution = incident['created_at']<=incident['resolved_at']<proof['created_at']
            else:
                valid_resolution = (incident['resolved_by']==actors[proof['actor_id']] and incident['resolution']==proof['reason']
                                    and incident['created_at']<=proof['created_at']==incident['resolved_at'])
            if incident['pick_id']!=pick['id'] or incident['status']!='resolved' or not valid_resolution:
                raise ValueError(f'Prova comercial #{proof["id"]} divergente da ocorrência de recolha.')
        if occurrence:
            receipt_line = received[occurrence['line_id']]
            if (occurrence['kind']!='occurrence' or occurrence['stock_id']!=pick['stock_id']
                    or occurrence['quantity']!=pick['quantidade'] or occurrence['created_at']>proof['created_at']
                    or (receipt_line['artigo'],receipt_line['lote'],receipts[receipt_line['receipt_id']]['code']) != (
                        line['artigo'],line['lote'],pick['carga'])):
                raise ValueError(f'Prova comercial #{proof["id"]} divergente da ocorrência da entrada.')
