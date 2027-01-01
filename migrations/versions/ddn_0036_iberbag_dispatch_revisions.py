"""Append-only revisions of confirmed Iberbag dispatches and physical evidence."""
from pathlib import Path

from alembic import op
import sqlalchemy as sa

revision = 'ddn_0036'
down_revision = 'ddn_0035'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('iberbag_dispatch_revisions',
        sa.Column('id',sa.Integer,primary_key=True),
        sa.Column('context_id',sa.Integer,sa.ForeignKey('storage_contexts.id'),nullable=False,server_default='1'),
        sa.Column('order_id',sa.Integer,sa.ForeignKey('dispatch_orders.id'),nullable=False),
        sa.Column('previous_id',sa.Integer,nullable=False),
        sa.Column('legacy_version',sa.Integer,nullable=False),
        sa.Column('kind',sa.String(12),nullable=False),
        sa.Column('stage',sa.String(12),nullable=False),
        sa.Column('number',sa.Integer),
        sa.Column('request_key',sa.String(64),nullable=False,unique=True),
        sa.Column('digest',sa.String(64),nullable=False),
        sa.Column('command',sa.Text,nullable=False),
        sa.Column('actor_id',sa.Integer,sa.ForeignKey('users.id'),nullable=False),
        sa.Column('reason',sa.Text,nullable=False),sa.Column('created_at',sa.DateTime,nullable=False),
        sa.Column('pdf',sa.LargeBinary),sa.Column('sha256',sa.String(64)),
        sa.UniqueConstraint('order_id','previous_id'),sa.UniqueConstraint('order_id','number'))
    op.create_index('ix_iberbag_dispatch_revision_order','iberbag_dispatch_revisions',['order_id','id'])
    op.create_table('iberbag_dispatch_moves',
        sa.Column('id',sa.Integer,primary_key=True),
        sa.Column('context_id',sa.Integer,sa.ForeignKey('storage_contexts.id'),nullable=False,server_default='1'),
        sa.Column('revision_id',sa.Integer,sa.ForeignKey('iberbag_dispatch_revisions.id'),nullable=False),
        sa.Column('kind',sa.String(12),nullable=False),sa.Column('group_key',sa.String(32),nullable=False),
        sa.Column('line_id',sa.Integer,sa.ForeignKey('dispatch_lines.id'),nullable=False),
        sa.Column('stock_id',sa.Integer,sa.ForeignKey('stock.id'),nullable=False),
        sa.Column('quantity',sa.Integer,nullable=False),sa.Column('lot',sa.String(120),nullable=False),
        sa.Column('load',sa.String(120),nullable=False),sa.Column('location',sa.String(120),nullable=False),
        sa.Column('credit_stock_id',sa.Integer,sa.ForeignKey('stock.id')),
        sa.Column('observed_location',sa.String(120),nullable=False),sa.Column('collected',sa.Boolean,nullable=False),
        sa.Column('evidence',sa.Text,nullable=False),sa.Column('outcome',sa.String(12),nullable=False),
        sa.Column('pending_lot',sa.String(120)),
        sa.Column('incident_id',sa.Integer,sa.ForeignKey('stock_incidents.id')),sa.Column('report_id',sa.Integer),
        sa.CheckConstraint("context_id=1 AND quantity>0 AND kind IN ('add','return','missing','collect','report','verify')",
                           name='iberbag_dispatch_move_valid'))
    op.create_index('ix_iberbag_dispatch_move_revision','iberbag_dispatch_moves',['revision_id','id'])
    conn=op.get_bind()
    if conn.dialect.name!='postgresql':
        op.add_column('customer_pending',sa.Column('revision_move_id',sa.Integer))
        return
    op.add_column('customer_pending',sa.Column('revision_move_id',sa.Integer,sa.ForeignKey('iberbag_dispatch_moves.id')))
    op.create_index('uq_customer_pending_original','customer_pending',['line_id'],unique=True,
                    postgresql_where=sa.text('revision_move_id IS NULL'))
    op.create_index('uq_customer_pending_revision','customer_pending',['revision_move_id'],unique=True,
                    postgresql_where=sa.text('revision_move_id IS NOT NULL'))
    uniques=sa.inspect(conn).get_unique_constraints('customer_pending')
    original=next(item['name'] for item in uniques if item['column_names']==['line_id'] or item['column_names']==['context_id','line_id'])
    op.drop_constraint(original,'customer_pending',type_='unique')
    schema=conn.dialect.identifier_preparer.quote(conn.scalar(sa.text('SELECT current_schema()')))
    sql=Path(__file__).with_suffix('.sql').read_text(encoding='utf-8').replace('__SCHEMA__',schema)
    definitions, rack=sql.split('-- RACK BRANCH\n')
    conn.exec_driver_sql(definitions)

    def extend(function, anchor, replacement):
        definition=conn.scalar(sa.text('SELECT pg_get_functiondef(to_regprocedure(:name))'),{'name':function})
        if definition.count(anchor)!=1:
            raise RuntimeError(f'Guarda publicada inesperada: {function}')
        conn.exec_driver_sql(definition.replace(anchor,replacement))

    anchor="  ELSIF NEW.kind IN('inventory_hold','inventory_commit') THEN"
    extend('ddn_shared_event()',anchor,rack+anchor)
    anchor='  IF NEW.quantidade>0 AND (h.context_id IS DISTINCT FROM NEW.context_id'
    extend('ddn_shared_stock_guard()',anchor,'''  IF NEW.quantidade=1 AND NEW.context_id=1 AND EXISTS (
    SELECT 1 FROM iberbag_dispatch_moves m JOIN iberbag_dispatch_revisions r ON r.id=m.revision_id
    JOIN dispatch_lines l ON l.context_id=r.context_id AND l.id=m.line_id
    WHERE m.context_id=1 AND m.kind='return' AND m.credit_stock_id=NEW.id AND m.observed_location=p.label
      AND (l.artigo,m.lot,m.load,l.stacked)=(NEW.artigo,NEW.lote,NEW.carga,NEW.stacked)
      AND m.xmin=pg_current_xact_id()::xid
  ) THEN RETURN NEW; END IF;
'''+anchor)
    anchor="   IF actor_role NOT IN ('admin','operador') OR NOT EXISTS ("
    extend('ddn_iberbag_dispatch_book()',anchor,"   IF EXISTS (SELECT 1 FROM iberbag_dispatch_revisions WHERE order_id=parent_id) OR actor_role NOT IN ('admin','operador') OR NOT EXISTS (")
    anchor=" SELECT kind INTO previous FROM iberbag_loading_events"
    extend('ddn_iberbag_dispatch_book()',anchor,""" IF EXISTS (SELECT 1 FROM iberbag_dispatch_revisions WHERE order_id=NEW.order_id) THEN
   RAISE EXCEPTION 'Loading requires the current revised dispatch' USING ERRCODE='23514'; END IF;
"""+anchor)
    anchor=' SELECT kind INTO stage FROM iberbag_loading_events'
    extend('ddn_iberbag_new_incident()',anchor,""" IF EXISTS (SELECT 1 FROM iberbag_dispatch_revisions WHERE order_id=preparation) THEN
   RAISE EXCEPTION 'Dispatch incident requires the current revised group' USING ERRCODE='23514'; END IF;
"""+anchor)
    anchor=" IF compensated IS NULL OR ("
    extend('ddn_iberbag_adjustment_guard()',anchor," IF compensated IS NULL OR EXISTS (SELECT 1 FROM iberbag_dispatch_revisions WHERE order_id=compensated) OR (")
    anchor='SELECT p.quantidade, d.artigo, d.lote INTO original, pending_article, pending_lot'
    extend('wms_allocation_consistency()',anchor,
           '''SELECT p.quantidade, d.artigo, coalesce(
                  (SELECT m.pending_lot FROM iberbag_dispatch_moves m
                    WHERE m.context_id=p.context_id AND m.id=p.revision_move_id), d.lote)
             INTO original, pending_article, pending_lot''')
    anchor="AND (dl.lote='' OR dl.lote=l.lote)"
    lot="coalesce((SELECT m.pending_lot FROM iberbag_dispatch_moves m WHERE m.context_id=p.context_id AND m.id=p.revision_move_id), dl.lote)"
    extend('ddn_iberbag_allocation_guard()',anchor,f"AND ({lot}='' OR {lot}=l.lote)")
    anchor=' ) OR EXISTS (\n   SELECT 1 FROM pending_allocations a'
    extend('ddn_iberbag_committed(text,text,text,boolean,integer)',anchor,""" ) OR EXISTS (
   SELECT 1 FROM iberbag_dispatch_moves m JOIN iberbag_dispatch_revisions r ON r.id=m.revision_id
   JOIN dispatch_lines l ON l.context_id=r.context_id AND l.id=m.line_id
   WHERE m.context_id=1 AND m.kind='add' AND (l.artigo,m.lot,m.load,l.stacked)=(article,lot,load_code,paired)
"""+anchor)
    fn=conn.scalar(sa.text("SELECT pg_get_functiondef('wms_pending_consistency()'::regprocedure)"))
    anchor='BEGIN'
    if fn.count(anchor)!=1:
        raise RuntimeError('Guarda publicada de pendentes inesperada.')
    conn.exec_driver_sql(fn.replace(anchor,anchor+'''
                IF NEW.revision_move_id IS NOT NULL THEN
                  IF NOT EXISTS (
                    SELECT 1 FROM iberbag_dispatch_moves m WHERE m.id=NEW.revision_move_id AND m.context_id=NEW.context_id
                    AND m.kind='missing' AND m.outcome='pending' AND (m.line_id,m.quantity)=(NEW.line_id,NEW.quantidade)
                  ) THEN RAISE EXCEPTION 'Revised pending must match its physical shortage' USING ERRCODE='23514'; END IF;
                  RETURN NEW;
                END IF;
'''))


def downgrade():
    raise RuntimeError('Restaurar backup reconciliado antes de remover o histórico de revisões.')
