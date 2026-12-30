"""Transactional reception and putaway. Public commands own commit/rollback."""
from functools import wraps
from datetime import date, datetime
import hashlib
import json
import re
from sqlalchemy import select, func, text, delete
from sqlalchemy.exc import IntegrityError, DataError
from .database import (User, Receipt, ReceiptLine, Putaway, ReceiptPutawayReplacement, Stock, Carga, Location, Audit, context_id, now_utc)
from .location_rules import is_floor
from .warehouse_settings import validate_location, WarehouseError

LOCK = 72834001  # Same lock as location edits: capacity validation cannot race catalogue changes.
MAX_INT = 2147483647


class ReceivingError(ValueError):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def office_only(db):
    from .contexts import require_context
    scope, owner, warehouse = require_context(db)
    return (scope.id, owner.id, warehouse.id) == (1, 1, 1)


def operation(fn=None, *, operational=True, administrative=False):
    if fn is None:
        return lambda command: operation(command, operational=operational, administrative=administrative)
    @wraps(fn)
    def wrapped(db, actor_id, *args, **kwargs):
        try:
            if db.bind.dialect.name != 'postgresql':
                raise ReceivingError('Operações de stock exigem PostgreSQL. SQLite permite apenas consulta.', 503)
            from .database import require_write_isolation
            try:
                require_write_isolation(db)
            except ValueError as error:
                raise ReceivingError(str(error),503) from error
            db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': LOCK})
            db.expire_all()
            actor = db.get(User, actor_id)
            if not actor or not actor.active or actor.role not in ('admin', 'operador'):
                raise ReceivingError('Operação não autorizada.', 403)
            from .contexts import require_context
            try:
                require_context(db, operational=operational)
            except ValueError as error:
                raise ReceivingError(str(error)) from error
            if administrative and actor.role != 'admin' and office_only(db):
                raise ReceivingError('Apenas Administrador pode executar esta operação em Iberbag/Ovar.', 403)
            result = fn(db, actor, *args, **kwargs)
            db.commit()
            return result
        except (IntegrityError, DataError) as error:
            db.rollback()
            raise ReceivingError('Conflito nos dados. Atualiza a página e revê a operação.') from error
        except Exception:
            db.rollback()
            raise
    return wrapped


def required(value, label):
    value = (value or '').strip()
    if not value or len(value) > 120 or any(ord(ch) < 32 for ch in value):
        raise ReceivingError(f'{label}: indicar 1–120 caracteres válidos.', 400)
    return value


def required_note(value,label='Motivo'):
    value=(value or '').strip()
    if not value or len(value)>2000:
        raise ReceivingError(label+': indicar 1–2000 caracteres.',400)
    return value


def quantity(value):
    if not re.fullmatch(r'[0-9]{1,10}', str(value)) or not 1 <= int(value) <= MAX_INT:
        raise ReceivingError('Indica uma quantidade inteira positiva de paletes.', 400)
    return int(value)


def request_key(value):
    if not re.fullmatch(r'[a-f0-9]{32}', value or ''):
        raise ReceivingError('Identificador de pedido inválido. Abre um novo formulário.', 400)
    return value


def receipt_payload(code, received_on, rows, *, typed_groups=False):
    try:
        received = datetime.combine(date.fromisoformat(received_on), datetime.min.time())
    except (ValueError, TypeError):
        raise ReceivingError('Indica uma data de entrada válida.', 400)
    code = 'Automática na confirmação' if received.year >= 2027 else required(code, 'Carga')
    if not 1 <= len(rows) <= 20:
        raise ReceivingError('Cada carga permite 1–20 grupos de artigo/lote por registo.', 400)
    from .stacked import flag
    lines = [(required(row[0], 'Artigo'), required(row[1], 'Lote'), quantity(row[2]),
              flag(row[3]) if len(row) == 4 else False) for row in rows]
    if len({(a, l, stacked if typed_groups else False) for a, l, q, stacked in lines}) != len(lines):
        raise ReceivingError('Agrupa cada artigo/lote do mesmo tipo numa única linha.', 400)
    digest = hashlib.sha256(json.dumps([code, received.isoformat(), [row if row[3] else row[:3] for row in lines]], ensure_ascii=False).encode()).hexdigest()
    return code, received, lines, digest


def owned(record, actor):
    if record is None:
        raise ReceivingError('Registo não encontrado.', 404)
    if record.created_by != actor.id:
        raise ReceivingError('Só o autor pode editar ou confirmar este rascunho.', 403)


