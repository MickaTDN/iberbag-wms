-- Only the current physical stock can be verified here. Commercial material
-- requires its own document-linked physical reconciliation, outside this phase.
-- Approval emits two clock advances on an already occupied shared rack.
CREATE FUNCTION ddn_receipt_count_clock(ctx integer, place text, inventory integer)
RETURNS bigint LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 SELECT count(*) FROM physical_location_events e JOIN physical_locations p ON p.id=e.physical_id
 WHERE e.context_id=ctx AND p.label=place AND e.ref_id=inventory AND e.kind IN ('inventory_hold','inventory_commit')
$$;
REVOKE ALL ON FUNCTION ddn_receipt_count_clock(integer,text,integer) FROM PUBLIC;

CREATE FUNCTION ddn_receipt_occurrence_proof() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE incident receipt_corrections; material stock; item inventory_counts; position inventory_scopes;
  verification physical_inventories;
BEGIN
 IF current_setting('transaction_isolation')<>'read committed' THEN
   RAISE EXCEPTION 'Receipt proofs require READ COMMITTED' USING ERRCODE='23514';
 END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 SELECT * INTO incident FROM receipt_corrections WHERE context_id=NEW.context_id AND id=NEW.occurrence_id;
 SELECT * INTO material FROM stock WHERE context_id=NEW.context_id AND id=incident.stock_id;
 SELECT * INTO item FROM inventory_counts WHERE context_id=NEW.context_id AND id=NEW.count_id;
 SELECT * INTO position FROM inventory_scopes WHERE context_id=NEW.context_id AND id=item.scope_id;
 SELECT * INTO verification FROM physical_inventories WHERE context_id=NEW.context_id AND id=position.inventory_id;
 IF NEW.context_id<>1 OR incident.kind IS DISTINCT FROM 'occurrence' OR material.id IS NULL
    OR material.quantidade<=0 OR position.id IS NULL OR item.pending OR NOT position.counted
    OR (material.artigo,material.lote,material.carga,material.stacked,material.quantidade,material.local)
       IS DISTINCT FROM (item.artigo,item.lote,item.carga,item.stacked,item.quantidade,position.local)
    OR position.local IS DISTINCT FROM (incident.details::jsonb->>'location')
    OR position.counted_at IS NULL OR position.counted_at<incident.created_at OR verification.status IS DISTINCT FROM 'applied'
    OR verification.applied_at<position.counted_at OR NEW.created_at<verification.applied_at
    OR NEW.quantity IS DISTINCT FROM item.quantidade
    OR NEW.position_clock IS DISTINCT FROM position.clock + ddn_receipt_count_clock(NEW.context_id,position.local,verification.id)
    OR NEW.position_clock IS DISTINCT FROM coalesce((SELECT version FROM location_clocks
             WHERE context_id=NEW.context_id AND local=position.local),0)
    OR EXISTS (SELECT 1 FROM pending_allocations WHERE context_id=NEW.context_id AND receipt_line_id=incident.line_id)
    OR EXISTS (
       SELECT 1 FROM dispatch_picks p JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
       JOIN dispatch_orders o ON o.context_id=l.context_id AND o.id=l.order_id
       WHERE p.context_id=NEW.context_id AND o.status='confirmed'
         AND (p.carga,l.artigo,l.lote,l.stacked)=(material.carga,material.artigo,material.lote,material.stacked)
    )
    OR NOT EXISTS (SELECT 1 FROM users WHERE id=NEW.actor_id AND active AND role='admin')
    OR length(btrim(NEW.evidence)) NOT BETWEEN 1 AND 2000
 THEN RAISE EXCEPTION 'Missing current material-specific reconciliation proof' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER receipt_occurrence_proof BEFORE INSERT ON receipt_occurrence_proofs
 FOR EACH ROW EXECUTE FUNCTION ddn_receipt_occurrence_proof();
CREATE TRIGGER receipt_occurrence_proofs_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON receipt_occurrence_proofs
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();
CREATE TRIGGER receipt_old_resolution_closed BEFORE INSERT ON receipt_occurrence_resolutions
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();

