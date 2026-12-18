"""Safe edits of the physical warehouse location catalogue (not of stock)."""
import re
from functools import wraps
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy import select, func
from sqlalchemy.orm import Session
from .database import Corridor, Location, Stock, Audit
from .location_rules import is_floor, is_unassigned

CODE = re.compile(r'([A-Z])([1-9])([0-9]{2})\Z')

class WarehouseError(ValueError):
    pass

def catalogue_operation(fn):
    @wraps(fn)
    def wrapped(db, *args, **kwargs):
        try:
            if db.bind.dialect.name == 'postgresql':
                db.execute(text('SELECT pg_advisory_xact_lock(72834001)'))
                db.expire_all()
            return fn(db, *args, **kwargs)
        except IntegrityError as error:
            db.rollback()
            raise WarehouseError('Conflito no catálogo. Atualiza a página antes de repetir.') from error
        except Exception:
            db.rollback()
            raise
    return wrapped


def validate_corridor(code, floors, positions):
    code = (code or '').strip().upper()
    try:
        floors, positions = int(floors), int(positions)
    except (ValueError, TypeError):
        raise WarehouseError('Indica números válidos para os andares e as posições.')
    if not re.fullmatch('[A-Z]', code):
        raise WarehouseError('O corredor deve ser uma única letra, de A a Z.')
    if not 1 <= floors <= 9 or not 1 <= positions <= 99:
        raise WarehouseError('São permitidos 1–9 andares e 1–99 posições por andar.')
    return code, floors, positions

def codes_for(code, floors, positions):
    return {f'{code}{level}{slot:02d}' for level in range(1, floors + 1) for slot in range(1, positions + 1)}

def corridor_locations(db, code):
    # Explicitly parse the catalogue instead of relying on wildcard LIKE.
    entries = db.scalars(select(Location).where(Location.codigo.like(f'{code}%'))).all()
    return {e.codigo: e for e in entries if CODE.fullmatch(e.codigo) and e.codigo[0] == code}

def occupied(db, codes):
    if not codes:
        return []
    rows=db.execute(select(Stock.local, func.sum(Stock.quantidade))
                      .where(Stock.local.in_(sorted(codes)), Stock.quantidade > 0)
                      .group_by(Stock.local)).all()
    from .physical_locations import physical_statuses
    shared=physical_statuses(db)
    # Replace each shared position's accounting quantity with common physical use.
    rows=[r for r in rows if r[0] not in shared]+[(code,1) for code,h in shared.items() if code in codes and h['state']!='free']
    from sqlalchemy import inspect
    from .database import ValmetPosition,ValmetUnit
    model=ValmetPosition if inspect(db.connection()).has_table('valmet_positions') else ValmetUnit
    if inspect(db.connection()).has_table('nkt_pallets'):
        from .database import NktPallet
        from .nkt_loading import on_hand_query
        selected=on_hand_query(db).where(NktPallet.local.in_(sorted(codes))).subquery()
        rows+=db.execute(select(selected.c.local,func.count()).group_by(selected.c.local)).all()
    if inspect(db.connection()).has_table('alcobre_placements'):
        from .alcobre_dispatch import live_placements
        from .alcobre_inventory import incident_locations
        live=live_placements(db).subquery()
        current_rows=db.execute(select(live.c.local,func.count()).where(live.c.local.in_(sorted(codes))).group_by(live.c.local)).all();rows+=current_rows
        rows += [(code,1) for code in sorted(incident_locations(db)&set(codes)-{r[0] for r in current_rows})]
    return rows+db.execute(select(model.local,func.sum(model.physical_quantity)).where(
        model.local.in_(sorted(codes)),model.physical_quantity>0).group_by(model.local)).all()

def validate_location(db, code):
    code = (code or '').strip().upper()
    from .valmet import enabled
    from .nkt import enabled_if_present
    from .contexts import require_context
    nkt=enabled_if_present(db,require_context(db)[1].id)
    if nkt:
        if not 1<=len(code)<=120 or any(ord(c)<32 for c in code):raise WarehouseError('Código de localização inválido.')
        if is_floor(code):return 'Chão'
        exclusive_codes(db,[code]);return code
    if enabled(db) and is_floor(code):return 'Chão'
    if enabled(db) and re.fullmatch(r'[A-Z][1-9][0-9]{0,2}',code):
        exclusive_codes(db,[code])
        return code
    from .physical_locations import shared_location
    shared=shared_location(db,code)
    if shared:
        exclusive_codes(db,[code])
        return shared['label']
    match = CODE.fullmatch(code)
    if not match:
        raise WarehouseError('Código inválido. Exemplo: C214 (letra + andar + posição de dois dígitos).')
    floor, slot = int(match.group(2)), int(match.group(3))
    corridor = db.scalar(select(Corridor).where(Corridor.codigo == match.group(1)))
    if corridor is None:
        raise WarehouseError('O corredor não existe. Cria primeiro o corredor nas Definições.')
    if not 1 <= slot <= corridor.posicoes or floor > corridor.andares:
        raise WarehouseError('A localização está fora dos andares/posições configurados para este corredor.')
    exclusive_codes(db, [code])
    return code

