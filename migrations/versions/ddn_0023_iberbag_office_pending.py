"""Require a recorded shortfall for each incomplete Iberbag office dispatch."""
from alembic import op
from sqlalchemy import Column, Date, String, text

revision = 'ddn_0023'
down_revision = 'ddn_0022'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('commercial_preparations', Column('carrier', String(120)))
    op.add_column('commercial_preparations', Column('loading_date', Date))
    connection = op.get_bind()
    if connection.dialect.name != 'postgresql':
        return
    schema = connection.dialect.identifier_preparer.quote(connection.scalar(text('SELECT current_schema()')))
    op.execute(f"""
        CREATE OR REPLACE FUNCTION ddn_stacked_dispatch_complete() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO pg_catalog, {schema}, pg_temp AS $$
        BEGIN
            IF OLD.typed_selection AND NOT NEW.typed_selection THEN
                RAISE EXCEPTION 'Cannot downgrade typed FIFO validation' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$;

        CREATE FUNCTION ddn_office_dispatch_balance() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO pg_catalog, {schema}, pg_temp AS $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM dispatch_lines l
                WHERE l.order_id=NEW.id AND l.context_id=NEW.context_id
                AND l.quantidade <> (
                    SELECT coalesce(sum(p.quantidade),0)
                    FROM dispatch_picks p WHERE p.line_id=l.id AND p.context_id=l.context_id
                ) + CASE WHEN NEW.office AND EXISTS (
                    SELECT 1 FROM commercial_preparations c
                    JOIN storage_contexts s ON s.id=c.context_id
                    WHERE c.order_id=NEW.id AND c.context_id=NEW.context_id
                    AND s.client_id=1 AND s.warehouse_id=1
                ) THEN (
                    SELECT coalesce(sum(p.quantidade),0)
                    FROM customer_pending p WHERE p.line_id=l.id AND p.context_id=l.context_id
                ) ELSE 0 END
            ) THEN
                RAISE EXCEPTION 'Insufficient selected stock type or missing pending balance' USING ERRCODE='23514';
            END IF;
            RETURN NULL;
        END $$;
        REVOKE ALL ON FUNCTION ddn_office_dispatch_balance() FROM PUBLIC;
        CREATE CONSTRAINT TRIGGER ddn_office_dispatch_balance
            AFTER UPDATE ON dispatch_orders DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
            WHEN (OLD.status<>'confirmed' AND NEW.status='confirmed' AND NEW.typed_selection)
            EXECUTE FUNCTION ddn_office_dispatch_balance();

        CREATE FUNCTION ddn_pending_receipt_type() RETURNS trigger
        LANGUAGE plpgsql SET search_path TO pg_catalog, {schema}, pg_temp AS $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM customer_pending p JOIN dispatch_lines l
                  ON l.id=p.line_id AND l.context_id=p.context_id
                WHERE p.id=NEW.pending_id AND p.context_id=NEW.context_id AND l.stacked
            ) THEN
                RAISE EXCEPTION 'Untyped receipt cannot satisfy stacked pending demand' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$;
        REVOKE ALL ON FUNCTION ddn_pending_receipt_type() FROM PUBLIC;
        CREATE TRIGGER ddn_pending_receipt_type BEFORE INSERT ON pending_allocations
            FOR EACH ROW EXECUTE FUNCTION ddn_pending_receipt_type();
    """)


def downgrade():
    raise RuntimeError('Restaurar backup verificado numa base separada.')