CREATE FUNCTION ddn_receipt_putaway_replacement() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE prior putaways; replacement putaways; correction receipt_corrections; pos physical_location_state;
BEGIN
 IF current_setting('transaction_isolation')<>'read committed' THEN
   RAISE EXCEPTION 'Putaway replacements require READ COMMITTED' USING ERRCODE='23514';
 END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 SELECT * INTO prior FROM putaways WHERE context_id=NEW.context_id AND id=NEW.old_task_id;
 SELECT * INTO replacement FROM putaways WHERE context_id=NEW.context_id AND id=NEW.new_task_id;
 SELECT * INTO correction FROM receipt_corrections WHERE context_id=NEW.context_id AND id=NEW.correction_id;
 SELECT h.* INTO pos FROM physical_location_state h JOIN physical_locations p ON p.id=h.physical_id
 WHERE h.context_id=NEW.context_id AND h.state='pending_putaway' AND h.source_kind='putaway'
  AND h.source_id=prior.id AND p.label=prior.local;
 IF NEW.context_id<>1 OR pos.physical_id IS NULL OR prior.id IS NULL OR replacement.id IS NULL
    OR prior.status<>'draft' OR replacement.status<>'draft' OR prior.quantidade<>1 OR replacement.quantidade<>1
    OR prior.stacked OR replacement.stacked OR prior.local<>replacement.local OR prior.id=replacement.id
    OR replacement.created_by<>NEW.actor_id OR NOT EXISTS (
       SELECT 1 FROM users WHERE id=NEW.actor_id AND active AND role='admin')
    OR correction.kind IS DISTINCT FROM 'identity' OR correction.stock_id IS NOT NULL
    OR NOT correction.target_created OR correction.quantity<>1 OR correction.line_id<>prior.line_id
    OR correction.target_line_id<>replacement.line_id OR correction.putaway_cutoff<prior.id
    OR correction.revision IS DISTINCT FROM (SELECT max(revision) FROM receipt_corrections
                                              WHERE context_id=NEW.context_id AND receipt_id=correction.receipt_id)
    OR NOT EXISTS (SELECT 1 FROM receipt_lines WHERE context_id=NEW.context_id AND id=prior.line_id AND quantidade=1)
    OR EXISTS (SELECT 1 FROM receipt_corrections WHERE context_id=NEW.context_id AND receipt_id=correction.receipt_id
               AND revision<correction.revision AND prior.line_id IN (line_id,target_line_id))
    OR EXISTS (SELECT 1 FROM pending_allocations WHERE context_id=NEW.context_id
               AND receipt_line_id IN (prior.line_id,replacement.line_id))
    OR EXISTS (SELECT 1 FROM putaways WHERE context_id=NEW.context_id AND id NOT IN (prior.id,replacement.id)
               AND line_id IN (prior.line_id,replacement.line_id) AND status<>'cancelled')
    OR length(btrim(NEW.evidence)) NOT BETWEEN 1 AND 2000
 THEN RAISE EXCEPTION 'Replacement does not match the unique physical pallet' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER receipt_putaway_replacement BEFORE INSERT ON receipt_putaway_replacements
 FOR EACH ROW EXECUTE FUNCTION ddn_receipt_putaway_replacement();
CREATE TRIGGER receipt_putaway_replacements_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON receipt_putaway_replacements
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();
CREATE FUNCTION ddn_receipt_putaway_replacement_complete() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NOT EXISTS (
    SELECT 1 FROM putaways original JOIN putaways successor ON successor.context_id=original.context_id AND successor.id=NEW.new_task_id
    JOIN physical_location_events e ON e.context_id=successor.context_id AND e.ref_id=successor.id AND e.kind='putaway_hold'
    WHERE original.context_id=NEW.context_id AND original.id=NEW.old_task_id AND original.status='cancelled'
      AND successor.status='confirmed' AND e.actor_id=NEW.actor_id AND e.reason=NEW.evidence
 ) THEN RAISE EXCEPTION 'Incomplete in-place putaway replacement' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER receipt_putaway_replacement_complete AFTER INSERT ON receipt_putaway_replacements
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_receipt_putaway_replacement_complete();

