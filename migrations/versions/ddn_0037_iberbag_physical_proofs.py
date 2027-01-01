"""Separate rack vacancy evidence from the commercial disposition of shortages."""
from pathlib import Path

from alembic import op
import sqlalchemy as sa

revision = 'ddn_0037'
down_revision = 'ddn_0036'
branch_labels = None
depends_on = None


def upgrade():
    conn=op.get_bind()
    if conn.dialect.name!='postgresql':
        return
    conn.exec_driver_sql('SELECT pg_advisory_xact_lock(72834001)')
    if conn.scalar(sa.text('''SELECT EXISTS (
        SELECT 1 FROM physical_location_events e JOIN iberbag_dispatch_moves m ON m.context_id=e.context_id AND m.id=e.ref_id
        WHERE e.context_id=1 AND e.kind='revision_release' AND m.kind='missing')''')):
        raise ValueError('Estante libertada por decisão comercial em ddn_0036. Exige reconciliação física antes da atualização.')
    op.drop_constraint('iberbag_dispatch_move_valid','iberbag_dispatch_moves',type_='check')
    op.create_check_constraint('iberbag_dispatch_move_valid','iberbag_dispatch_moves',
        "context_id=1 AND quantity>0 AND kind IN ('add','return','missing','collect','report','verify','vacate')")
    schema=conn.dialect.identifier_preparer.quote(conn.scalar(sa.text('SELECT current_schema()')))
    sql=Path(__file__).with_suffix('.sql').read_text(encoding='utf-8')
    conn.exec_driver_sql(sql.replace('__SCHEMA__',schema))

    def extend(function, replacements):
        body=conn.scalar(sa.text('SELECT pg_get_functiondef(to_regprocedure(:name))'),{'name':function})
        for old,new in replacements:
            if body.count(old)!=1:
                raise RuntimeError(f'Guarda publicada inesperada: {function}, cláusula {old.splitlines()[0]}')
            body=body.replace(old,new)
        conn.exec_driver_sql(body)

    extend('ddn_iberbag_revision_header_guard()',[
        ("'cancel','reopen','verify'","'cancel','reopen','verify','vacate'"),
        ("'collect','report','verify')","'collect','report','verify','vacate')"),
        ("NEW.kind<>'reopen' AND before_stage", "NEW.kind NOT IN ('reopen','vacate') AND before_stage"),
        ("NEW.kind IN ('loaded','partial') AND (NEW.command", "NEW.kind IN ('loaded','partial','vacate') AND (NEW.command"),
    ])
    extend('ddn_iberbag_revision_move_guard()',[
        ("(r.kind NOT IN ('report','collect','revise','partial','cancel','verify'))",
         "(r.kind='vacate')<>(NEW.kind='vacate') OR (r.kind NOT IN ('report','collect','revise','partial','cancel','verify','vacate'))"),
        ('''AND NOT EXISTS (
         SELECT 1 FROM stock_incidents i JOIN dispatch_picks p ON p.context_id=i.context_id AND p.id=i.pick_id
           JOIN dispatch_lines dl ON dl.context_id=p.context_id AND dl.id=p.line_id
           JOIN iberbag_loading_events e ON e.context_id=dl.context_id AND e.order_id=dl.order_id AND e.kind='confirmed'
          WHERE i.context_id=1 AND i.status='open' AND p.stock_id=v.id)''',
         'AND ddn_iberbag_dispatch_stock_clear(v.id)'),
        (' SELECT * INTO g FROM ddn_iberbag_revision_groups', ''' IF NEW.kind='vacate' THEN
   IF NEW.collected OR NEW.observed_location<>NEW.location OR length(btrim(NEW.evidence)) NOT BETWEEN 1 AND 2000
      OR NOT EXISTS (SELECT 1 FROM ddn_iberbag_rack_vacancies(r.order_id) v WHERE
        (v.group_key,v.line_id,v.stock_id,v.quantity,v.lot,v.load,v.location)=
        (NEW.group_key,NEW.line_id,NEW.stock_id,NEW.quantity,NEW.lot,NEW.load,NEW.location))
      OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(r.command::jsonb->'moves') c
           WHERE c->>'group'=NEW.group_key AND c->>'kind'='vacate' AND c->>'location'=NEW.location
             AND c->>'quantity'=NEW.quantity::text AND c->>'evidence'=NEW.evidence) THEN
     RAISE EXCEPTION 'Rack release requires a separate current vacancy proof' USING ERRCODE='23514'; END IF;
   RETURN NEW;
 END IF;
 SELECT * INTO g FROM ddn_iberbag_revision_groups'''),
        ("(NEW.collected OR NEW.outcome<>'')",
         """(NEW.outcome<>'' OR (NEW.collected AND (r.stage<>'reopened'
           OR (r.command::jsonb->>'physical') IS DISTINCT FROM 'true'
           OR NOT (EXISTS (SELECT 1 FROM iberbag_dispatch_moves origin WHERE origin.id=NEW.report_id
                       AND origin.kind='report' AND origin.collected)
                   OR EXISTS (SELECT 1 FROM stock_incidents i JOIN iberbag_loading_events e
                       ON e.context_id=i.context_id AND e.id=r.legacy_version
                       WHERE i.context_id=1 AND i.id=NEW.incident_id AND e.kind='reopened' AND i.created_at>=e.created_at)))))"""),
        ('OR NEW.observed_location<>NEW.location OR (NEW.incident_id IS NULL)',
         "OR NEW.observed_location<>(CASE WHEN NEW.collected THEN 'Chão' ELSE NEW.location END) OR (NEW.incident_id IS NULL)"),
    ])
    extend('ddn_iberbag_revision_move_effect()',[
        ("NEW.kind IN ('collect','missing')", "NEW.kind IN ('collect','vacate')"),
        (" ELSE\n   INSERT INTO location_clocks", " ELSE\n   IF NEW.kind IN ('verify','missing') AND NEW.collected THEN local_code:='Chão'; END IF;\n   INSERT INTO location_clocks"),
    ])
    extend('ddn_shared_event()',[
        ("m.kind IN ('collect','missing') AND NOT m.collected", "m.kind IN ('collect','vacate') AND NOT m.collected"),
        ('  n:=h; n.version:=h.version+1;', '''  n:=h; n.version:=h.version+1;
  IF NEW.kind IN ('inventory_hold','dispatch_release') AND h.state='awaiting_collection' AND h.context_id=1
      AND (NOT ddn_iberbag_dispatch_stock_clear(h.stock_id,false) OR EXISTS (
        SELECT 1 FROM ddn_iberbag_rack_vacancies(CASE WHEN h.source_kind='dispatch' THEN h.source_id
           ELSE (SELECT revision_row.order_id FROM iberbag_dispatch_moves m
                 JOIN iberbag_dispatch_revisions revision_row ON revision_row.id=m.revision_id
                 WHERE m.id=h.source_id AND m.kind='add') END) v WHERE v.location=p.label)) THEN
    RAISE EXCEPTION 'Rack requires its specific dispatch physical proof' USING ERRCODE='23514';
  END IF;'''),
    ])
    extend('ddn_iberbag_revision_complete()',[
        ("NEW.kind IN ('revise','partial','collect','report','verify')","NEW.kind IN ('revise','partial','collect','report','verify','vacate')"),
        ("NEW.kind IN ('collect','report','verify')","NEW.kind IN ('collect','report','verify','vacate')"),
    ])


def downgrade():
    raise RuntimeError('Restaurar backup reconciliado antes de remover as guardas de prova física.')
