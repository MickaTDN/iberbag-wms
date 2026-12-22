"""Read-only reconciliation of the approved Cosmopak STOCK layout."""
from collections import Counter

from .cosmopak_excel import integer, key
from .cosmopak_packing_excel import analyze_sheet
from .physical_locations import physical_code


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
    pallets = 0

    def issue(row, code, message):
        issues.append(dict(row=row, code=code, message=message))

    def is_location(place):
        return isinstance(place, str) and physical_code(place) is not None and place == place.strip()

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
        if boxes in (None, ''):
            boxes = None
            issue(number, 'BOXES_REQUIRED', 'Conferir as caixas por palete com a fonte aprovada.')
        else:
            try:
                boxes = integer(sheet['numeric_literals'].get(f'C{number}', boxes))
            except ValueError:
                boxes = None
                issue(number, 'BOXES_INVALID', 'Indicar as caixas por palete como quantidade inteira.')

        # Retain exactly the reported positions. A grouped code or a missing
        # slot must never create a second pallet at the same physical address.
        places = [place for place in places if place not in (None, '')]
        if len(places) != count or any(not is_location(place) for place in places):
            issue(number, 'POSITIONS', 'Conferir uma posição física válida por palete.')
        valid_places = [place for place in places if is_location(place)]
        positions.update(map(physical_code, valid_places))
        rows.append(dict(row=number, article=article, lot=lot, boxes=boxes, pallets=count,
                         places=places, valid_places=valid_places))

    if not rows:
        raise ValueError('A folha STOCK não tem linhas de stock utilizáveis.')
    for row in rows:
        if any(positions[physical_code(place)] > 1 for place in row['valid_places']):
            issue(row['row'], 'DUPLICATE_POSITION', 'A posição repete-se na folha STOCK.')
    return dict(sha256=sheet['sha256'], rows=rows, issues=issues, pallets=pallets)


def reconcile_positions(report, occupancy):
    """Report unknown or occupied locations without disclosing the other owner's stock."""
    for row in report['rows']:
        for place in row['valid_places']:
            state = occupancy.get(place)
            if not state or state['state'] != 'free':
                report['issues'].append(dict(row=row['row'], code='CATALOGUE_CONFLICT',
                                             message=f'{place}: posição indisponível no catálogo físico comum.'))
    return report