-- A complete singleton path must have no merges, splits, cycles or untracked
-- changes. The rows are historical links, not new per-pallet identifiers.
CREATE FUNCTION ddn_receipt_transferred_origin(ctx integer, line integer, position_stock integer)
RETURNS bigint LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 WITH RECURSIVE path(id, next_at, moved, seen) AS (
   SELECT position_stock, 'infinity'::timestamp, NULL::integer, ARRAY[position_stock]
   UNION ALL
   SELECT t.source_stock_id, t.confirmed_at, t.id, p.seen||t.source_stock_id
   FROM path p JOIN stock_transfers t ON t.context_id=ctx AND t.destination_stock_id=p.id
    AND t.status='confirmed' AND t.quantidade=1 AND t.confirmed_at<p.next_at
    AND NOT t.source_stock_id=ANY(p.seen)
    AND (SELECT count(*) FROM stock_transfers rival WHERE rival.context_id=ctx AND rival.status='confirmed'
         AND rival.destination_stock_id=p.id)=1
 ), groups AS (
   SELECT p.*, s.local, s.carga, s.artigo, s.lote, s.stacked, s.quantidade,
      (SELECT count(*) FROM stock_transfers t WHERE t.context_id=ctx AND t.status='confirmed' AND t.source_stock_id=p.id) AS outgoing,
      (SELECT count(*) FROM stock_transfers t WHERE t.context_id=ctx AND t.status='confirmed' AND t.destination_stock_id=p.id) AS incoming
   FROM path p JOIN stock s ON s.context_id=ctx AND s.id=p.id
 ), origin AS (
   SELECT p.id, p.next_at FROM groups p WHERE p.incoming=0
 )
 SELECT CASE WHEN ctx=1 AND (SELECT count(*) FROM origin)=1
   AND (SELECT count(*) FROM groups)=(SELECT count(DISTINCT id) FROM groups)
   AND NOT EXISTS (
     SELECT 1 FROM groups g WHERE g.incoming>1 OR (g.id=position_stock AND (g.quantidade<>1 OR g.outgoing<>0))
       OR (g.id<>position_stock AND (g.quantidade<>0 OR g.outgoing<>1))
       OR (g.incoming=1 AND NOT EXISTS (SELECT 1 FROM groups predecessor JOIN stock_transfers t ON t.id=predecessor.moved
            WHERE t.context_id=ctx AND t.destination_stock_id=g.id AND t.quantidade=1 AND t.destination_local=g.local
             AND (t.carga,t.artigo,t.lote,t.stacked)=(g.carga,g.artigo,g.lote,g.stacked)))
       OR (g.moved IS NOT NULL AND NOT EXISTS (SELECT 1 FROM stock_transfers t WHERE t.context_id=ctx AND t.id=g.moved
          AND t.source_local=g.local AND (t.carga,t.artigo,t.lote,t.stacked)=(g.carga,g.artigo,g.lote,g.stacked)))
       OR EXISTS (SELECT 1 FROM stock_adjustments a WHERE a.context_id=ctx AND a.stock_id=g.id)
       OR EXISTS (SELECT 1 FROM dispatch_picks k WHERE k.context_id=ctx AND k.stock_id=g.id)
       OR EXISTS (
          SELECT 1 FROM receipt_corrections c JOIN stock source ON source.context_id=c.context_id AND source.id=c.stock_id
          WHERE c.context_id=ctx AND c.revision IS NOT NULL AND (source.id=g.id OR
            (c.kind='identity' AND (source.local,source.carga,source.stacked,c.article,c.lot)=
                                   (g.local,g.carga,g.stacked,g.artigo,g.lote)))
       )
   )
   AND (SELECT count(*) FROM putaways p JOIN groups g ON g.id=p.stock_id
        WHERE p.context_id=ctx AND p.status='confirmed')=1
   AND EXISTS (SELECT 1 FROM putaways p JOIN origin o ON o.id=p.stock_id JOIN groups g ON g.id=o.id
      JOIN receipt_lines l ON l.context_id=p.context_id AND l.id=p.line_id
      JOIN receipts h ON h.context_id=l.context_id AND h.id=l.receipt_id AND h.status='confirmed'
      WHERE p.context_id=ctx AND p.line_id=line AND p.status='confirmed' AND p.quantidade=1
      AND p.local=g.local AND p.stacked=g.stacked AND (h.code,l.artigo,l.lote)=(g.carga,g.artigo,g.lote)
      AND p.confirmed_at<o.next_at)
 THEN 1 ELSE 0 END
$$;

REVOKE ALL ON FUNCTION ddn_receipt_occurrence_proof() FROM PUBLIC;
REVOKE ALL ON FUNCTION ddn_receipt_putaway_replacement() FROM PUBLIC;
REVOKE ALL ON FUNCTION ddn_receipt_putaway_replacement_complete() FROM PUBLIC;
REVOKE ALL ON FUNCTION ddn_receipt_transferred_origin(integer,integer,integer) FROM PUBLIC;
