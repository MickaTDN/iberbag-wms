"""Read-only reconciliation of the approved Cosmopak STOCK layout."""
from collections import Counter, defaultdict
import re

from sqlalchemy import select

from .cosmopak_excel import integer, key
from .cosmopak_packing_excel import analyze_sheet
from .physical_locations import physical_code
from .database import CosmoPallet, CosmoReception, CosmoState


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
                                  slot=original if place_kind(original) == 'slot' else None))
        rows.append(dict(row=number, article=article, lot=lot, boxes=boxes, pallets=count,
                         incomplete=incomplete, places=places, valid_places=valid_places))

    if not rows:
        raise ValueError('A folha STOCK não tem linhas de stock utilizáveis.')
    for row in rows:
        if any(positions[physical_code(place)] > 1 for place in row['valid_places']):
            issue(row['row'], 'DUPLICATE_POSITION', 'A posição repete-se na folha STOCK.')
    return dict(sha256=sheet['sha256'], rows=rows, issues=issues, pallets=pallets, units=units)


def reconcile_positions(report, occupancy):
    """Report unknown or occupied locations without disclosing the other owner's stock."""
    for row in report['rows']:
        for place in row['valid_places']:
            state = occupancy.get(place)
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
