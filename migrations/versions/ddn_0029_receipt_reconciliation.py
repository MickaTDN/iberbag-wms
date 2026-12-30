"""Preserve receipt provenance and hold divergent material until reconciled."""
from importlib import import_module
from pathlib import Path

from alembic import op
from sqlalchemy import Column, DateTime, ForeignKeyConstraint, Integer, Text, UniqueConstraint, text

revision = 'ddn_0029'
down_revision = 'ddn_0028'
branch_labels = None
depends_on = None


def upgrade():
    table = import_module('migrations.versions.ddn_0008_valmet_shipping').table
    table('receipt_occurrence_resolutions', [
        Column('occurrence_id', Integer, nullable=False),
        Column('inventory_id', Integer, nullable=False),
        Column('actor_id', Integer, nullable=False),
        Column('evidence', Text, nullable=False),
        Column('created_at', DateTime, nullable=False),
    ], refs=[('occurrence_id', 'receipt_corrections'), ('inventory_id', 'physical_inventories')],
        constraints=[ForeignKeyConstraint(['actor_id'], ['users.id']), UniqueConstraint('context_id', 'occurrence_id')])
    op.add_column('pending_allocations', Column('correction_id', Integer))
    conn = op.get_bind()
    if conn.dialect.name != 'postgresql':
        return
    op.create_foreign_key('pending_allocation_correction_scope', 'pending_allocations', 'receipt_corrections',
                          ['context_id', 'correction_id'], ['context_id', 'id'])
    op.drop_constraint('pending_allocation_unique', 'pending_allocations', type_='unique')
    op.create_index('pending_allocation_original_unique', 'pending_allocations', ['pending_id', 'receipt_line_id'],
                    unique=True, postgresql_where=text('correction_id IS NULL'))
    op.create_index('pending_allocation_revision_unique', 'pending_allocations',
                    ['pending_id', 'receipt_line_id', 'correction_id'], unique=True,
                    postgresql_where=text('correction_id IS NOT NULL'))
    schema = conn.dialect.identifier_preparer.quote(conn.scalar(text('SELECT current_schema()')))
    op.execute(Path(__file__).with_suffix('.sql').read_text(encoding='utf-8').replace('__SCHEMA__', schema))

    definition = conn.scalar(text("SELECT pg_get_functiondef('ddn_shared_event()'::regprocedure)"))
    anchor = "put.status<>'confirmed' OR put.created_by<>u.id OR NEW.stock_id"
    if definition.count(anchor) != 1:
        raise RuntimeError('Guarda física da arrumação inesperada.')
    op.execute(definition.replace(anchor, """put.status<>'confirmed' OR (
          CASE WHEN NEW.context_id=1 AND EXISTS (
            SELECT 1 FROM receipt_lines rl JOIN receipt_corrections c
              ON c.receipt_id=rl.receipt_id AND c.context_id=rl.context_id
            WHERE rl.id=put.line_id AND rl.context_id=NEW.context_id
              AND c.revision IS NOT NULL AND c.putaway_cutoff>=put.id
          ) THEN NOT (
            u.role='admin' AND put.arranger=u.username
            AND NEW.reason <> 'Movimento físico confirmado' AND length(btrim(NEW.reason)) BETWEEN 1 AND 2000
          ) ELSE put.created_by<>u.id END
        ) OR NEW.stock_id"""))



def downgrade():
    raise RuntimeError('Restaurar backup reconciliado antes de remover a reconciliação de entradas.')
