CREATE FUNCTION ddn_iberbag_dispatch_book() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE parent_id integer; previous text; actor_role text;
BEGIN
 IF current_setting('transaction_isolation')<>'read committed' THEN
   RAISE EXCEPTION 'Iberbag dispatch requires READ COMMITTED' USING ERRCODE='23514';
 END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 SELECT role INTO actor_role FROM users WHERE id=NEW.actor_id AND active;
 IF NEW.context_id<>1 OR actor_role IS NULL OR length(btrim(NEW.reason)) NOT BETWEEN 1 AND 2000
    OR NOT EXISTS (SELECT 1 FROM storage_contexts WHERE id=1 AND active AND client_id=1 AND warehouse_id=1) THEN
   RAISE EXCEPTION 'Invalid Iberbag dispatch actor or scope' USING ERRCODE='23514';
 END IF;
 IF TG_TABLE_NAME='iberbag_pending_decisions' THEN
   IF actor_role<>'admin' OR NEW.kind NOT IN ('date','cancel')
      OR (NEW.loading_date IS NOT NULL)<>(NEW.kind='date')
      OR EXISTS(SELECT 1 FROM iberbag_pending_decisions d WHERE d.context_id=1 AND d.pending_id=NEW.pending_id AND d.kind='cancel')
      OR NOT EXISTS (SELECT 1 FROM customer_pending p WHERE p.context_id=1 AND p.id=NEW.pending_id
          AND p.quantidade>(SELECT coalesce(sum(a.quantidade),0) FROM pending_allocations a
            WHERE a.context_id=1 AND a.pending_id=p.id))
   THEN RAISE EXCEPTION 'Pending decision requires an open balance' USING ERRCODE='23514'; END IF;
   RETURN NEW;
 END IF;
 IF TG_TABLE_NAME='iberbag_pick_collections' THEN
   SELECT l.order_id INTO parent_id FROM dispatch_picks p JOIN dispatch_lines l
      ON l.context_id=p.context_id AND l.id=p.line_id WHERE p.context_id=1 AND p.id=NEW.pick_id;
   IF actor_role NOT IN ('admin','operador') OR NOT EXISTS (
     SELECT 1 FROM iberbag_loading_events e WHERE e.context_id=1 AND e.order_id=parent_id AND e.kind='confirmed'
   ) OR EXISTS (SELECT 1 FROM iberbag_loading_events e WHERE e.context_id=1 AND e.order_id=parent_id AND e.kind='loaded')
     OR EXISTS (
        SELECT 1 FROM dispatch_picks target JOIN dispatch_picks held
          ON held.context_id=target.context_id AND held.stock_id=target.stock_id
        JOIN stock_incidents i ON i.context_id=held.context_id AND i.pick_id=held.id
        WHERE target.context_id=1 AND target.id=NEW.pick_id AND i.status='open'
     ) OR EXISTS (
        SELECT 1 FROM dispatch_picks p JOIN receipt_corrections c ON c.context_id=p.context_id
        LEFT JOIN receipt_occurrence_proofs proof ON proof.context_id=c.context_id AND proof.occurrence_id=c.id
        JOIN receipt_lines l ON l.context_id=c.context_id AND l.id=c.line_id
        JOIN receipts r ON r.context_id=l.context_id AND r.id=l.receipt_id
        JOIN dispatch_lines d ON d.context_id=p.context_id AND d.id=p.line_id
        WHERE p.context_id=1 AND p.id=NEW.pick_id AND c.kind='occurrence' AND proof.id IS NULL
          AND (c.stock_id=p.stock_id OR (c.stock_id IS NULL AND (r.code,l.artigo,l.lote)=(p.carga,d.artigo,d.lote)))
     ) OR EXISTS (SELECT 1 FROM preparation_compensations WHERE context_id=1 AND order_id=parent_id)
   THEN RAISE EXCEPTION 'Collection requires a confirmed dispatch and clear group' USING ERRCODE='23514'; END IF;
   RETURN NEW;
 END IF;
 SELECT kind INTO previous FROM iberbag_loading_events WHERE context_id=1 AND order_id=NEW.order_id
 ORDER BY id DESC LIMIT 1;
 IF NOT EXISTS (SELECT 1 FROM dispatch_orders o JOIN commercial_preparations c
     ON c.context_id=o.context_id AND c.order_id=o.id WHERE o.context_id=1 AND o.id=NEW.order_id AND o.status='confirmed'
      AND o.office AND c.loading_date IS NOT NULL)
   OR EXISTS (SELECT 1 FROM preparation_compensations WHERE context_id=1 AND order_id=NEW.order_id)
   OR (CASE NEW.kind
     WHEN 'confirmed' THEN previous IS NOT NULL OR actor_role<>'admin' OR NOT EXISTS (
       SELECT 1 FROM iberbag_dispatch_numbers n JOIN dispatch_orders o ON o.context_id=n.context_id AND o.id=n.order_id
       WHERE n.context_id=1 AND n.order_id=NEW.order_id AND o.reference=n.reference AND n.actor_id=NEW.actor_id
         AND NEW.created_at=o.confirmed_at
     )
     WHEN 'loaded' THEN previous IS NULL OR previous NOT IN ('confirmed','reopened')
        OR NOT EXISTS (SELECT 1 FROM dispatch_lines l JOIN dispatch_picks p ON p.context_id=l.context_id AND p.line_id=l.id
                       WHERE l.context_id=1 AND l.order_id=NEW.order_id)
        OR EXISTS (
           SELECT 1 FROM dispatch_lines l JOIN dispatch_picks p ON p.context_id=l.context_id AND p.line_id=l.id
           LEFT JOIN iberbag_pick_collections c ON c.context_id=p.context_id AND c.pick_id=p.id
           WHERE l.context_id=1 AND l.order_id=NEW.order_id AND (c.id IS NULL OR EXISTS (
             SELECT 1 FROM stock_incidents i WHERE i.context_id=1 AND i.pick_id=p.id AND i.status='open'))
        )
     WHEN 'reopened' THEN previous IS DISTINCT FROM 'loaded' OR actor_role<>'admin'
     ELSE true END)
 THEN RAISE EXCEPTION 'Invalid transition for Iberbag loading' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ddn_iberbag_dispatch_book() FROM PUBLIC;

