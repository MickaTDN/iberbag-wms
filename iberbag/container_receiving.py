"""Validation for pallets formed when unloading an Iberbag container."""
from collections import Counter
import hashlib
import json

from sqlalchemy import select

from .database import Audit, ContainerMovement, ContainerPallet, ContainerReceipt
from .stacked import enabled

from .receiving import ReceivingError, operation, quantity, request_key, required, required_note


def preview(reference, single_measure, mixed):
    reference = required(reference, 'Referência do contentor')
    pallets = []
    for line in single_measure.splitlines():
        if not line.strip():
            continue
        fields = [part.strip() for part in line.split(';')]
        if len(fields) != 3 or fields[1] not in ('completa', 'incompleta'):
            raise ReceivingError('Usar medida;completa ou incompleta;número de paletes.', 400)
        measure, kind, count = fields
        measure = required(measure, 'Medida')
        count = quantity(count)
        if count + len(pallets) > 1000:
            raise ReceivingError('O contentor excede 1000 paletes.', 400)
        pallets.extend(dict(kind=kind, components=(dict(measure=measure, boxes=None),))
                       for _ in range(count))

    for line in mixed.splitlines():
        if not line.strip():
            continue
        components = []
        known = set()
        for part in line.split(';'):
            measure, sep, boxes = part.partition('=')
            if not sep:
                raise ReceivingError('Em cada palete mista, usar medida=caixas por componente.', 400)
            measure = required(measure, 'Medida')
            if measure.casefold() in known:
                raise ReceivingError('Repetição da medida dentro da mesma palete mista.', 400)
            known.add(measure.casefold())
            components.append(dict(measure=measure, boxes=quantity(boxes.strip())))
        if len(components) < 2:
            raise ReceivingError('A palete mista exige pelo menos duas medidas.', 400)
        if len(pallets) >= 1000:
            raise ReceivingError('O contentor excede 1000 paletes.', 400)
        pallets.append(dict(kind='mista', components=tuple(components)))
    if not pallets:
        raise ReceivingError('Indicar pelo menos uma palete.', 400)
    totals = Counter(pallet['kind'] for pallet in pallets)
    return dict(reference=reference, pallets=pallets, totals=totals, physical=len(pallets))

def fingerprint(report):
    payload = (report['reference'], report['pallets'])
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@operation(administrative=True)
def register(db, actor, key_value, report, reviewed_digest):
    if not enabled(db):
        raise ReceivingError('A entrada por contentor é exclusiva de Iberbag/Ovar.', 403)
    key_value = request_key(key_value)
    digest = fingerprint(report)
    if reviewed_digest != digest:
        raise ReceivingError('A composição difere da revisão. Rever novamente.')
    previous = db.scalar(select(ContainerReceipt).where(ContainerReceipt.request_key == key_value))
    if previous:
        if previous.digest != digest or previous.created_by != actor.id:
            raise ReceivingError('Pedido já utilizado para outro registo de contentor.')
        return previous.id
    reference_key = report['reference'].casefold()
    if db.scalar(select(ContainerReceipt.id).where(ContainerReceipt.reference_key == reference_key)):
        raise ReceivingError('A referência do contentor já foi registada.')
    header = ContainerReceipt(reference=report['reference'], reference_key=reference_key,
                              request_key=key_value, digest=digest, total=report['physical'], created_by=actor.id)
    db.add(header)
    db.flush()
    for ordinal, pallet in enumerate(report['pallets'], 1):
        db.add(ContainerPallet(receipt_id=header.id, ordinal=ordinal, kind=pallet['kind'],
                               components=json.dumps(pallet['components'], ensure_ascii=False)))
    db.add(Audit(username=actor.username, action='IBERBAG_CONTENTOR_CONFIRMAR',
                 details=f'Contentor {header.id}; {header.total} paletes físicas por arrumar.'))
    return header.id

MOVEMENTS = {'place','reserve','release','ship','count_seen','count_missing'}


@operation
def move(db, actor, key_value, pallet_id, kind, reason, local=None):
    if not enabled(db):
        raise ReceivingError('A entrada por contentor é exclusiva de Iberbag/Ovar.', 403)
    reason = required_note(reason, 'Comprovação física ou referência')
    key_value = request_key(key_value)
    pallet = db.get(ContainerPallet, pallet_id)
    if pallet is None:
        raise ReceivingError('Palete de contentor inexistente.', 404)
    if kind not in MOVEMENTS:
        raise ReceivingError('Movimento de contentor inválido.', 400)
    if kind == 'ship' and actor.role != 'admin':
        raise ReceivingError('A confirmação de expedição exige Administrador.', 403)
    local = required(local, 'Posição').upper() if kind == 'place' else None
    existing = db.scalar(select(ContainerMovement).where(ContainerMovement.request_key == key_value))
    if existing:
        if (existing.actor_id, existing.pallet_id, existing.kind, existing.reason) != (actor.id, pallet_id, kind, reason) or (
            kind == 'place' and existing.local != local
        ):
            raise ReceivingError('O pedido já foi utilizado para outro movimento.')
        return pallet.receipt_id
    db.add(ContainerMovement(request_key=key_value, pallet_id=pallet_id, kind=kind,
                             local=local, reason=reason, actor_id=actor.id))
    db.add(Audit(username=actor.username, action='IBERBAG_CONTENTOR_'+kind.upper(),
                 details=f'Palete {pallet.id}; contentor {pallet.receipt_id}; {reason}'))
    return pallet.receipt_id
