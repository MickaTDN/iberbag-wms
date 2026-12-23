"""Allow a separate opening register to hold physical Cosmopak pallets."""
from alembic import op
from sqlalchemy import Column, Integer, String, text

revision = 'ddn_0026_cosmo_opening'
down_revision = 'ddn_0025'
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    op.add_column('cosmo_operations', Column('resolved_lot', String(120)))
    if connection.dialect.name != 'postgresql':
        return
    op.drop_constraint('cosmo_operation_valid', 'cosmo_operations', type_='check')
    op.create_check_constraint('cosmo_operation_valid', 'cosmo_operations',
                               "kind IN ('place','missing','decide','approve','identify')")
    op.alter_column('cosmo_pallets', 'boxes', existing_type=Integer(), nullable=True)
    op.execute("""CREATE UNIQUE INDEX uq_cosmo_opening_context ON cosmo_receptions(context_id)
                  WHERE (report::jsonb->>'sheet')='STOCK'""")

    def extend(function, replacements):
        definition = connection.scalar(text("SELECT pg_get_functiondef(to_regprocedure(:name))"), {'name': function + '()'})
        for old, new in replacements:
            if definition.count(old) != 1:
                raise RuntimeError(f'Guarda publicada inesperada: {function}')
            definition = definition.replace(old, new)
        op.execute(definition)

    extend('ddn_cosmo_guard', [
        ("NEW.report::jsonb->>'sheet'<>'Camião DDN'",
         "coalesce(NEW.report::jsonb->>'sheet','') NOT IN ('Camião DDN','STOCK')"),
        ("jsonb_array_length(r.report::jsonb->'issues')<>0 OR j IS NULL",
         """(coalesce(r.report::jsonb->>'sheet','')<>'STOCK' AND (
                jsonb_array_length(r.report::jsonb->'issues')<>0 OR NEW.boxes IS NULL))
                OR (r.report::jsonb->>'sheet'='STOCK' AND (
                   nullif(btrim(NEW.article),'') IS NULL OR (NEW.incomplete AND NEW.boxes IS NULL)))
                OR j IS NULL"""),
    ])
    extend('ddn_cosmo_complete', [
        ("IF jsonb_array_length(r.report::jsonb->'issues')=0 AND",
         "IF (r.report::jsonb->>'sheet'='STOCK' OR jsonb_array_length(r.report::jsonb->'issues')=0) AND"),
    ])
    # Opening stock has no fictional receipt, delivery date or transport guide.
    extend('ddn_cosmo_review', [
        ("j:=NEW.payload::jsonb;",
         """j:=NEW.payload::jsonb;
  IF r.report::jsonb->>'sheet'='STOCK' THEN
   RAISE EXCEPTION 'Opening stock is not a reception' USING ERRCODE='23514';
  END IF;"""),
    ])
    extend('ddn_cosmo_operation', [
        ("expected jsonb;", "expected jsonb; source_location text;"),
        ("n:=b;n.version:=b.version+1;NEW.before_state:=to_jsonb(b)::text;",
         """IF r.report::jsonb->>'sheet'='STOCK' THEN
  SELECT x->>'source_location' INTO source_location
  FROM jsonb_array_elements(r.report::jsonb->'units') x
  WHERE (x->>'row')::integer=a.source_row AND (x->>'ordinal')::integer=a.ordinal;
  IF u.role<>'admin' OR NEW.kind NOT IN ('place','approve','identify') OR
     (NEW.kind='place' AND (source_location IS NULL OR NEW.local IS NULL
      OR (length(source_location)=2 AND left(upper(NEW.local),2)<>upper(source_location))
      OR (length(source_location)=4 AND upper(NEW.local)<>upper(source_location))
      OR (NEW.actual_boxes IS NOT NULL AND coalesce(b.actual_boxes,a.boxes) IS NOT NULL
          AND NEW.actual_boxes<>coalesce(b.actual_boxes,a.boxes)))) THEN
   RAISE EXCEPTION 'Opening stock requires administrative evidence and the reported rack floor' USING ERRCODE='23514';
  END IF;
 ELSIF NEW.kind='identify' OR NEW.resolved_lot IS NOT NULL THEN
  RAISE EXCEPTION 'Opening identification is exclusive to the opening register' USING ERRCODE='23514';
 END IF;
 n:=b;n.version:=b.version+1;NEW.before_state:=to_jsonb(b)::text;"""),
        ("n.decision:=CASE WHEN n.actual_boxes=a.boxes AND NEW.decision IS NULL THEN 'accept' ELSE 'unresolved' END;",
         """n.decision:=CASE WHEN (n.actual_boxes=a.boxes OR
           (r.report::jsonb->>'sheet'='STOCK' AND n.actual_boxes IS NOT NULL))
           AND NEW.decision IS NULL THEN 'accept' ELSE 'unresolved' END;"""),
        (" ELSIF NEW.kind='approve' THEN",
         """ ELSIF NEW.kind='identify' THEN
  IF a.lot<>'' OR coalesce(length(btrim(NEW.resolved_lot)),0) NOT BETWEEN 1 AND 120
     OR NEW.resolved_lot<>btrim(NEW.resolved_lot) THEN
   RAISE EXCEPTION 'An original document or checked label is required to identify the lot' USING ERRCODE='23514';
  END IF;
  UPDATE cosmo_pallets SET lot=NEW.resolved_lot WHERE id=a.id AND context_id=NEW.context_id;
 ELSIF NEW.kind='approve' AND r.report::jsonb->>'sheet'='STOCK' THEN
  IF b.status<>'placed' OR b.decision<>'accept' OR b.actual_boxes IS NULL OR a.lot='' OR NEW.receipt_id IS NOT NULL
     OR NOT EXISTS(SELECT 1 FROM stock s JOIN cargas c ON c.context_id=s.context_id AND c.codigo=s.carga
        WHERE s.id=NEW.stock_id AND s.context_id=NEW.context_id AND s.artigo=a.article AND s.lote=a.lot
        AND s.carga='ABERTURA-COSMOPAK-'||r.id AND s.local=b.local AND s.quantidade=1 AND NOT s.stacked
        AND c.entrada IS NULL AND c.funcionario IS NULL) THEN
    RAISE EXCEPTION 'Only individually reconciled opening pallets can enter available stock' USING ERRCODE='23514';
  END IF;
  n.status:='approved';n.stock_id:=NEW.stock_id;
 ELSIF NEW.kind='approve' THEN"""),
    ])

    extend('ddn_shared_stock_guard', [
        ("AND b.local=NEW.local AND b.status='placed' AND b.decision='accept' AND r.status='reviewed'",
         """AND b.local=NEW.local AND b.status='placed' AND b.decision='accept'
            AND (r.status='reviewed' OR (r.report::jsonb->>'sheet'='STOCK'
                 AND a.lot<>'' AND b.actual_boxes IS NOT NULL AND NEW.carga='ABERTURA-COSMOPAK-'||r.id))"""),
    ])
    # The common catalogue applies to racks. The existing logical PACKING
    # zone still requires an immutable movement and a fully matched balance.
    extend('ddn_common_catalogue_complete', [
        ("IF TG_TABLE_NAME='stock' THEN rack_label:=NEW.local; ELSE rack_label:=NEW.codigo; END IF;",
         """IF TG_TABLE_NAME='stock' THEN
                rack_label:=NEW.local;
                IF rack_label='Zona de preparação' AND EXISTS (
                    SELECT 1 FROM storage_contexts c JOIN physical_staging_areas a ON a.warehouse_id=c.warehouse_id
                    WHERE c.id=NEW.context_id AND c.client_id=3 AND c.warehouse_id=1 AND a.label=rack_label
                ) AND EXISTS (
                    SELECT 1 FROM cosmo_packing_moves m WHERE m.context_id=NEW.context_id
                    AND (m.after_state::jsonb->>'stock_id')::integer=NEW.id
                    AND m.after_state::jsonb->>'local'=rack_label
                ) AND (SELECT s.quantidade FROM stock s WHERE s.id=NEW.id AND s.context_id=NEW.context_id)=(
                    SELECT count(*) FROM cosmo_states s JOIN physical_staging_positions p
                      ON p.context_id=s.context_id AND p.unit_kind='cosmopak' AND p.unit_id=s.pallet_id
                    WHERE s.stock_id=NEW.id AND s.context_id=NEW.context_id AND s.local=rack_label
                      AND s.status='approved' AND p.phase IN ('staged','loading')
                ) THEN RETURN NULL; END IF;
            ELSE rack_label:=NEW.codigo; END IF;"""),
    ])
    extend('ddn_packing_reconcile', [
        ("IF r.status<>'approved' OR rec.id IS NULL OR rec.status<>'confirmed' OR",
         """IF r.report::jsonb->>'sheet'='STOCK' THEN
   IF (NEW.artigo,NEW.lote,NEW.carga,NEW.local,NEW.stacked) IS DISTINCT FROM
      (p.article,p.lot,'ABERTURA-COSMOPAK-'||r.id,b.local,false) OR p.lot='' OR b.actual_boxes IS NULL
      OR NOT EXISTS(SELECT 1 FROM cargas c WHERE c.context_id=NEW.context_id AND c.codigo=NEW.carga
                    AND c.entrada IS NULL AND c.funcionario IS NULL) THEN
     RAISE EXCEPTION 'Opening stock lineage differs' USING ERRCODE='23514';
   END IF;
  ELSIF r.status<>'approved' OR rec.id IS NULL OR rec.status<>'confirmed' OR"""),
    ])
    schema = connection.dialect.identifier_preparer.quote(connection.scalar(text('SELECT current_schema()')))
    op.execute(f"""
        CREATE FUNCTION ddn_cosmo_opening_lot() RETURNS trigger
          LANGUAGE plpgsql SET search_path TO pg_catalog, {schema}, pg_temp AS $$
        BEGIN
          IF TG_OP='UPDATE' AND pg_trigger_depth()>1
             AND current_user=pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid=TG_RELID))
             AND OLD.lot='' AND NEW.lot<>''
             AND (to_jsonb(OLD)-'lot')=(to_jsonb(NEW)-'lot')
             AND EXISTS (SELECT 1 FROM cosmo_receptions r WHERE r.id=OLD.reception_id
                         AND r.context_id=OLD.context_id AND r.report::jsonb->>'sheet'='STOCK') THEN
             RETURN NEW;
          END IF;
          RAISE EXCEPTION 'Cosmopak pallet source is immutable' USING ERRCODE='23514';
        END $$;
        REVOKE ALL ON FUNCTION ddn_cosmo_opening_lot() FROM PUBLIC;
        DROP TRIGGER cosmo_pallets_immutable ON cosmo_pallets;
        CREATE TRIGGER cosmo_pallets_immutable BEFORE UPDATE OR DELETE ON cosmo_pallets
          FOR EACH ROW EXECUTE FUNCTION ddn_cosmo_opening_lot();
    """)



def downgrade():
    raise RuntimeError('Restaurar backup reconciliado numa base separada.')