def exclusive_codes(db, codes):
    from .physical_locations import ensure_exclusive
    try:
        ensure_exclusive(db, codes)
    except ValueError as error:
        raise WarehouseError(str(error)) from error

def audit(db, username, event, details):
    db.add(Audit(username=username, action=event, details=details))

@catalogue_operation
def add_corridor(db: Session, user, code, floors, positions):
    code, floors, positions = validate_corridor(code, floors, positions)
    if db.scalar(select(Corridor).where(Corridor.codigo == code)) is not None:
        raise WarehouseError(f'O corredor {code} já existe.')
    wanted = codes_for(code, floors, positions)
    exclusive_codes(db, wanted)
    existing = set(db.scalars(select(Location.codigo).where(Location.codigo.in_(wanted))).all())
    db.add(Corridor(codigo=code, andares=floors, posicoes=positions))
    db.add_all([Location(codigo=c, capacidade=1) for c in sorted(wanted-existing)])
    from .physical_locations import share_new_catalogue_locations
    share_new_catalogue_locations(db, user, wanted)
    audit(db, user, 'CRIAR_CORREDOR', f'{code}: {floors} andares, {positions} posições/andar.')
    db.commit()
    return code

@catalogue_operation
def update_corridor(db: Session, user, code, floors, positions):
    current = db.scalar(select(Corridor).where(Corridor.codigo == code))
    if current is None:
        raise WarehouseError('Corredor inexistente.')
    _, floors, positions = validate_corridor(code, floors, positions)
    existing = corridor_locations(db, code)
    desired = codes_for(code, floors, positions)
    exclusive_codes(db, desired)
    drop = set(existing) - desired
    # Include stocked codes that may exist without a catalogue row (legacy Excel).
    stock_codes = db.scalars(select(Stock.local).where(Stock.local.like(f'{code}%'), Stock.quantidade > 0)).all()
    out_of_range_stock = {c for c in stock_codes if CODE.fullmatch(c) and c[0] == code and c not in desired}
    occupied_drop = occupied(db, drop | out_of_range_stock)
    if occupied_drop:
        first = occupied_drop[0][0]
        raise WarehouseError(f'Não é possível eliminar posições com stock (ex.: {first}). Transfere primeiro as paletes.')
    # A rare stock record can have a location without a catalogue Location row.
    occupied_not_in_catalogue = occupied(db, desired - set(existing))
    missing_with_stock = {c for c, qty in occupied_not_in_catalogue if qty > 1}
    if missing_with_stock:
        raise WarehouseError('Existem posições sem catálogo e com ocupação superior a 1. Valida antes de as ativar.')
    for c in drop:
        db.delete(existing[c])
    for c in sorted(desired - set(existing)):
        db.add(Location(codigo=c, capacidade=1))
    current.andares, current.posicoes = floors, positions
    from .physical_locations import share_new_catalogue_locations
    share_new_catalogue_locations(db, user, desired - set(existing))
    audit(db, user, 'ALTERAR_CORREDOR', f'{code}: {floors} andares, {positions} posições/andar; adicionadas {len(desired-set(existing))}; removidas {len(drop)}.')
    db.commit()

@catalogue_operation
def remove_corridor(db: Session, user, code):
    corridor = db.scalar(select(Corridor).where(Corridor.codigo == code))
    if corridor is None:
        raise WarehouseError('Corredor inexistente.')
    existing = corridor_locations(db, code)
    if occupied(db, existing):
        raise WarehouseError('Não podes eliminar o corredor enquanto existirem paletes nas suas posições.')
    # Include stray stocked positions of this code, even if missing in the catalogue.
    stray = db.scalars(select(Stock.local).where(Stock.local.like(f'{code}%'), Stock.quantidade > 0)).all()
    if any(CODE.fullmatch(loc) and loc[0] == code for loc in stray):
        raise WarehouseError('Ainda há stock registado neste corredor. Não foi eliminado.')
    for loc in existing.values():
        db.delete(loc)
    db.delete(corridor)
    audit(db, user, 'REMOVER_CORREDOR', f'{code} ({len(existing)} posições removidas, sem stock).')
    db.commit()

