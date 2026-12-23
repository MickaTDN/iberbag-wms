"""Registration and reconciliation of the approved Cosmopak STOCK layout."""
from collections import Counter, defaultdict
import hashlib
import secrets
import re

from sqlalchemy import cast, func, select
from sqlalchemy.dialects.postgresql import JSONB

from .cosmopak_excel import integer, key
from .cosmopak_packing_excel import analyze_sheet
from .physical_locations import physical_code
from .database import Audit, Carga, Stock, CosmoOperation, CosmoPallet, CosmoReception, CosmoState
from .receiving import operation, ReceivingError, request_key, required, required_note
from . import cosmopak, physical_locations


HEADER = ('artigo', 'lote', 'quantidadedecaixas', 'quantidadepaletes', 'localizacao')


def preview(content):
    sheet = analyze_sheet(content, 'STOCK')
    header = next((row for row in sheet['rows'] if row['row'] == 5), None)
    if not header or tuple(map(key, header['cells'][:5])) != HEADER:
        raise ValueError('Na folha STOCK, conferir o cabeçalho aprovado em A5:E5.')

    invalid_cells = set(sheet['formulas']) | set(sheet['errors'])
    numeric = set(sheet['numeric'])
    rows = []
    issues = []
    positions = Counter()
    units = []
    pallets = 0

    def issue(row, code, message):
        issues.append(dict(row=row, code=code, message=message))

    def place_kind(place):
        if not isinstance(place, str):
            return None
        if re.fullmatch(r'[A-Z][1-9][0-9]{2}', place.upper()):
            return 'slot'
        if re.fullmatch(r'[A-Z][1-9]', place.upper()):
            return 'floor'
        return None

    for row in sheet['rows']:
        number, cells = row['row'], row['cells']
        if number <= 5:
            continue
        if any(f'{chr(65+i)}{number}' in invalid_cells for i in range(len(cells))):
            issue(number, 'FORMULA_OR_ERROR', 'Fórmula ou erro numa linha de stock.')
            continue
        if not any(value not in (None, '') for value in cells):
            continue
        article, lot, boxes, count, *places = cells + [None] * max(0, 5-len(cells))

        for column, value, field in (('A', article, 'artigo'), ('B', lot, 'lote')):
            ref = f'{column}{number}'
            if (not isinstance(value, str) or not value.strip() or value != value.strip()
                    or len(value) > 120 or any(ord(char) < 32 for char in value)
                    or (ref in numeric and ref not in sheet['identifiers'])):
                issue(number, f'INVALID_{column}', f'Confirmar o {field} e a sua grafia.')
        try:
            count = integer(sheet['numeric_literals'].get(f'D{number}', count), positive=True)
        except ValueError:
            issue(number, 'COUNT', 'Indicar uma quantidade inteira de paletes.')
            count = None
        if count:
            pallets += count
        if pallets > 2000:
            raise ValueError('A pré-visualização excede 2000 paletes.')
        incomplete = boxes not in (None, '')
        if not incomplete:
            boxes = None
        else:
            try:
                boxes = integer(sheet['numeric_literals'].get(f'C{number}', boxes))
            except ValueError:
                boxes = None
                issue(number, 'BOXES_INVALID', 'Indicar as caixas por palete como quantidade inteira.')

        # Retain exactly the reported positions. A grouped code or a missing
        # slot must never create a second pallet at the same physical address.
        places = [place for place in places if place not in (None, '')]
        valid_places = [place for place in places if place_kind(place) == 'slot']
        shared_hint = places[0] if len(places) == 1 and place_kind(places[0]) == 'floor' else None
        if any(place_kind(place) is None for place in places) or (
            not shared_hint and len(places) != count
        ):
            issue(number, 'POSITIONS', 'Conferir as posições das paletes. O número de localizações difere ou há um código inválido.')
        if any(place_kind(place) == 'floor' for place in places):
            issue(number, 'RACK_FLOOR', 'Confirmar as posições individuais no corredor e andar indicados.')
        positions.update(map(physical_code, valid_places))
        if count:
            for ordinal in range(1, count+1):
                original = shared_hint or (places[ordinal-1] if len(places) == count else None)
                units.append(dict(row=number, ordinal=ordinal, article=article, lot=lot, boxes=boxes,
                                  incomplete=incomplete, source_location=original,
                                  slot=original.upper() if place_kind(original) == 'slot' else None))
        rows.append(dict(row=number, article=article, lot=lot, boxes=boxes, pallets=count,
                         incomplete=incomplete, places=places, valid_places=valid_places))

    if not rows:
        raise ValueError('A folha STOCK não tem linhas de stock utilizáveis.')
    for row in rows:
        if any(positions[physical_code(place)] > 1 for place in row['valid_places']):
            issue(row['row'], 'DUPLICATE_POSITION', 'A posição repete-se na folha STOCK.')
    return dict(sheet='STOCK', sha256=sheet['sha256'], rows=rows, issues=issues, pallets=pallets, units=units)


