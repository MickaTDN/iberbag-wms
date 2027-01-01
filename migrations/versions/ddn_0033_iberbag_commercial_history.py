"""Protect legacy commitments and reconcile shared releases in both directions."""
from pathlib import Path

from alembic import op
from sqlalchemy import text

revision = 'ddn_0033'
down_revision = 'ddn_0032'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    if conn.dialect.name != 'postgresql':
        return
    from iberbag.commercial_history import check_database_history

    conn.execute(text('SELECT pg_advisory_xact_lock(72834001)'))
    check_database_history(conn)
    schema = conn.dialect.identifier_preparer.quote(conn.scalar(text('SELECT current_schema()')))
    conn.exec_driver_sql(Path(__file__).with_suffix('.sql').read_text(encoding='utf-8').replace('__SCHEMA__', schema))

    def extend(function, anchor, replacement):
        definition = conn.scalar(text('SELECT pg_get_functiondef(to_regprocedure(:name))'), {'name':function})
        if definition.count(anchor)!=1:
            raise RuntimeError(f'Guarda publicada inesperada: {function}')
        conn.exec_driver_sql(definition.replace(anchor,replacement))

    extend('ddn_iberbag_adjustment_guard()', """   JOIN iberbag_loading_events e ON e.context_id=c.context_id AND e.order_id=c.order_id AND e.kind='confirmed'
""", '')
    extend('ddn_iberbag_compensation_complete()', """IF NEW.context_id<>1 OR NOT EXISTS (
   SELECT 1 FROM iberbag_loading_events WHERE context_id=1 AND order_id=NEW.order_id AND kind='confirmed'
 ) THEN""", 'IF NEW.context_id<>1 THEN')


def downgrade():
    raise RuntimeError('Restaurar backup reconciliado antes de remover as guardas comerciais.')