def historical_operator_draft(db, record, actor):
    if not record or actor.role != 'admin' or record.created_by == actor.id or not office_only(db):
        return False
    author = db.get(User, record.created_by)
    return bool(author and author.role == 'operador' and not db.scalar(select(Audit.id).where(
        Audit.action == 'CRIAR_RASCUNHO_ENTRADA_ESCRITORIO', Audit.details == str(record.id)).limit(1)))


def receipt_intervention(db, record, actor, evidence):
    if historical_operator_draft(db, record, actor):
        evidence = required_note(evidence, 'Motivo da intervenção no rascunho do operador')
        return Audit(username=actor.username, action='INTERVIR_RASCUNHO_ENTRADA',
                     details=f'Entrada {record.id}; autor original #{record.created_by}; revisão {record.version}; {evidence}')
    owned(record, actor)
    return None


@operation(administrative=True)
def save_receipt(db, actor, key, code, received_on, rows, receipt_id=None, version=None, *, intervention=None):
    from .receipt_corrections import available, reconciliation_available
    key = request_key(key)
    code, received, lines, digest = receipt_payload(code, received_on, rows, typed_groups=available(db))
    from .lots import assert_lot
    seen = {}
    from .stacked import validate
    for artigo, lote, qty, stacked in lines:
        validate(db, stacked)
        assert_lot(db, lote, artigo)
        if lote in seen and seen[lote] != artigo:
            raise ReceivingError('Um lote não pode pertencer a artigos diferentes.')
        seen[lote] = artigo
    audit = None
    if receipt_id is None:
        record = db.scalar(select(Receipt).where(Receipt.request_key == key))
        if record:
            owned(record, actor)
            if record.payload_hash != digest:
                raise ReceivingError('Este pedido já foi usado com outros dados. Abre um novo formulário.')
            return record.id
        record = Receipt(request_key=key, payload_hash=digest, code=code, received_on=received,
                         created_by=actor.id, version=1)
        db.add(record)
        db.flush()
        if reconciliation_available(db):
            db.add(Audit(username=actor.username, action='CRIAR_RASCUNHO_ENTRADA_ESCRITORIO', details=str(record.id)))
    else:
        record = db.get(Receipt, receipt_id)
        audit = receipt_intervention(db, record, actor, intervention)
        if record.status != 'draft' or record.version != version or record.request_key != key:
            raise ReceivingError('O rascunho mudou ou já foi confirmado. Atualiza a página.')
        db.execute(delete(ReceiptLine).where(ReceiptLine.receipt_id == record.id))
        record.code, record.received_on, record.payload_hash = code, received, digest
        record.version += 1
    for artigo, lote, qty, stacked in lines:
        line = ReceiptLine(receipt_id=record.id, artigo=artigo, lote=lote, quantidade=qty)
        if stacked:
            line.received_stacked = True
        db.add(line)
    if audit:
        db.add(audit)
    return record.id


@operation(administrative=True)
def confirm_receipt(db, actor, receipt_id, version, choices=None, *, intervention=None, preview_digest=None):
    record = db.scalar(select(Receipt).where(Receipt.id == receipt_id).with_for_update())
    audit = None
    if office_only(db):
        audit = receipt_intervention(db, record, actor, intervention)
        if audit and record.status == 'confirmed' and record.receiver != actor.username:
            owned(record, actor)
    elif choices:
        if actor.role != 'admin':
            raise ReceivingError('Só Administrador pode selecionar uma encomenda.',403)
        if record is None:
            raise ReceivingError('Entrada não encontrada.',404)
    else:
        owned(record, actor)
    if record.version != version:
        raise ReceivingError('A revisão apresentada está desatualizada. Revê novamente os dados.')
    if record.status == 'confirmed':
        return record.id  # Retry of the same confirmation has no side effects.
    if record.received_on.year >= 2027:
        from .load_numbering import allocate
        record.code = allocate(db, record)
    if db.scalar(select(Carga.id).where(Carga.codigo == record.code)) is not None:
        raise ReceivingError('Já existe uma carga com este código. A entrada não foi duplicada.')
    if not db.scalar(select(ReceiptLine.id).where(ReceiptLine.receipt_id == record.id)):
        raise ReceivingError('A carga não contém artigos.')
    # A legacy stock code without a Carga row is also occupied; never attach new history to it.
    if db.scalar(select(Stock.id).where(Stock.carga == record.code)) is not None:
        raise ReceivingError('Há stock antigo com este código de carga. Requer reconciliação prévia.')
    from .lots import assert_lot
    for line in db.scalars(select(ReceiptLine).where(ReceiptLine.receipt_id == record.id)):
        assert_lot(db, line.lote, line.artigo)
    carga = Carga(codigo=record.code, entrada=record.received_on, funcionario=None)
    db.add(carga)
    db.flush()
    record.carga_id, record.receiver = carga.id, actor.username
    record.status, record.confirmed_at = 'confirmed', now_utc()
    db.flush()
    from .commercial import allocate_incoming
    allocate_incoming(db,actor,record,choices,preview_digest=preview_digest)
    if audit:
        db.add(audit)
    db.add(Audit(username=actor.username, action='CONFIRMAR_ENTRADA', details=f'Entrada {record.id}; carga {record.code}.'))
    return record.id


