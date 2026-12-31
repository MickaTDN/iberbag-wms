"""Preserve commercial commitments and require complete physical releases."""
from pathlib import Path

from alembic import op
from sqlalchemy import text

revision = 'ddn_0032'
down_revision = 'ddn_0031'
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    if conn.dialect.name != 'postgresql':
        return
    schema = conn.dialect.identifier_preparer.quote(conn.scalar(text('SELECT current_schema()')))
    conn.exec_driver_sql(Path(__file__).with_suffix('.sql').read_text(encoding='utf-8').replace('__SCHEMA__', schema))

    anchor = """NOT EXISTS (
     SELECT 1 FROM dispatch_orders o JOIN storage_contexts c ON c.id=o.context_id
     WHERE c.client_id=1 AND o.id<>NEW.order_id AND o.reference=code
   ) AND NOT EXISTS (SELECT 1 FROM iberbag_dispatch_numbers WHERE context_id=1 AND reference=code)"""
    definition = conn.scalar(text("SELECT pg_get_functiondef('ddn_iberbag_number()'::regprocedure)"))
    if definition.count(anchor) != 1:
        raise RuntimeError('Guarda publicada da sequência de saídas inesperada.')
    conn.exec_driver_sql(definition.replace(anchor, 'NOT ddn_iberbag_number_taken(code)'))


def downgrade():
    raise RuntimeError('Restaurar backup reconciliado antes de remover as guardas de estabilização.')
