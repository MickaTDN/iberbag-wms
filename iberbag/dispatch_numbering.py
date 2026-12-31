"""Issue Iberbag dispatch references only from an explicitly initialized annual sequence."""
from sqlalchemy import func, select

from . import iberbag_loading
from .database import Audit, DispatchOrder, IberbagDispatchNumber, IberbagDispatchSeed, StorageContext, now_utc
from .receiving import ReceivingError, operation, required_note


@operation(administrative=True)
def initialize(db, actor, year, first_number, reason):
    if not iberbag_loading.available(db):
        raise ReceivingError('A sequência de saídas é exclusiva de Iberbag/Ovar.',403)
    reason=required_note(reason)
    if type(year) is not int or type(first_number) is not int or not 2000<=year<=9999 or not 1<=first_number<=999:
        raise ReceivingError('Indicar o ano e um número inicial de 1 a 999.',400)
    existing=db.scalar(select(IberbagDispatchSeed).where(IberbagDispatchSeed.year==year))
    if existing:
        if (existing.first_number,existing.actor_id,existing.reason)!=(first_number,actor.id,reason):
            raise ReceivingError('A sequência desse ano já foi inicializada.')
        return existing.id
    seed=IberbagDispatchSeed(year=year,first_number=first_number,actor_id=actor.id,reason=reason,created_at=now_utc())
    db.add(seed)
    db.add(Audit(username=actor.username,action='INICIALIZAR_NUMERACAO_SAIDA',details=f'{year}. Primeiro número {first_number}. {reason}'))
    db.flush()
    return seed.id


def issue(db, actor, order, issued_at):
    year=issued_at.year
    seed=db.scalar(select(IberbagDispatchSeed).where(IberbagDispatchSeed.year==year))
    if not seed:
        raise ReceivingError('Inicializar a sequência anual de saídas com o primeiro número autorizado.')
    last=db.scalar(select(func.max(IberbagDispatchNumber.number)).where(IberbagDispatchNumber.year==year))
    orders=DispatchOrder.__table__
    contexts=select(StorageContext.id).where(StorageContext.client_id==1)
    start=last+1 if last is not None else seed.first_number
    for value in range(start,1000):
        reference=f'{year%100:02d}/{value:03d}'
        if iberbag_loading.stabilized(db):
            taken=db.scalar(select(func.ddn_iberbag_number_taken(reference)))
        else:
            taken=db.scalar(select(orders.c.id).where(orders.c.context_id.in_(contexts),orders.c.id!=order.id,
                                                      orders.c.reference==reference).limit(1)) or db.scalar(select(
                IberbagDispatchNumber.id).where(IberbagDispatchNumber.reference==reference)
            )
        if not taken:
            db.add(IberbagDispatchNumber(order_id=order.id,year=year,number=value,reference=reference,
                    customer_reference=order.reference,actor_id=actor.id,reason='Emissão da saída revista.',created_at=issued_at))
            db.flush()
            return reference
    raise ReceivingError('A sequência anual de saídas está esgotada.')