def reconcile_positions(report, occupancy):
    """Report unknown or occupied locations without disclosing the other owner's stock."""
    for row in report['rows']:
        for place in row['valid_places']:
            state = occupancy.get(place.upper())
            if not state or state['state'] != 'free':
                report['issues'].append(dict(row=row['row'], code='CATALOGUE_CONFLICT',
                                             message=f'{place}: posição indisponível no catálogo físico comum.'))
    return report

def suggest_boxes(db, report):
    """The confirmed reception ledger already retains article, lot, type and boxes."""
    articles = {r['article'] for r in report['units'] if isinstance(r['article'], str)}
    if not articles:
        return report
    recent = db.execute(select(
        CosmoPallet.article, CosmoPallet.lot, CosmoPallet.incomplete, CosmoState.actual_boxes,
        CosmoReception.id, CosmoReception.guide,
    ).join(CosmoState, CosmoState.pallet_id == CosmoPallet.id)
      .join(CosmoReception, CosmoReception.id == CosmoPallet.reception_id)
      .where(CosmoReception.status == 'approved', CosmoState.actual_boxes.is_not(None),
             CosmoState.status.in_(('approved', 'shipped')), CosmoPallet.article.in_(articles))
      .distinct().order_by(CosmoReception.id.desc()).limit(2000))
    evidence = defaultdict(list)
    for article, lot, incomplete, boxes, reception, guide in recent:
        evidence[article, incomplete].append(dict(lot=lot, boxes=boxes, reception=reception, guide=guide))
    for unit in report['units']:
        unit['suggestions'] = evidence.get((unit['article'], unit['incomplete']), [])[:25] if unit['boxes'] is None else []
    return report

def opening_source(db):
    if db.bind.dialect.name == 'postgresql':
        return cast(CosmoReception.report, JSONB)['sheet'].astext == 'STOCK'
    return func.json_extract(CosmoReception.report, '$.sheet') == 'STOCK'


def opening_record(db):
    return db.scalar(select(CosmoReception).where(opening_source(db)).order_by(CosmoReception.id))