CREATE TRIGGER iberbag_pending_decision BEFORE INSERT ON iberbag_pending_decisions
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_dispatch_book();
CREATE TRIGGER iberbag_loading_event BEFORE INSERT ON iberbag_loading_events
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_dispatch_book();
CREATE TRIGGER iberbag_pick_collection BEFORE INSERT ON iberbag_pick_collections
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_dispatch_book();
CREATE TRIGGER iberbag_pending_decisions_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON iberbag_pending_decisions
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();
CREATE TRIGGER iberbag_loading_events_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON iberbag_loading_events
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();
CREATE TRIGGER iberbag_pick_collections_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON iberbag_pick_collections
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();

CREATE FUNCTION ddn_iberbag_no_cancelled_allocation() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NEW.context_id=1 AND EXISTS (
   SELECT 1 FROM iberbag_pending_decisions WHERE context_id=1 AND pending_id=NEW.pending_id AND kind='cancel'
 ) THEN RAISE EXCEPTION 'Cancelled pending balance cannot receive pallets' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ddn_iberbag_no_cancelled_allocation() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER zz_iberbag_no_cancelled_allocation AFTER INSERT ON pending_allocations
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_no_cancelled_allocation();

CREATE FUNCTION ddn_iberbag_number() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE first_no integer; next_no integer; code text;
BEGIN
 PERFORM pg_advisory_xact_lock(72834001);
 IF current_setting('transaction_isolation')<>'read committed' OR NEW.context_id<>1
   OR NOT EXISTS(SELECT 1 FROM users WHERE id=NEW.actor_id AND active AND role='admin')
   OR NOT EXISTS(SELECT 1 FROM storage_contexts WHERE id=1 AND active AND client_id=1 AND warehouse_id=1)
   OR NEW.year NOT BETWEEN 2000 AND 9999 OR length(btrim(NEW.reason)) NOT BETWEEN 1 AND 2000
 THEN RAISE EXCEPTION 'Invalid number configuration' USING ERRCODE='23514'; END IF;
 IF TG_TABLE_NAME='iberbag_dispatch_seeds' THEN
   IF NEW.first_number NOT BETWEEN 1 AND 999 THEN
     RAISE EXCEPTION 'Initial number out of range' USING ERRCODE='23514';
   END IF;
   RETURN NEW;
 END IF;
 SELECT first_number INTO first_no FROM iberbag_dispatch_seeds WHERE context_id=1 AND year=NEW.year;
 SELECT coalesce(max(number)+1,first_no) INTO next_no FROM iberbag_dispatch_numbers WHERE context_id=1 AND year=NEW.year;
 IF next_no IS NULL OR NEW.year<>extract(year FROM NEW.created_at)
    OR NOT EXISTS (SELECT 1 FROM dispatch_orders WHERE context_id=1 AND id=NEW.order_id
                   AND created_by=NEW.actor_id AND status='draft' AND reference=NEW.customer_reference)
 THEN RAISE EXCEPTION 'Sequence not initialized or draft no longer matches' USING ERRCODE='23514'; END IF;
 LOOP
   EXIT WHEN next_no>999;
   code:=lpad(mod(NEW.year,100)::text,2,'0')||'/'||lpad(next_no::text,3,'0');
   EXIT WHEN NOT EXISTS (
     SELECT 1 FROM dispatch_orders o JOIN storage_contexts c ON c.id=o.context_id
     WHERE c.client_id=1 AND o.id<>NEW.order_id AND o.reference=code
   ) AND NOT EXISTS (SELECT 1 FROM iberbag_dispatch_numbers WHERE context_id=1 AND reference=code);
   next_no:=next_no+1;
 END LOOP;
 IF next_no>999 OR (NEW.number,NEW.reference) IS DISTINCT FROM (next_no,code) THEN
   RAISE EXCEPTION 'Official number differs from next available number' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_dispatch_seed BEFORE INSERT ON iberbag_dispatch_seeds
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_number();
CREATE TRIGGER iberbag_dispatch_number BEFORE INSERT ON iberbag_dispatch_numbers
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_number();
CREATE TRIGGER iberbag_dispatch_seeds_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON iberbag_dispatch_seeds
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();
CREATE TRIGGER iberbag_dispatch_numbers_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON iberbag_dispatch_numbers
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();
REVOKE ALL ON FUNCTION ddn_iberbag_number() FROM PUBLIC;