def received_pairs(db, receipt_id):
    """Old schema fixtures and verified pre-update snapshots have no type evidence."""
    from sqlalchemy import inspect
    if '_received_pair_column' not in db.info:
        db.info['_received_pair_column'] = any(
            column['name'] == 'received_stacked' for column in inspect(db.connection()).get_columns('receipt_lines')
        )
    if not db.info['_received_pair_column']:
        return set()
    return set(db.scalars(select(ReceiptLine.id).where(
        ReceiptLine.receipt_id == receipt_id, ReceiptLine.received_stacked.is_(True)
    )))


def require_putaway_type(db, line, stacked):
    pairs = received_pairs(db,line.receipt_id)
    if not stacked and line.id in pairs:
        raise ReceivingError('A entrada identifica conjuntos sobrepostos. Manter o tipo e usar Chão.')
    if stacked and line.id not in pairs and pairs and db.scalar(select(ReceiptLine.id).where(
        ReceiptLine.receipt_id == line.receipt_id, ReceiptLine.artigo == line.artigo, ReceiptLine.lote == line.lote,
        ReceiptLine.id.in_(pairs)
    )):
        raise ReceivingError('A entrada tem grupos normal e sobreposto distintos para este artigo/lote.')


def remaining(db, line):
    placed = db.scalar(select(func.coalesce(func.sum(Putaway.quantidade), 0)).where(
        Putaway.line_id == line.id, Putaway.status == 'confirmed'))
    from .commercial import allocated
    from .receipt_corrections import pending_delta
    return line.quantidade + pending_delta(db,line.id) - placed - allocated(db,line.id)


def canonical_location(db, value):
    value = required(value, 'Localização')
    if is_floor(value):
        floors = [code for code in db.scalars(select(Location.codigo).order_by(Location.id)).all() if is_floor(code)]
        return value if value in floors else ('Chão' if 'Chão' in floors else (floors[0] if floors else 'Chão'))
    return value.upper()


def destination(db, value, qty, pending=None):
    value = canonical_location(db, value)
    if not is_floor(value):
        value = value.upper()
        try:
            validate_location(db, value)
        except WarehouseError as error:
            raise ReceivingError(str(error), 400) from error
    from .physical_locations import require_free
    require_free(db,value,qty,pending)
    location = db.scalar(select(Location).where(Location.codigo == value).with_for_update())
    if location is None or not location.active:
        raise ReceivingError('A posição não existe ou está inativa no catálogo de localizações.')
    # Capacity belongs to this exact owner/warehouse area; no global one-unit rule.
    used = db.scalar(select(func.coalesce(func.sum(Stock.quantidade), 0)).where(Stock.local == value))
    if location.capacidade is not None and used + qty > location.capacidade:
        raise ReceivingError('Posição ocupada ou quantidade superior à capacidade configurada.')
    return value


def confirmed_line(db, line_id):
    line = db.scalar(select(ReceiptLine).where(ReceiptLine.id == line_id).with_for_update())
    if line is None:
        raise ReceivingError('Linha não encontrada.', 404)
    receipt = db.get(Receipt, line.receipt_id)
    if receipt.status != 'confirmed':
        raise ReceivingError('A receção ainda não foi confirmada.')
    from .lots import assert_lot
    assert_lot(db, line.lote, line.artigo)
    return line, receipt


