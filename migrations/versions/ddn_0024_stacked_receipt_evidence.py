"""Allow typed incoming stacked pairs to settle matching commercial pendings."""
from alembic import op
from sqlalchemy import Boolean, Column, false, text

revision = 'ddn_0024'
down_revision = 'ddn_0023'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('receipt_lines', Column('received_stacked', Boolean, nullable=False, server_default=false()))
    connection = op.get_bind()
    if connection.dialect.name != 'postgresql':
        return
    schema = connection.dialect.identifier_preparer.quote(connection.scalar(text('SELECT current_schema()')))
    op.execute(f"""
        CREATE OR REPLACE FUNCTION ddn_pending_receipt_type() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO pg_catalog, {schema}, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM customer_pending p JOIN dispatch_lines l
                  ON l.id=p.line_id AND l.context_id=p.context_id
                JOIN receipt_lines r ON r.id=NEW.receipt_line_id AND r.context_id=p.context_id
                WHERE p.id=NEW.pending_id AND p.context_id=NEW.context_id
                  AND l.stacked=r.received_stacked
            ) THEN
                RAISE EXCEPTION 'Receipt and pending stock types must match' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$;

        CREATE FUNCTION ddn_received_pair_guard() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO pg_catalog, {schema}, pg_temp AS $$
        BEGIN
            IF TG_TABLE_NAME='receipt_lines' THEN
                IF NEW.received_stacked AND NOT EXISTS (
                    SELECT 1 FROM storage_contexts WHERE id=NEW.context_id AND client_id=1 AND warehouse_id=1
                ) THEN
                    RAISE EXCEPTION 'Stacked receipt only in Iberbag Ovar' USING ERRCODE='23514';
                END IF;
            ELSIF NOT NEW.stacked AND EXISTS (
                SELECT 1 FROM receipt_lines WHERE context_id=NEW.context_id
                  AND id=NEW.line_id AND received_stacked
            ) THEN
                RAISE EXCEPTION 'Received stacked pair cannot be put away as normal stock' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$;
        REVOKE ALL ON FUNCTION ddn_received_pair_guard() FROM PUBLIC;
        CREATE TRIGGER ddn_received_pair_guard BEFORE INSERT OR UPDATE ON receipt_lines
            FOR EACH ROW EXECUTE FUNCTION ddn_received_pair_guard();
        CREATE TRIGGER ddn_received_pair_guard BEFORE INSERT OR UPDATE ON putaways
            FOR EACH ROW EXECUTE FUNCTION ddn_received_pair_guard();

        CREATE FUNCTION ddn_common_catalogue_flag() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO pg_catalog, {schema}, pg_temp AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                IF OLD.key='iberbag_cosmopak_common_catalogue' THEN
                    RAISE EXCEPTION 'Common catalogue activation is permanent' USING ERRCODE='23514';
                END IF;
            END IF;
            IF TG_OP='DELETE' THEN RETURN OLD; END IF;
            IF NEW.key='iberbag_cosmopak_common_catalogue' AND (
                TG_OP<>'INSERT' OR NEW.value<>'1' OR NOT EXISTS (
                    SELECT 1 FROM storage_contexts WHERE id=NEW.context_id AND client_id=1 AND warehouse_id=1
                )
            ) THEN RAISE EXCEPTION 'Invalid common catalogue configuration' USING ERRCODE='23514'; END IF;
            RETURN NEW;
        END $$;
        REVOKE ALL ON FUNCTION ddn_common_catalogue_flag() FROM PUBLIC;
        CREATE TRIGGER ddn_common_catalogue_flag BEFORE INSERT OR UPDATE OR DELETE ON app_config
            FOR EACH ROW EXECUTE FUNCTION ddn_common_catalogue_flag();

        CREATE FUNCTION ddn_common_catalogue_complete() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO pg_catalog, {schema}, pg_temp AS $$
        DECLARE rack_label text;
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM app_config WHERE key='iberbag_cosmopak_common_catalogue' AND value='1') THEN
                RETURN NULL;
            END IF;
            IF TG_TABLE_NAME='app_config' THEN
                IF EXISTS (
                    SELECT 1 FROM locations l JOIN storage_contexts c ON c.id=l.context_id
                    WHERE c.warehouse_id=1 AND c.client_id IN (1,3)
                    AND lower(btrim(l.codigo)) NOT IN ('','chão','chao','(não indicado)')
                    AND NOT EXISTS (
                        SELECT 1 FROM physical_locations p JOIN physical_location_access a ON a.physical_id=p.id
                        WHERE p.warehouse_id=1 AND p.label=l.codigo AND a.context_id=l.context_id
                    )
                ) THEN RAISE EXCEPTION 'Common catalogue migration is incomplete' USING ERRCODE='23514'; END IF;
                RETURN NULL;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM storage_contexts WHERE id=NEW.context_id AND client_id IN (1,3) AND warehouse_id=1)
            THEN RETURN NULL; END IF;
            IF TG_TABLE_NAME='stock' THEN rack_label:=NEW.local; ELSE rack_label:=NEW.codigo; END IF;
            IF lower(btrim(rack_label)) NOT IN ('','chão','chao','(não indicado)') AND NOT EXISTS (
                SELECT 1 FROM physical_locations p JOIN physical_location_access a ON a.physical_id=p.id
                WHERE p.warehouse_id=1 AND p.label=rack_label AND a.context_id=NEW.context_id
            ) THEN RAISE EXCEPTION 'Physical position must belong to the common catalogue' USING ERRCODE='23514'; END IF;
            RETURN NULL;
        END $$;
        REVOKE ALL ON FUNCTION ddn_common_catalogue_complete() FROM PUBLIC;
        CREATE CONSTRAINT TRIGGER ddn_common_catalogue_activation AFTER INSERT ON app_config
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            WHEN (NEW.key='iberbag_cosmopak_common_catalogue') EXECUTE FUNCTION ddn_common_catalogue_complete();
        CREATE CONSTRAINT TRIGGER ddn_common_catalogue_location AFTER INSERT OR UPDATE ON locations
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_common_catalogue_complete();
        CREATE CONSTRAINT TRIGGER ddn_common_catalogue_stock AFTER INSERT OR UPDATE ON stock
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_common_catalogue_complete();
    """)


def downgrade():
    raise RuntimeError('Restaurar backup verificado numa base separada.')
