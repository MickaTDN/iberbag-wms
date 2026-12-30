"""Append-only effective Iberbag receipt corrections and document revisions."""
from importlib import import_module
from pathlib import Path

from alembic import op
from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKeyConstraint, Integer, LargeBinary, String, Text, UniqueConstraint, text

revision = 'ddn_0028'
down_revision = 'ddn_0027'
branch_labels = None
depends_on = None


def upgrade():
    table = import_module('migrations.versions.ddn_0008_valmet_shipping').table
    table('receipt_corrections', [
        Column('receipt_id', Integer, nullable=False), Column('line_id', Integer, nullable=False),
        Column('target_line_id', Integer), Column('target_created', Boolean, nullable=False, server_default=text('false')),
        Column('stock_id', Integer), Column('revision', Integer), Column('putaway_cutoff', Integer, nullable=False),
        Column('request_key', String(32), nullable=False), Column('digest', String(64), nullable=False),
        Column('kind', String(16), nullable=False), Column('quantity', Integer, nullable=False),
        Column('article', String(120)), Column('lot', String(120)), Column('reason', Text, nullable=False),
        Column('evidence', Text, nullable=False), Column('details', Text, nullable=False),
        Column('actor_id', Integer, nullable=False), Column('created_at', DateTime, nullable=False),
    ], refs=[('receipt_id','receipts'),('line_id','receipt_lines'),('target_line_id','receipt_lines'),('stock_id','stock')],
        constraints=[ForeignKeyConstraint(['actor_id'], ['users.id']), UniqueConstraint('context_id','request_key'),
                     UniqueConstraint('context_id','receipt_id','revision'),
                     CheckConstraint("quantity > 0 AND kind IN ('identity','increase','decrease','occurrence') AND "
                                     "((kind='occurrence' AND revision IS NULL) OR (kind<>'occurrence' AND revision IS NOT NULL AND revision > 0))",
                                     name='receipt_correction_valid')])
    table('receipt_correction_documents', [
        Column('correction_id', Integer, nullable=False), Column('pdf', LargeBinary, nullable=False),
        Column('sha256', String(64), nullable=False),
    ], refs=[('correction_id','receipt_corrections')], constraints=[UniqueConstraint('context_id','correction_id')])
    op.create_index('ix_receipt_corrections_receipt_id','receipt_corrections',['receipt_id'])
    op.create_index('ix_receipt_corrections_line_id','receipt_corrections',['line_id'])
    op.create_index('ix_receipt_corrections_target_line_id','receipt_corrections',['target_line_id'])
    conn = op.get_bind()
    if conn.dialect.name != 'postgresql':
        return
    op.drop_constraint('receipt_line_group_unique','receipt_lines',type_='unique')
    op.create_unique_constraint('receipt_line_group_type_unique','receipt_lines',
                                ['context_id','receipt_id','artigo','lote','received_stacked'])
    op.create_index('uq_receipt_line_other_contexts','receipt_lines',['context_id','receipt_id','artigo','lote'],
                    unique=True,postgresql_where=text('context_id<>1'))
    schema = conn.dialect.identifier_preparer.quote(conn.scalar(text('SELECT current_schema()')))
    sql = Path(__file__).with_suffix('.sql').read_text(encoding='utf-8')
    op.execute(sql.replace('__SCHEMA__', schema))

    def extend(name, anchor, replacement):
        definition = conn.scalar(text('SELECT pg_get_functiondef(to_regprocedure(:name))'), {'name': name+'()'})
        if definition.count(anchor) != 1:
            raise RuntimeError(f'Guarda existente inesperada: {name}')
        op.execute(definition.replace(anchor, replacement))

    extend('wms_immutable_receipt_line', "IF TG_OP <> 'DELETE' THEN", """IF TG_OP='INSERT' AND NEW.context_id=1
                   AND pg_trigger_depth()=2 AND current_user=pg_get_userbyid(
                       (SELECT relowner FROM pg_class WHERE oid=TG_RELID)) THEN RETURN NEW; END IF;
                IF TG_OP <> 'DELETE' THEN""")
    extend('ddn_shared_event', "  ELSIF NEW.kind IN('putaway_hold','putaway_commit','putaway_cancel') THEN",
           Path(__file__).with_name('ddn_0028_receipt_correction_physical.sql').read_text(encoding='utf-8')
           + "\n  ELSIF NEW.kind IN('putaway_hold','putaway_commit','putaway_cancel') THEN")
    anchor = "IF h.state='pending_inventory' AND NOT EXISTS("
    extend('ddn_shared_stock_guard', anchor, """IF h.state='pending_inventory' AND h.source_kind='receipt_correction' AND NOT EXISTS (
      SELECT 1 FROM receipt_corrections c JOIN receipt_lines l ON l.id=c.target_line_id AND l.context_id=c.context_id
      JOIN receipts r ON r.id=c.receipt_id AND r.context_id=c.context_id
      WHERE c.id=h.source_id AND c.context_id=NEW.context_id AND c.kind='identity' AND c.stock_id=h.stock_id
        AND l.artigo=NEW.artigo AND l.lote=NEW.lote AND r.code=NEW.carga AND NEW.quantidade=1
    ) THEN RAISE EXCEPTION 'Receipt correction stock mismatch' USING ERRCODE='23514'; END IF;
    IF h.state='pending_inventory' AND h.source_kind IS DISTINCT FROM 'receipt_correction' AND NOT EXISTS(""")
    extend('wms_allocation_consistency', '            IF original IS NULL OR incoming IS NULL',
           """            incoming := incoming + ddn_receipt_pending_delta(NEW.context_id, NEW.receipt_line_id);
            IF original IS NULL OR incoming IS NULL""")


def downgrade():
    raise RuntimeError('Restaurar backup reconciliado antes de remover revisões de entrada.')