@operation
def review_putaway(db, actor, key, line_id, local, quantidade, stacked=False, *, revision=0):
    from .stacked import validate
    stacked = validate(db, stacked, local)
    key, qty = request_key(key), quantity(quantidade)
    previous = db.scalar(select(Putaway).where(Putaway.request_key == key))
    if previous:
        owned(previous, actor)
        if previous.status=='cancelled':raise ReceivingError('Atribuição cancelada; abrir novo pedido.')
        canonical = canonical_location(db, local)
        if (previous.line_id, previous.local, previous.quantidade, previous.stacked) != (line_id, canonical, qty, stacked):
            raise ReceivingError('Pedido já utilizado com outros dados.')
        if previous.status == 'draft':
            check_putaway_revision(db, line_id, revision, previous)
        return previous.id
    line, receipt = confirmed_line(db, line_id)
    check_putaway_revision(db, line_id, revision)
    from .receipt_corrections import require_line_clear
    require_line_clear(db, line_id)
    require_putaway_type(db, line, stacked)
    from .physical_locations import pending_line_quantity
    if qty > remaining(db, line)-pending_line_quantity(db,line.id):
        raise ReceivingError('Quantidade superior às paletes que aguardam arrumação.')
    local = destination(db, local, qty)
    record = Putaway(request_key=key, line_id=line.id, local=local, quantidade=qty, created_by=actor.id, stacked=stacked)
    db.add(record)
    db.flush()
    from .physical_locations import putaway_hold
    putaway_hold(db,actor,record)
    return record.id


@operation
def confirm_putaway(db, actor, putaway_id):
    record = db.scalar(select(Putaway).where(Putaway.id == putaway_id).with_for_update())
    owned(record, actor)
    if record.status == 'confirmed':
        return record.id
    if record.status=='cancelled':raise ReceivingError('Atribuição cancelada. Não foi arrumado stock.')
    check_putaway_revision(db, record.line_id, operation=record)
    return commit_putaway(db, actor, record)


@operation(administrative=True)
def reconcile_putaway(db, actor, putaway_id, revision, evidence, *, article=None, lot=None):
    from .physical_locations import common_state, _emit
    from .receipt_corrections import latest, proof_available, require_line_clear

    if actor.role != 'admin' or not office_only(db):
        raise ReceivingError('Reconciliação de arrumação exclusiva do escritório Iberbag/Ovar.', 403)
    evidence = required_note(evidence, 'Prova da presença, etiqueta e identidade na posição')
    record = db.scalar(select(Putaway).where(Putaway.id == putaway_id).with_for_update())
    if not record:
        raise ReceivingError('Tarefa de arrumação inexistente.', 404)
    details = f'Arrumação {record.id}; revisão {revision}; {evidence}'
    if record.status == 'cancelled' and proof_available(db):
        from .database import ReceiptCorrection
        previous = db.scalar(select(ReceiptPutawayReplacement).where(ReceiptPutawayReplacement.old_task_id == record.id))
        if previous:
            event = db.get(ReceiptCorrection, previous.correction_id)
            if (previous.actor_id, previous.evidence, event.revision, event.article, event.lot) == (
                actor.id, evidence, revision, article, lot
            ):
                return previous.new_task_id
            raise ReceivingError('A tarefa já foi reconciliada com outra identidade ou prova.')
    if record.status == 'confirmed' and db.scalar(select(Audit.id).where(
        Audit.username == actor.username, Audit.action == 'RECONCILIAR_ARRUMACAO', Audit.details == details
    ).limit(1)):
        return record.id
    line, receipt = confirmed_line(db, record.line_id)
    current = latest(db, receipt.id)
    position = common_state(db, record.local)
    if (record.status != 'draft' or record.quantidade != 1 or not current or current.revision != revision
            or current.putaway_cutoff < record.id or not position or position['state'] != 'pending_putaway'
            or position['source_id'] != record.id or position['source_kind'] != 'putaway'
            or position['context_id'] != context_id(db)):
        raise ReceivingError('A tarefa antiga já não corresponde à atribuição exclusiva da posição.')
    if proof_available(db) and current.kind == 'identity' and current.line_id == line.id and remaining(db, line) == 0:
        require_line_clear(db, line.id)
        target = db.get(ReceiptLine, current.target_line_id)
        if (not target or (article, lot) != (target.artigo, target.lote)
                or current.stock_id or not current.target_created or current.quantity != 1
                or line.quantidade != 1 or remaining(db, target) != 1):
            raise ReceivingError('A identidade revista e a palete única têm de ser comprovadas na posição.')
        import secrets
        replacement = Putaway(request_key=secrets.token_hex(16), line_id=target.id, local=record.local,
                              quantidade=1, created_by=actor.id, stacked=False)
        db.add(replacement)
        db.flush()
        db.add(ReceiptPutawayReplacement(old_task_id=record.id, new_task_id=replacement.id,
                                         correction_id=current.id, actor_id=actor.id, evidence=evidence,
                                         created_at=now_utc()))
        db.flush()
        record.status = 'cancelled'
        db.flush()
        _emit(db, actor, record.local, 'putaway_hold', replacement.id, reason=evidence)
        record = replacement
    elif (article or lot) and (article, lot) != (line.artigo, line.lote):
        raise ReceivingError('A identidade conferida não corresponde à tarefa ou à revisão comprovada.')
    result = commit_putaway(db, actor, record, reconciliation=evidence)
    db.add(Audit(username=actor.username, action='RECONCILIAR_ARRUMACAO', details=details))
    return result


