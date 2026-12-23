"""Validation for pallets formed when unloading an Iberbag container."""
from collections import Counter

from .receiving import ReceivingError, quantity, required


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