@catalogue_operation
def add_location(db: Session, user, code):
    code = validate_location(db, code)
    if db.scalar(select(Location).where(Location.codigo == code)):
        raise WarehouseError(f'A localização {code} já existe.')
    if occupied(db, [code]):
        raise WarehouseError('Há stock nesta posição sem registo no catálogo; verifica-o primeiro.')
    db.add(Location(codigo=code, capacidade=None if is_floor(code) else 1))
    from .physical_locations import share_new_catalogue_locations
    share_new_catalogue_locations(db, user, [code])
    audit(db, user, 'CRIAR_LOCALIZACAO', code)
    db.commit()
    return code

@catalogue_operation
def remove_location(db: Session, user, code):
    code = (code or '').strip().upper()
    if is_floor(code) or is_unassigned(code):
        raise WarehouseError('O Chão e os registos sem localização não podem ser eliminados.')
    item = db.scalar(select(Location).where(Location.codigo == code))
    if item is None:
        raise WarehouseError('A localização não existe.')
    if occupied(db, [code]):
        raise WarehouseError('Esta localização tem stock. Transfere a palete antes de a eliminar.')
    db.delete(item)
    audit(db, user, 'REMOVER_LOCALIZACAO', code)
    db.commit()

@catalogue_operation
def rename_location(db: Session, user, oldcode, newcode):
    oldcode = (oldcode or '').strip().upper()
    newcode = validate_location(db, newcode)
    old = db.scalar(select(Location).where(Location.codigo == oldcode))
    if old is None or is_floor(oldcode) or is_unassigned(oldcode):
        raise WarehouseError('Localização original inexistente ou não editável.')
    if occupied(db, [oldcode]):
        raise WarehouseError('Esta localização tem stock. Não é seguro alterar o código enquanto estiver ocupada.')
    if oldcode == newcode:
        raise WarehouseError('O código novo é igual ao atual.')
    if db.scalar(select(Location).where(Location.codigo == newcode)):
        raise WarehouseError('Já existe uma localização com o novo código.')
    if occupied(db, [newcode]):
        raise WarehouseError('Há stock associado ao código novo. Não é possível usá-lo.')
    old.codigo = newcode
    audit(db, user, 'ALTERAR_LOCALIZACAO', f'{oldcode} -> {newcode}.')
    db.commit()
    return newcode


@catalogue_operation
def set_location_active(db, username, code, active):
    location = db.scalar(select(Location).where(Location.codigo == code))
    if location is None:
        raise WarehouseError('Localização inexistente.')
    if not active and occupied(db, [location.codigo]):
        raise WarehouseError('Não é possível desativar uma localização ocupada.')
    if location.active != active:
        location.active = active
        audit(db, username, 'ESTADO_LOCALIZACAO', f'{location.codigo}: ativa={active}.')
    db.commit()

@catalogue_operation
def set_capacity(db, username, code, value):
    location = db.scalar(select(Location).where(Location.codigo == code).with_for_update())
    if not location:
        raise WarehouseError('Localização inexistente neste contexto.')
    if value == '':
        capacity = None
    elif not re.fullmatch('[0-9]{1,9}', value) or int(value) < 1:
        raise WarehouseError('Capacidade: indicar inteiro positivo; vazio significa ilimitado.')
    else:
        capacity = int(value)
    from .alcobre import enabled_if_present
    from .contexts import require_context
    if enabled_if_present(db,require_context(db)[1].id) and capacity != 1:raise WarehouseError('Posições Alcobre exigem capacidade de uma bobine.')
    used = sum(row[1] for row in occupied(db,[code]))
    if capacity is not None and used > capacity:
        raise WarehouseError('A capacidade não pode ser inferior ao stock atual.')
    if is_floor(code) and capacity is not None:
        raise WarehouseError('O Chão mantém capacidade ilimitada.')
    location.capacidade = capacity
    audit(db,username,'CAPACIDADE_LOCALIZACAO',f'{code}: {capacity if capacity is not None else "ilimitada"}.')
    db.commit()