def commit_putaway(db, actor, record, *, reconciliation=None):
    from .receipt_corrections import require_line_clear, require_stock_clear
    require_line_clear(db, record.line_id)
    line, receipt = confirmed_line(db, record.line_id)
    require_putaway_type(db, line, record.stacked)
    from .physical_locations import pending_line_quantity,putaway_commit
    if record.quantidade > remaining(db, line)-pending_line_quantity(db,line.id,record.id):
        raise ReceivingError('As paletes já foram arrumadas por outra operação. Atualiza a lista.')
    from .stacked import validate
    validate(db, record.stacked, record.local)
    destination(db, record.local, record.quantidade, pending=('putaway',record.id))
    stock = db.scalar(select(Stock).where(Stock.artigo == line.artigo, Stock.lote == line.lote,
        Stock.carga == receipt.code, Stock.local == record.local, Stock.stacked == record.stacked).with_for_update())
    if stock:
        require_stock_clear(db, stock.id)
        if stock.quantidade + record.quantidade > MAX_INT:
            raise ReceivingError('Quantidade excede o limite técnico do grupo de stock.')
        stock.quantidade += record.quantidade
    else:
        stock = Stock(artigo=line.artigo, lote=line.lote, carga=receipt.code,
                      local=record.local, quantidade=record.quantidade, stacked=record.stacked)
        db.add(stock)
    db.flush()
    from .contexts import label
    receipt.ddn_label = label(db)
    record.stock_id, record.arranger = stock.id, actor.username
    record.status, record.confirmed_at = 'confirmed', now_utc()
    from .putaway_pdf import render_pdf
    record.document_pdf = render_pdf(record, line, receipt)
    record.document_sha256 = hashlib.sha256(record.document_pdf).hexdigest()
    db.flush()
    putaway_commit(db, actor, record, **({"reason": reconciliation} if reconciliation else {}))
    db.add(Audit(username=actor.username, action='CONFIRMAR_ARRUMACAO',
        details=f'Arrumação {record.id}; entrada {receipt.id}; linha {line.id}; {record.quantidade} paletes em {record.local}; stock {stock.id}; sobrepostas={record.stacked}.'))
    return record.id


@operation
def review_putaway_batch(db, actor, key, line_id, locations, *, revision=0):
    key = request_key(key)
    if not 1 <= len(locations) <= 50:
        raise ReceivingError('Indicar de 1 a 50 localizações nesta revisão.', 400)
    canonical = [canonical_location(db, local) for local in locations]
    racks = [local for local in canonical if not is_floor(local)]
    if len(racks) != len(set(racks)):
        raise ReceivingError('Uma localização de estante só pode ser usada uma vez nesta revisão.')
    keys = [key] + [hashlib.sha256(f'{key}:{index}'.encode()).hexdigest()[:32]
                    for index in range(1, 50)]
    existing = db.scalars(select(Putaway).where(Putaway.request_key.in_(keys))).all()
    if existing and len(existing) != len(canonical):
        raise ReceivingError('Pedido já utilizado com outra seleção de localizações.')
    if not existing:
        line, _ = confirmed_line(db, line_id)
        from .physical_locations import pending_line_quantity
        if len(canonical) > remaining(db, line) - pending_line_quantity(db, line_id):
            raise ReceivingError('A seleção excede as paletes por arrumar.')
    return [review_putaway.__wrapped__(db, actor, line_key, line_id, local, 1, revision=revision)
            for line_key, local in zip(keys, canonical)]


@operation
def confirm_putaway_batch(db, actor, identifiers):
    if not 1 <= len(identifiers) <= 50 or len(set(identifiers)) != len(identifiers):
        raise ReceivingError('Seleção de arrumações inválida.', 400)
    return [confirm_putaway.__wrapped__(db, actor, ident) for ident in identifiers]


def check_putaway_revision(db, line_id, revision=None, operation=None):
    from .receipt_corrections import available, latest
    if not available(db):
        return
    line = db.get(ReceiptLine, line_id)
    event = latest(db, line.receipt_id) if line else None
    if (revision is not None and revision != (event.revision if event else 0)
            or event and operation and operation.id <= event.putaway_cutoff):
        raise ReceivingError('A entrada foi corrigida. Consultar a revisão atual e reconciliar a tarefa anterior.')
