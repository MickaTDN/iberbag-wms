"""Validate pending allocations without requiring UPDATE on immutable demand."""
from alembic import op
from sqlalchemy import text

revision = 'ddn_0025'
down_revision = 'ddn_0024'
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    if connection.dialect.name != 'postgresql':
        return
    schema = connection.dialect.identifier_preparer.quote(connection.scalar(text('SELECT current_schema()')))
    op.execute(f"""
        CREATE OR REPLACE FUNCTION wms_allocation_consistency() RETURNS trigger
        LANGUAGE plpgsql SECURITY INVOKER SET search_path TO pg_catalog, {schema}, pg_temp AS $$
        DECLARE
            original integer;
            incoming integer;
            allocated bigint;
            used bigint;
            pending_article text;
            pending_lot text;
            receipt_article text;
            receipt_lot text;
            receipt_state text;
        BEGIN
            -- All stock operations and competing allocations share this lock.
            -- After waiting, the validation queries need fresh statement snapshots.
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'Pending allocations require READ COMMITTED' USING ERRCODE='23514';
            END IF;
            PERFORM pg_advisory_xact_lock(72834001);

            -- The pending row is append-only. Row locks on it would require
            -- UPDATE privileges even though this trigger never updates it.
            SELECT p.quantidade, d.artigo, d.lote INTO original, pending_article, pending_lot
            FROM customer_pending p
            JOIN dispatch_lines d ON d.id=p.line_id AND d.context_id=p.context_id
            WHERE p.id=NEW.pending_id AND p.context_id=NEW.context_id;

            SELECT r.quantidade, r.artigo, r.lote, h.status
            INTO incoming, receipt_article, receipt_lot, receipt_state
            FROM receipt_lines r
            JOIN receipts h ON h.id=r.receipt_id AND h.context_id=r.context_id
            WHERE r.id=NEW.receipt_line_id AND r.context_id=NEW.context_id
            FOR NO KEY UPDATE OF r;

            SELECT coalesce(sum(quantidade),0) INTO allocated FROM pending_allocations
            WHERE pending_id=NEW.pending_id AND context_id=NEW.context_id;
            SELECT coalesce(sum(quantidade),0) INTO used FROM pending_allocations
            WHERE receipt_line_id=NEW.receipt_line_id AND context_id=NEW.context_id;
            used := used + (SELECT coalesce(sum(quantidade),0) FROM putaways
                WHERE line_id=NEW.receipt_line_id AND context_id=NEW.context_id AND status='confirmed');

            IF original IS NULL OR incoming IS NULL OR receipt_state IS DISTINCT FROM 'confirmed'
                OR pending_article IS DISTINCT FROM receipt_article OR pending_lot IS DISTINCT FROM receipt_lot
                OR allocated>original OR used>incoming THEN
                RAISE EXCEPTION 'Invalid pending allocation or duplicate pallets' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$;
        REVOKE ALL ON FUNCTION wms_allocation_consistency() FROM PUBLIC;
    """)


def downgrade():
    raise RuntimeError('Restaurar backup verificado numa base separada.')
