"""Recognize proven released allocations in the existing compensation guard."""
from pathlib import Path

from alembic import op
from sqlalchemy import text

revision = 'ddn_0035'
down_revision = 'ddn_0034'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    if conn.dialect.name != 'postgresql':
        return
    from iberbag.transfer import read_data

    conn.execute(text('SELECT pg_advisory_xact_lock(72834001)'))
    # Fresh installations seed the catalogue after applying the Alembic chain.
    if conn.scalar(text('''SELECT EXISTS (SELECT 1 FROM iberbag_allocation_events)
        OR EXISTS (SELECT 1 FROM iberbag_pending_decisions)
        OR EXISTS (SELECT 1 FROM pending_allocations WHERE context_id=1)
        OR EXISTS (SELECT 1 FROM stock_adjustments WHERE context_id=1)''')):
        read_data(conn)
    schema = conn.dialect.identifier_preparer.quote(conn.scalar(text('SELECT current_schema()')))
    conn.exec_driver_sql(Path(__file__).with_suffix('.sql').read_text(encoding='utf-8').replace('__SCHEMA__', schema))
    def extend(function, anchor, replacement):
        definition = conn.scalar(text('SELECT pg_get_functiondef(to_regprocedure(:name))'), {'name':function})
        if definition.count(anchor)!=1:
            raise RuntimeError(f'Guarda publicada inesperada: {function}')
        conn.exec_driver_sql(definition.replace(anchor,replacement))

    anchor = 'IF compensated IS NULL OR ddn_iberbag_committed(NEW.artigo,NEW.lote,NEW.carga,NEW.stacked,compensated) THEN'
    extend('ddn_iberbag_adjustment_guard()', anchor, '''IF compensated IS NULL OR (
   ddn_iberbag_committed(NEW.artigo,NEW.lote,NEW.carga,NEW.stacked,compensated)
   AND NOT ddn_iberbag_released_compensation(compensated,NEW.local,NEW.artigo,NEW.lote,NEW.carga,
                                            NEW.stacked,NEW.delta,NEW.stock_id)
 ) THEN''')

    # This gate checks the original type before the adjustment is inserted. The
    # deferred compensation guard still verifies the order, quantity and inventory.
    anchor = 'AND l.artigo=NEW.artigo AND l.lote=NEW.lote AND r.code=NEW.carga) THEN'
    extend('ddn_stacked_guard()', anchor, '''AND l.artigo=NEW.artigo AND l.lote=NEW.lote AND r.code=NEW.carga)
        AND NOT EXISTS (
          SELECT 1 FROM iberbag_allocation_events e
          JOIN pending_allocations a ON a.context_id=e.context_id AND a.id=e.allocation_id
          JOIN customer_pending cp ON cp.context_id=a.context_id AND cp.id=a.pending_id
          JOIN dispatch_lines d ON d.context_id=cp.context_id AND d.id=cp.line_id
          WHERE e.context_id=NEW.context_id AND e.kind='release' AND e.credited_stock_id=NEW.stock_id
            AND e.source=NEW.local AND d.stacked=NEW.stacked
        ) THEN''')


def downgrade():
    raise RuntimeError('Restaurar backup reconciliado antes de remover a guarda de compensação.')
