"""Append-only locations, decisions and specific proofs for allocated Iberbag stock."""
from pathlib import Path

from alembic import op
from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, DateTime, ForeignKey, Integer, String, Text, text

revision = 'ddn_0034'
down_revision = 'ddn_0033'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'iberbag_allocation_events',
        Column('id', Integer, primary_key=True),
        Column('context_id', Integer, ForeignKey('storage_contexts.id'), nullable=False, server_default='1'),
        Column('allocation_id', Integer, ForeignKey('pending_allocations.id'), nullable=False),
        Column('kind', String(12), nullable=False),
        Column('source_pending', Integer, ForeignKey('customer_pending.id')),
        Column('target_pending', Integer, ForeignKey('customer_pending.id')),
        Column('source', String(120), nullable=False),
        Column('destination', String(120), nullable=False),
        Column('quantity', Integer, nullable=False),
        Column('occurrence_id', Integer, ForeignKey('receipt_corrections.id'), unique=True),
        Column('credited_stock_id', Integer, ForeignKey('stock.id')),
        Column('credit_before', Integer),
        Column('previous_id', Integer, nullable=False),
        Column('source_clock', BigInteger, nullable=False),
        Column('target_clock', BigInteger, nullable=False),
        Column('request_key', String(64), nullable=False, unique=True),
        Column('reviewed_digest', String(64), nullable=False),
        Column('actor_id', Integer, ForeignKey('users.id'), nullable=False),
        Column('reason', Text, nullable=False),
        Column('evidence', Text, nullable=False),
        Column('created_at', DateTime, nullable=False),
        CheckConstraint("context_id=1 AND quantity>0 AND kind IN ('receive','locate','move','reassign','hold','release','collect','resolve')", name='iberbag_allocation_event_valid'),
    )
    op.create_index('ix_allocation_event_history', 'iberbag_allocation_events', ['allocation_id', 'id'])
    op.create_index('ix_allocation_event_from', 'iberbag_allocation_events', ['source_pending'])
    op.create_index('ix_allocation_event_to', 'iberbag_allocation_events', ['target_pending'])
    op.create_table(
        'iberbag_discount_proofs',
        Column('id', Integer, primary_key=True),
        Column('context_id', Integer, ForeignKey('storage_contexts.id'), nullable=False, server_default='1'),
        Column('occurrence_id', Integer, ForeignKey('receipt_corrections.id'), unique=True),
        Column('incident_id', Integer, ForeignKey('stock_incidents.id'), unique=True),
        Column('pick_id', Integer, ForeignKey('dispatch_picks.id'), nullable=False),
        Column('actor_id', Integer, ForeignKey('users.id'), nullable=False),
        Column('position_clock', BigInteger, nullable=False),
        Column('inherited_resolution', Boolean, nullable=False, server_default=text('false')),
        Column('document_sha256', String(64), nullable=False),
        Column('request_key', String(64), nullable=False, unique=True),
        Column('reviewed_digest', String(64), nullable=False),
        Column('reason', Text, nullable=False),
        Column('evidence', Text, nullable=False),
        Column('created_at', DateTime, nullable=False),
        CheckConstraint('context_id=1 AND (occurrence_id IS NULL)<>(incident_id IS NULL)', name='iberbag_discount_proof_origin'),
    )
    conn = op.get_bind()
    if conn.dialect.name != 'postgresql':
        return
    schema = conn.dialect.identifier_preparer.quote(conn.scalar(text('SELECT current_schema()')))
    sql = Path(__file__).with_suffix('.sql').read_text(encoding='utf-8').replace('__SCHEMA__', schema)
    commands, rack_branch = sql.split('-- SHARED RACK BRANCH\n')
    conn.exec_driver_sql(commands)

    def extend(function, anchor, replacement):
        definition = conn.scalar(text('SELECT pg_get_functiondef(to_regprocedure(:name))'), {'name': function})
        if definition.count(anchor) != 1:
            raise RuntimeError(f'Guarda publicada inesperada: {function}')
        conn.exec_driver_sql(definition.replace(anchor, replacement))

    anchor = "  ELSIF NEW.kind IN('inventory_hold','inventory_commit') THEN"
    extend('ddn_shared_event()', anchor, rack_branch + anchor)
    anchor = "    ELSIF h.state='pending_putaway' AND NOT EXISTS(SELECT 1 FROM putaways"
    extend('ddn_shared_stock_guard()', anchor, """    ELSIF h.state='pending_putaway' AND h.source_kind='iberbag_allocation' THEN
      IF NOT EXISTS (SELECT 1 FROM iberbag_allocation_events e
        JOIN pending_allocations a ON a.id=e.allocation_id AND a.context_id=e.context_id
        JOIN receipt_lines l ON l.id=a.receipt_line_id AND l.context_id=a.context_id
        JOIN receipts r ON r.id=l.receipt_id AND r.context_id=l.context_id
        WHERE e.allocation_id=h.source_id AND e.kind='release' AND e.source=NEW.local
          AND e.context_id=NEW.context_id AND e.xmin=pg_current_xact_id()::xid
          AND (l.artigo,l.lote,r.code,e.quantity)=(NEW.artigo,NEW.lote,NEW.carga,NEW.quantidade)) THEN
        RAISE EXCEPTION 'Allocated rack cannot be credited without commercial release' USING ERRCODE='23514';
      END IF;
    ELSIF h.state='pending_putaway' AND NOT EXISTS(SELECT 1 FROM putaways""")
    anchor = '  n:=h; n.version:=h.version+1;'
    extend('ddn_shared_event()', anchor, anchor + """
  IF h.source_kind='iberbag_allocation' AND NEW.kind NOT IN ('allocation_out','allocation_stock') THEN
    RAISE EXCEPTION 'Rack occupied by allocated Iberbag material' USING ERRCODE='23514';
  END IF;""")
    extend('wms_allocation_consistency()', "SELECT coalesce(sum(quantidade),0) INTO allocated FROM pending_allocations\n            WHERE pending_id=NEW.pending_id AND context_id=NEW.context_id;", 'allocated := ddn_iberbag_pending_balance(NEW.context_id,NEW.pending_id);')
    extend('ddn_iberbag_dispatch_book()', "(SELECT coalesce(sum(a.quantidade),0) FROM pending_allocations a\n            WHERE a.context_id=1 AND a.pending_id=p.id)", 'ddn_iberbag_pending_balance(p.context_id,p.id)')
    anchor = "AND c.kind='occurrence' AND proof.id IS NULL"
    extend('ddn_iberbag_dispatch_book()', anchor, anchor + """
          AND NOT EXISTS (SELECT 1 FROM iberbag_discount_proofs pp WHERE pp.occurrence_id=c.id AND pp.pick_id=p.id)
          AND NOT EXISTS (SELECT 1 FROM iberbag_allocation_events ee WHERE ee.occurrence_id=c.id)""")
    extend('ddn_iberbag_new_incident()', ' IF stage IS NULL THEN RETURN NEW; END IF;', """ IF stage IS NULL THEN
   IF EXISTS (SELECT 1 FROM dispatch_orders WHERE context_id=1 AND id=preparation AND office AND status='confirmed')
       AND (EXISTS (SELECT 1 FROM preparation_completions WHERE context_id=1 AND order_id=preparation)
            OR EXISTS (SELECT 1 FROM preparation_compensations WHERE context_id=1 AND order_id=preparation)
            OR NEW.quantidade+(SELECT coalesce(sum(i.quantidade),0) FROM stock_incidents i
              WHERE i.context_id=1 AND i.pick_id=NEW.pick_id AND (i.status='open' OR (
                i.status='resolved' AND NOT EXISTS (SELECT 1 FROM iberbag_discount_proofs p WHERE p.incident_id=i.id)
              )))>picked) THEN
      RAISE EXCEPTION 'Invalid legacy dispatch incident or active quantity' USING ERRCODE='23514';
   END IF;
   RETURN NEW;
 END IF;""")
    anchor = 'AND NOT EXISTS (SELECT 1 FROM iberbag_pick_proofs WHERE context_id=OLD.context_id AND incident_id=OLD.id)'
    extend('ddn_iberbag_resolution_requires_proof()', anchor, anchor + """
   AND NOT EXISTS (SELECT 1 FROM iberbag_discount_proofs WHERE context_id=OLD.context_id AND incident_id=OLD.id)""")


def downgrade():
    raise RuntimeError('Restaurar backup reconciliado antes de remover o histórico comercial.')
