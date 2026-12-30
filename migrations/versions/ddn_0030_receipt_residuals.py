"""Specific physical proofs, audited putaway substitution and transfer lineage."""
from importlib import import_module
from pathlib import Path

from alembic import op
from sqlalchemy import BigInteger, Column, DateTime, ForeignKeyConstraint, Integer, Text, UniqueConstraint, text

revision = 'ddn_0030'
down_revision = 'ddn_0029'
branch_labels = None
depends_on = None


def upgrade():
    table = import_module('migrations.versions.ddn_0008_valmet_shipping').table
    table('receipt_occurrence_proofs', [
        Column('occurrence_id', Integer, nullable=False),
        Column('count_id', Integer, nullable=False),
        Column('quantity', Integer, nullable=False),
        Column('position_clock', BigInteger, nullable=False),
        Column('actor_id', Integer, nullable=False),
        Column('evidence', Text, nullable=False),
        Column('created_at', DateTime, nullable=False),
    ], refs=[('occurrence_id', 'receipt_corrections'), ('count_id', 'inventory_counts')],
        constraints=[ForeignKeyConstraint(['actor_id'], ['users.id']), UniqueConstraint('context_id', 'occurrence_id')])
    table('receipt_putaway_replacements', [
        Column('old_task_id', Integer, nullable=False),
        Column('new_task_id', Integer, nullable=False),
        Column('correction_id', Integer, nullable=False),
        Column('actor_id', Integer, nullable=False),
        Column('evidence', Text, nullable=False),
        Column('created_at', DateTime, nullable=False),
    ], refs=[('old_task_id', 'putaways'), ('new_task_id', 'putaways'), ('correction_id', 'receipt_corrections')],
        constraints=[ForeignKeyConstraint(['actor_id'], ['users.id']), UniqueConstraint('context_id', 'old_task_id'),
                     UniqueConstraint('context_id', 'new_task_id'), UniqueConstraint('context_id', 'correction_id')])
    conn = op.get_bind()
    if conn.dialect.name != 'postgresql':
        return
    schema = conn.dialect.identifier_preparer.quote(conn.scalar(text('SELECT current_schema()')))
    conn.exec_driver_sql(Path(__file__).with_suffix('.sql').read_text(encoding='utf-8').replace('__SCHEMA__', schema))

    def extend(function, anchor, replacement):
        definition = conn.scalar(text('SELECT pg_get_functiondef(to_regprocedure(:name))'), {'name':function})
        if definition.count(anchor) != 1:
            raise RuntimeError(f'Guarda publicada inesperada: {function}')
        conn.exec_driver_sql(definition.replace(anchor, replacement))

    for function in ('ddn_receipt_correction_provenance()', 'ddn_receipt_review_allocation()'):
        extend(function, 'receipt_occurrence_resolutions', 'receipt_occurrence_proofs')
    # The published hold event can hand ownership from the cancelled task directly to its
    # proven replacement. The position does not pass through the free state.
    extend('ddn_shared_event()', "IF h.state<>'free' OR put.status<>'draft' OR put.created_by<>u.id THEN",
           """IF (h.state<>'free' AND NOT (
          h.state='pending_putaway' AND h.context_id=NEW.context_id AND u.role='admin'
          AND EXISTS (SELECT 1 FROM receipt_putaway_replacements x JOIN putaways prior ON prior.id=x.old_task_id
           AND prior.context_id=x.context_id WHERE x.context_id=NEW.context_id AND x.old_task_id=h.source_id
           AND x.new_task_id=put.id AND x.actor_id=u.id AND prior.status='cancelled' AND x.evidence=NEW.reason)
        )) OR put.status<>'draft' OR put.created_by<>u.id THEN""")
    extend('ddn_shared_putaway_complete()', 'ELSIF NOT EXISTS(SELECT 1 FROM physical_location_events WHERE',
           """ELSIF current_record.status='cancelled' AND EXISTS (
       SELECT 1 FROM receipt_putaway_replacements x JOIN physical_location_events e
        ON e.ref_id=x.new_task_id AND e.context_id=x.context_id AND e.physical_id=pos.id
       WHERE x.context_id=current_record.context_id AND x.old_task_id=current_record.id
        AND e.kind='putaway_hold' AND e.actor_id=x.actor_id AND e.reason=x.evidence
    ) THEN RETURN NEW;
  ELSIF NOT EXISTS(SELECT 1 FROM physical_location_events WHERE""")
    extend('ddn_receipt_placed_origin(integer,integer,integer)', ' ) OR EXISTS (\n   SELECT 1 FROM stock_transfers',
           """ ) THEN 0 WHEN EXISTS (
   SELECT 1 FROM stock_transfers""")
    extend('ddn_receipt_placed_origin(integer,integer,integer)', ' ) THEN 0 ELSE\n   (SELECT',
           """ ) THEN ddn_receipt_transferred_origin(ctx,line,position_stock) ELSE
   (SELECT""")


def downgrade():
    raise RuntimeError('Restaurar backup reconciliado antes de remover as provas físicas.')