@operation(operational=False)
def register(db, actor, key_value, content, filename, report, reviewed_sha, evidence):
    cosmopak.guard(db, actor, True)
    key_value = request_key(key_value)
    source_sha = hashlib.sha256(content).hexdigest()
    evidence = required_note(evidence, 'Comprovação física das posições individuais')
    if not isinstance(filename, str) or not 1 <= len(filename) <= 240 or any(
        ord(char) < 32 or char in '/\\' for char in filename
    ):
        raise ReceivingError('Nome de ficheiro inválido.', 400)
    if reviewed_sha != source_sha or report['sha256'] != source_sha:
        raise ReceivingError('O ficheiro difere da pré-visualização revista.')
    previous = opening_record(db)
    if previous:
        if previous.request_key == key_value and previous.source_sha256 == source_sha:
            return previous.id
        raise ReceivingError('Já há um registo de abertura Cosmopak.')

    if not physical_locations.common_catalogue_enabled(db):
        raise ReceivingError('Reconciliar primeiro o catálogo físico comum Iberbag/Cosmopak.')
    if any(issue['code'] not in {'INVALID_B', 'RACK_FLOOR'} for issue in report['issues']):
        raise ReceivingError('Corrigir os conflitos ou valores ambíguos antes do registo.')
    availability = physical_locations.physical_statuses(db)
    if any(unit['slot'] and (unit['slot'] not in availability
           or availability[unit['slot']]['state'] != 'free') for unit in report['units']):
        raise ReceivingError('Posição inexistente, ocupada ou atribuída no catálogo partilhado.')

    # Missing lots/boxes remain unknown. Keep the original cells and each
    # individual source ordinal in the immutable workbook report.
    for row in report['rows']:
        if not isinstance(row['lot'], str) or not row['lot'].strip() or any(
            issue['row'] == row['row'] and issue['code'] == 'INVALID_B' for issue in report['issues']
        ):
            row['unreconciled_lot'] = row['lot']
            row['lot'] = ''
        row['description'] = ''
    batch = CosmoReception(request_key=key_value, source_name=filename, source_sha256=source_sha,
                          source_excel=content, report=cosmopak.dump(report), created_by=actor.id)
    db.add(batch)
    db.flush()
    rows = {row['row']: row for row in report['rows']}
    pallets = []
    for unit in report['units']:
        row = rows[unit['row']]
        pallet = CosmoPallet(reception_id=batch.id, source_row=unit['row'], ordinal=unit['ordinal'],
                             article=row['article'], lot=row['lot'], boxes=row['boxes'],
                             incomplete=row['incomplete'], description='')
        pallets.append((pallet, unit['slot']))
        db.add(pallet)
    db.flush()
    for pallet, slot in pallets:
        if slot:
            db.add(CosmoOperation(request_key=secrets.token_hex(16), pallet_id=pallet.id,
                                   kind='place', expected_version=0, local=slot,
                                   reason=evidence, actor_id=actor.id))
    db.add(Audit(username=actor.username, action='COSMOPAK_ABERTURA_REGISTADA',
                 details=f'Abertura {batch.id}; {len(pallets)} paletes; SHA-256 {source_sha}; {evidence}'))
    return batch.id

@operation(operational=False)
def reconcile_unit(db, actor, key_value, pallet_id, version, action, evidence, lot=None):
    cosmopak.guard(db, actor, True)
    key_value = request_key(key_value)
    evidence = required_note(evidence, 'Documento ou conferência física')
    pallet = db.get(CosmoPallet, pallet_id)
    batch = opening_record(db)
    if not pallet or not batch or pallet.reception_id != batch.id:
        raise ReceivingError('Palete do stock inicial inexistente.', 404)
    if action not in ('identify','approve'):
        raise ReceivingError('Decisão de abertura não suportada.', 400)
    identified_lot = required(lot, 'Lote comprovado') if action == 'identify' else None
    existing = cosmopak.previous(db, CosmoOperation, key_value, pallet_id=pallet_id, kind=action,
                                  expected_version=version, resolved_lot=identified_lot, reason=evidence)
    if existing:
        return existing.id
    state = db.scalar(select(CosmoState).where(CosmoState.pallet_id == pallet_id))
    if state.version != version:
        raise ReceivingError('Palete alterada desde a revisão.')
    stock_id = None
    if action == 'approve':
        if not pallet.lot or state.actual_boxes is None or state.status != 'placed' or state.decision != 'accept':
            raise ReceivingError('Confirmar posição individual, lote e caixas antes de disponibilizar stock.')
        code = f'ABERTURA-COSMOPAK-{batch.id}'
        load = db.scalar(select(Carga).where(Carga.codigo == code))
        if not load:
            db.add(Carga(codigo=code, entrada=None, funcionario=None))
        stock = Stock(artigo=pallet.article, lote=pallet.lot, carga=code,
                      local=state.local, quantidade=1, stacked=False)
        db.add(stock)
        db.flush()
        stock_id = stock.id
    event = CosmoOperation(request_key=key_value, pallet_id=pallet_id, kind=action, expected_version=version,
                           resolved_lot=identified_lot, stock_id=stock_id, reason=evidence, actor_id=actor.id)
    db.add(event)
    db.flush()
    db.add(Audit(username=actor.username, action='COSMOPAK_ABERTURA_'+action.upper(),
                 details=f'Palete {pallet_id}; abertura {batch.id}; movimento {event.id}; {evidence}'))
    return event.id