CREATE FUNCTION ddn_iberbag_number_confirmed() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NOT EXISTS (SELECT 1 FROM dispatch_orders o JOIN dispatch_documents d ON d.context_id=o.context_id AND d.order_id=o.id
    WHERE o.context_id=NEW.context_id AND o.id=NEW.order_id AND o.reference=NEW.reference AND o.status='confirmed')
 THEN RAISE EXCEPTION 'Official number must belong to a confirmed archived dispatch' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER iberbag_number_confirmed AFTER INSERT ON iberbag_dispatch_numbers
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_number_confirmed();
REVOKE ALL ON FUNCTION ddn_iberbag_number_confirmed() FROM PUBLIC;

CREATE FUNCTION ddn_iberbag_pick_proof() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 PERFORM pg_advisory_xact_lock(72834001);
 IF NEW.context_id<>1 OR current_setting('transaction_isolation')<>'read committed'
   OR length(btrim(NEW.reason)) NOT BETWEEN 1 AND 2000
   OR NOT EXISTS (SELECT 1 FROM users WHERE id=NEW.actor_id AND active AND role='admin')
   OR NOT EXISTS (
     SELECT 1 FROM stock_incidents i JOIN dispatch_picks p ON p.context_id=i.context_id AND p.id=i.pick_id
     JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
     JOIN dispatch_documents d ON d.context_id=l.context_id AND d.order_id=l.order_id
     JOIN stock s ON s.context_id=p.context_id AND s.id=p.stock_id
     JOIN locations loc ON loc.context_id=p.context_id AND loc.codigo=p.local AND loc.active
     WHERE (s.artigo,s.lote,s.carga,s.local,s.stacked)=(l.artigo,l.lote,p.carga,p.local,l.stacked)
       AND i.context_id=1 AND i.id=NEW.incident_id AND i.status='open' AND NEW.created_at>=i.created_at
       AND d.sha256=NEW.document_hash AND NEW.position_clock=coalesce((
          SELECT version FROM location_clocks WHERE context_id=1 AND local=p.local
       ),0)
       AND EXISTS (SELECT 1 FROM iberbag_loading_events e
                   WHERE e.context_id=1 AND e.order_id=l.order_id AND e.kind='confirmed')
       AND NOT EXISTS (SELECT 1 FROM iberbag_pick_collections c WHERE c.context_id=1 AND c.pick_id=p.id)
       AND NOT EXISTS (SELECT 1 FROM preparation_compensations c WHERE c.context_id=1 AND c.order_id=l.order_id)
   )
 THEN RAISE EXCEPTION 'Invalid commercial physical proof' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_pick_proof BEFORE INSERT ON iberbag_pick_proofs
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_pick_proof();
CREATE TRIGGER iberbag_pick_proofs_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON iberbag_pick_proofs
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();
REVOKE ALL ON FUNCTION ddn_iberbag_pick_proof() FROM PUBLIC;

CREATE FUNCTION ddn_iberbag_resolution_requires_proof() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF OLD.context_id=1 AND OLD.status='open' AND NEW.status='resolved' AND EXISTS (
   SELECT 1 FROM dispatch_picks p JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
   JOIN iberbag_loading_events e ON e.context_id=l.context_id AND e.order_id=l.order_id AND e.kind='confirmed'
   WHERE p.context_id=OLD.context_id AND p.id=OLD.pick_id
 ) AND NOT EXISTS (SELECT 1 FROM iberbag_pick_proofs WHERE context_id=OLD.context_id AND incident_id=OLD.id)
 THEN RAISE EXCEPTION 'Specific commercial proof required' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_resolution_requires_proof BEFORE UPDATE OF status ON stock_incidents
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_resolution_requires_proof();
REVOKE ALL ON FUNCTION ddn_iberbag_resolution_requires_proof() FROM PUBLIC;

CREATE FUNCTION ddn_iberbag_proof_complete() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NOT EXISTS (
   SELECT 1 FROM stock_incidents WHERE context_id=NEW.context_id AND id=NEW.incident_id
    AND status='resolved' AND resolution=NEW.reason AND resolved_at=NEW.created_at
 ) THEN RAISE EXCEPTION 'Physical proof must resolve its specific incident atomically' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER iberbag_proof_complete AFTER INSERT ON iberbag_pick_proofs
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_proof_complete();
REVOKE ALL ON FUNCTION ddn_iberbag_proof_complete() FROM PUBLIC;
