"""Immutable registration of individual Iberbag container pallets."""
from importlib import import_module
from pathlib import Path

from alembic import op
from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKeyConstraint, Integer, String, Text, UniqueConstraint, text

revision = 'ddn_0026_iberbag_containers'
down_revision = 'ddn_0025'
branch_labels = None
depends_on = None


def upgrade():
    table = import_module('migrations.versions.ddn_0008_valmet_shipping').table
    receipts = 'iberbag_container_receipts'
    pallets = 'iberbag_container_pallets'
    table(receipts, [
        Column('reference', String(120), nullable=False),
        Column('reference_key', String(240), nullable=False),
        Column('request_key', String(32), nullable=False),
        Column('digest', String(64), nullable=False),
        Column('total', Integer(), nullable=False),
        Column('created_by', Integer(), nullable=False),
        Column('created_at', DateTime(), nullable=False),
    ], constraints=[
        ForeignKeyConstraint(['created_by'], ['users.id']),
        UniqueConstraint('context_id', 'reference_key'),
        UniqueConstraint('context_id', 'request_key'),
        CheckConstraint('total BETWEEN 1 AND 1000', name='container_receipt_count'),
    ])
    table(pallets, [
        Column('receipt_id', Integer(), nullable=False),
        Column('ordinal', Integer(), nullable=False),
        Column('kind', String(12), nullable=False),
        Column('components', Text(), nullable=False),
    ], refs=[('receipt_id', receipts)], constraints=[
        UniqueConstraint('context_id', 'receipt_id', 'ordinal'),
        CheckConstraint("ordinal > 0 AND kind IN ('completa','incompleta','mista')", name='container_pallet_kind'),
    ])
    movements = 'iberbag_container_movements'
    table(movements, [
        Column('pallet_id', Integer(), nullable=False),
        Column('request_key', String(32), nullable=False),
        Column('kind', String(20), nullable=False),
        Column('local', String(120), nullable=True),
        Column('reason', Text(), nullable=False),
        Column('actor_id', Integer(), nullable=False),
        Column('created_at', DateTime(), nullable=False),
    ], refs=[('pallet_id', pallets)], constraints=[
        ForeignKeyConstraint(['actor_id'], ['users.id']),
        UniqueConstraint('context_id', 'request_key'),
        CheckConstraint("kind IN ('place','reserve','release','ship','count_seen','count_missing')", name='container_movement_kind'),
    ])
    op.create_index('ix_container_movement_pallet', movements, ['context_id', 'pallet_id', 'id'])
    connection = op.get_bind()
    if connection.dialect.name != 'postgresql':
        return
    schema = connection.dialect.identifier_preparer.quote(connection.scalar(text('SELECT current_schema()')))
    op.execute(f"""
        CREATE FUNCTION ddn_container_intake() RETURNS trigger
          LANGUAGE plpgsql SET search_path TO pg_catalog, {schema}, pg_temp AS $$
        DECLARE unit_count integer;
        BEGIN
          IF TG_RELID='iberbag_container_receipts'::regclass THEN
            IF NOT EXISTS(SELECT 1 FROM storage_contexts c JOIN users u ON u.id=NEW.created_by
                          WHERE c.id=NEW.context_id AND c.client_id=1 AND c.warehouse_id=1 AND c.active AND u.active)
            OR NEW.digest !~ '^[0-9a-f]{{64}}$' OR btrim(NEW.reference)='' THEN
              RAISE EXCEPTION 'Container registration requires the Iberbag Ovar context' USING ERRCODE='23514';
            END IF;
          ELSE
            SELECT total INTO unit_count FROM iberbag_container_receipts WHERE id=NEW.receipt_id AND context_id=NEW.context_id;
            IF unit_count IS NULL OR NEW.ordinal > unit_count
              OR jsonb_typeof(NEW.components::jsonb) <> 'array'
              OR (NEW.kind='mista' AND jsonb_array_length(NEW.components::jsonb)<2)
              OR (NEW.kind<>'mista' AND jsonb_array_length(NEW.components::jsonb)<>1)
              OR EXISTS(SELECT 1 FROM jsonb_array_elements(NEW.components::jsonb) x
                        WHERE coalesce(length(btrim(x->>'measure')),0) NOT BETWEEN 1 AND 120
                           OR (NEW.kind<>'mista' AND x->>'boxes' IS NOT NULL)
                           OR (NEW.kind='mista' AND coalesce(x->>'boxes','') !~ '^[1-9][0-9]{{0,9}}$'))
              OR (SELECT count(DISTINCT lower(x->>'measure')) FROM jsonb_array_elements(NEW.components::jsonb) x)
                   <> jsonb_array_length(NEW.components::jsonb)
            THEN RAISE EXCEPTION 'Invalid container pallet composition' USING ERRCODE='23514';
            END IF;
          END IF;
          RETURN NEW;
        END $$;

        CREATE FUNCTION ddn_container_complete() RETURNS trigger
          LANGUAGE plpgsql SET search_path TO pg_catalog, {schema}, pg_temp AS $$
        BEGIN
          IF NEW.total<>(SELECT count(*) FROM iberbag_container_pallets
                         WHERE receipt_id=NEW.id AND context_id=NEW.context_id) THEN
            RAISE EXCEPTION 'Incomplete container record' USING ERRCODE='23514';
          END IF;
          RETURN NEW;
        END $$;

        REVOKE ALL ON FUNCTION ddn_container_intake(), ddn_container_complete() FROM PUBLIC;
        CREATE CONSTRAINT TRIGGER ddn_container_complete AFTER INSERT ON iberbag_container_receipts
          DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_container_complete();
    """)
    for table_name in (receipts, pallets):
        op.execute(f"CREATE TRIGGER container_intake BEFORE INSERT ON {table_name} FOR EACH ROW EXECUTE FUNCTION ddn_container_intake()")
        op.execute(f"CREATE TRIGGER container_immutable BEFORE UPDATE OR DELETE ON {table_name} FOR EACH ROW EXECUTE FUNCTION wms_append_only()")
        op.execute(f"CREATE TRIGGER container_no_truncate BEFORE TRUNCATE ON {table_name} FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only()")

    op.execute(Path(__file__).with_suffix('.sql').read_text(encoding='utf-8'))
    for fn in ('ddn_container_move', 'ddn_container_physical'):
        op.execute(f'ALTER FUNCTION {fn}() SET search_path TO pg_catalog, {schema}, pg_temp')
        op.execute(f'REVOKE ALL ON FUNCTION {fn}() FROM PUBLIC')
    op.execute(f"CREATE TRIGGER container_movement_immutable BEFORE UPDATE OR DELETE ON {movements} FOR EACH ROW EXECUTE FUNCTION wms_append_only()")
    op.execute(f"CREATE TRIGGER container_movement_no_truncate BEFORE TRUNCATE ON {movements} FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only()")
    event = connection.scalar(text("SELECT pg_get_functiondef('ddn_shared_event()'::regprocedure)"))
    anchor = "  ELSIF NEW.kind IN('putaway_hold','putaway_commit','putaway_cancel') THEN"
    if event.count(anchor)!=1:
        raise RuntimeError('Motor físico comum inesperado.')
    addition = Path(__file__).with_name('ddn_0026_container_shared_branch.sql').read_text(encoding='utf-8')
    op.execute(event.replace(anchor, addition+'\n'+anchor))
    guard = connection.scalar(text("SELECT pg_get_functiondef('ddn_shared_stock_guard()'::regprocedure)"))
    anchor = "  IF NEW.quantidade>0 THEN"
    if guard.count(anchor)!=1:
        raise RuntimeError('Guarda de stock partilhado inesperada.')
    op.execute(guard.replace(anchor, """  IF NEW.quantidade>0 AND h.source_kind='iberbag_container' THEN
      RAISE EXCEPTION 'Container pallet already occupies this rack' USING ERRCODE='23514';
  END IF;
"""+anchor))



def downgrade():
    raise RuntimeError('Restaurar backup reconciliado antes de remover um livro de contentores.')
