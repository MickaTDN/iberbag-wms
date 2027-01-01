"""Append-only Iberbag commercial decisions and physical confirmation."""
from importlib import import_module
from pathlib import Path

from alembic import op
from sqlalchemy import BigInteger, Column, Date, DateTime, ForeignKeyConstraint, Integer, String, Text, UniqueConstraint, text

revision = 'ddn_0031'
down_revision = 'ddn_0030'
branch_labels = None
depends_on = None


def upgrade():
    table = import_module('migrations.versions.ddn_0008_valmet_shipping').table
    audit = lambda: [
        Column('actor_id', Integer, nullable=False),
        Column('reason', Text, nullable=False),
        Column('created_at', DateTime, nullable=False),
    ]
    user = lambda: ForeignKeyConstraint(['actor_id'], ['users.id'])
    table('iberbag_pending_decisions', [
        Column('pending_id', Integer, nullable=False), Column('kind', String(12), nullable=False),
        Column('loading_date', Date), Column('request_key', String(32), nullable=False), *audit(),
    ], refs=[('pending_id', 'customer_pending')],
        constraints=[user(), UniqueConstraint('context_id', 'request_key')])
    table('iberbag_loading_events', [
        Column('order_id', Integer, nullable=False), Column('kind', String(12), nullable=False),
        Column('request_key', String(64), nullable=False), *audit(),
    ], refs=[('order_id', 'dispatch_orders')],
        constraints=[user(), UniqueConstraint('context_id', 'request_key')])
    table('iberbag_pick_collections', [
        Column('pick_id', Integer, nullable=False), *audit(),
    ], refs=[('pick_id', 'dispatch_picks')],
        constraints=[user(), UniqueConstraint('context_id', 'pick_id')])
    table('iberbag_pick_proofs', [
        Column('incident_id', Integer, nullable=False),
        Column('position_clock', BigInteger, nullable=False),
        Column('document_hash', String(64), nullable=False), *audit(),
    ], refs=[('incident_id', 'stock_incidents')],
        constraints=[user(), UniqueConstraint('context_id', 'incident_id')])
    table('iberbag_dispatch_seeds', [
        Column('year', Integer, nullable=False), Column('first_number', Integer, nullable=False), *audit(),
    ], constraints=[user(), UniqueConstraint('context_id', 'year')])
    table('iberbag_dispatch_numbers', [
        Column('order_id', Integer, nullable=False), Column('year', Integer, nullable=False),
        Column('number', Integer, nullable=False), Column('reference', String(8), nullable=False),
        Column('customer_reference', String(120), nullable=False), *audit(),
    ], refs=[('order_id', 'dispatch_orders')],
        constraints=[user(), UniqueConstraint('context_id', 'year', 'number'),
                     UniqueConstraint('context_id', 'reference'), UniqueConstraint('context_id', 'order_id')])
    for name, column in (
        ('iberbag_pending_decisions', 'pending_id'), ('iberbag_loading_events', 'order_id'),
    ):
        op.create_index(f'ix_{name}_{column}', name, ['context_id', column, 'id'])
    conn = op.get_bind()
    if conn.dialect.name != 'postgresql':
        return
    schema = conn.dialect.identifier_preparer.quote(conn.scalar(text('SELECT current_schema()')))
    conn.exec_driver_sql(Path(__file__).with_suffix('.sql').read_text(encoding='utf-8').replace('__SCHEMA__', schema))

    anchor = "u.role<>'admin' OR NOT EXISTS(SELECT 1 FROM preparation_completions WHERE order_id=ord.id AND context_id=NEW.context_id AND actor=u.username)"
    definition = conn.scalar(text("SELECT pg_get_functiondef('ddn_shared_event()'::regprocedure)"))
    if definition.count(anchor) != 1:
        raise RuntimeError('Guarda física da recolha inesperada.')
    conn.exec_driver_sql(definition.replace(anchor, """(CASE WHEN EXISTS (
          SELECT 1 FROM iberbag_loading_events e WHERE e.context_id=NEW.context_id AND e.order_id=ord.id AND e.kind='confirmed'
        ) THEN NOT EXISTS (
          SELECT 1 FROM iberbag_pick_collections c JOIN dispatch_picks k ON k.context_id=c.context_id AND k.id=c.pick_id
          JOIN dispatch_lines l ON l.context_id=k.context_id AND l.id=k.line_id
          WHERE c.context_id=NEW.context_id AND c.actor_id=u.id AND c.reason=NEW.reason
            AND l.order_id=ord.id AND k.stock_id=NEW.stock_id AND k.local=p.label
        ) ELSE (""" + anchor + """) END)"""))


def downgrade():
    raise RuntimeError('Restaurar backup reconciliado antes de remover o livro de saídas Iberbag.')
