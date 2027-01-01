CREATE FUNCTION ddn_iberbag_pending_balance(ctx integer, pending integer) RETURNS bigint
LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 SELECT coalesce((SELECT sum(a.quantidade) FROM pending_allocations a WHERE a.context_id=ctx AND a.pending_id=pending),0)
      + coalesce((SELECT sum(e.quantity) FROM iberbag_allocation_events e WHERE ctx=1 AND e.kind='reassign' AND e.target_pending=pending),0)
      - coalesce((SELECT sum(e.quantity) FROM iberbag_allocation_events e WHERE ctx=1 AND e.kind IN ('reassign','hold','release') AND e.source_pending=pending),0)
$$;

CREATE FUNCTION ddn_iberbag_allocation_positions(root integer)
RETURNS TABLE(pending_id integer, local text, units bigint)
LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 SELECT p.pending_id, p.local, sum(p.units) FROM (
   SELECT a.pending_id, ''::text AS local, a.quantidade::bigint AS units
   FROM pending_allocations a WHERE a.context_id=1 AND a.id=root AND NOT EXISTS (
      SELECT 1 FROM allocation_collections c WHERE c.context_id=a.context_id AND c.allocation_id=root)
   UNION ALL
   SELECT source_pending, source, -quantity FROM iberbag_allocation_events WHERE allocation_id=root AND kind<>'resolve'
   UNION ALL
   SELECT target_pending, destination, quantity FROM iberbag_allocation_events
   WHERE allocation_id=root AND kind NOT IN ('resolve','collect','release')
 ) p GROUP BY p.pending_id,p.local HAVING sum(p.units)>0
$$;

CREATE FUNCTION ddn_iberbag_allocation_guard() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE a pending_allocations; l receipt_lines; r receipts; d dispatch_lines;
        active_role text; units bigint; proof jsonb; observed text; blocked integer; free_units bigint;
BEGIN
 IF current_setting('transaction_isolation')<>'read committed' OR NEW.context_id<>1 THEN
   RAISE EXCEPTION 'Invalid allocation transaction or context' USING ERRCODE='23514'; END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 SELECT role INTO active_role FROM users WHERE id=NEW.actor_id AND active;
 SELECT * INTO a FROM pending_allocations WHERE context_id=1 AND id=NEW.allocation_id;
 SELECT * INTO l FROM receipt_lines WHERE context_id=1 AND id=a.receipt_line_id;
 SELECT * INTO r FROM receipts WHERE context_id=1 AND id=l.receipt_id;
 SELECT dl.* INTO d FROM customer_pending p JOIN dispatch_lines dl ON dl.context_id=p.context_id AND dl.id=p.line_id
 WHERE p.context_id=1 AND p.id=a.pending_id;
 IF active_role IS NULL OR a.id IS NULL OR r.status IS DISTINCT FROM 'confirmed'
    OR NOT EXISTS (SELECT 1 FROM storage_contexts WHERE id=1 AND active AND client_id=1 AND warehouse_id=1)
    OR (NEW.kind NOT IN ('move','collect') AND active_role<>'admin')
    OR length(btrim(NEW.reason)) NOT BETWEEN 1 AND 2000
    OR NEW.previous_id<>coalesce((SELECT max(id) FROM iberbag_allocation_events WHERE allocation_id=a.id),0)
    OR NEW.source_clock<>coalesce((SELECT version FROM location_clocks WHERE context_id=1 AND local=NEW.source),0)
    OR NEW.target_clock<>coalesce((SELECT version FROM location_clocks WHERE context_id=1 AND local=NEW.destination),0)
    OR NEW.quantity<=0
    OR (NEW.kind='resolve')<>(NEW.occurrence_id IS NOT NULL) THEN
   RAISE EXCEPTION 'Invalid allocation actor, evidence or revision' USING ERRCODE='23514'; END IF;
 SELECT p.units INTO units FROM ddn_iberbag_allocation_positions(a.id) p
 WHERE p.pending_id IS NOT DISTINCT FROM NEW.source_pending AND p.local=NEW.source;
 IF units IS NULL OR units<NEW.quantity THEN
   RAISE EXCEPTION 'Allocation position balance exceeded' USING ERRCODE='23514'; END IF;
 IF NEW.kind='receive' THEN
   IF NEW.source<>'' OR NEW.destination<>'Chão' OR NEW.quantity<>a.quantidade OR NEW.previous_id<>0
      OR NEW.source_pending IS DISTINCT FROM a.pending_id OR NEW.target_pending IS DISTINCT FROM a.pending_id
      OR NEW.request_key<>('receipt:'||a.id) OR NOT EXISTS (
        SELECT 1 FROM pending_allocations WHERE id=a.id AND xmin=pg_current_xact_id()::xid
      ) THEN RAISE EXCEPTION 'Allocated receipt cannot claim another origin' USING ERRCODE='23514'; END IF;
 ELSIF NEW.request_key !~ '^[a-f0-9]{32}$' OR NEW.reviewed_digest !~ '^[a-f0-9]{64}$' THEN
   RAISE EXCEPTION 'Allocation requires review identity' USING ERRCODE='23514';
 END IF;
 IF NEW.kind IN ('locate','move') AND (NEW.source=NEW.destination OR NEW.destination=''
       OR (NEW.kind='locate')<>(NEW.source='') OR NEW.target_pending IS DISTINCT FROM NEW.source_pending)
    OR NEW.kind NOT IN ('receive','locate','move') AND NEW.source<>NEW.destination
    OR NEW.kind IN ('hold','release','collect') AND NEW.target_pending IS NOT NULL
    OR NEW.kind IN ('hold','collect') AND NEW.source_pending IS NULL
    OR NEW.kind IN ('release','collect','resolve','reassign') AND NEW.source=''
    OR NEW.kind='resolve' AND (NEW.target_pending IS DISTINCT FROM NEW.source_pending OR NEW.source_pending IS NULL) THEN
   RAISE EXCEPTION 'Invalid physical or commercial allocation transition' USING ERRCODE='23514'; END IF;
 IF NEW.kind IN ('locate','move','receive') AND NOT EXISTS (
    SELECT 1 FROM locations loc WHERE loc.context_id=1 AND loc.codigo=NEW.destination AND loc.active
      AND (loc.codigo='Chão' OR (loc.capacidade=1 AND NOT d.stacked AND NEW.quantity=1 AND EXISTS (
        SELECT 1 FROM physical_locations ph JOIN physical_location_access pa ON pa.physical_id=ph.id
        WHERE pa.context_id=1 AND ph.label=loc.codigo)))
 ) THEN RAISE EXCEPTION 'Allocation requires a reconciled position and valid pallet type' USING ERRCODE='23514'; END IF;
 IF NEW.kind='reassign' AND (NEW.target_pending IS NULL OR NEW.target_pending IS NOT DISTINCT FROM NEW.source_pending
    OR NOT EXISTS (
      SELECT 1 FROM customer_pending p JOIN dispatch_lines dl ON dl.id=p.line_id AND dl.context_id=p.context_id
      JOIN dispatch_orders ord ON ord.id=dl.order_id AND ord.context_id=p.context_id
      WHERE p.context_id=1 AND p.id=NEW.target_pending AND ord.status='confirmed'
        AND dl.artigo=l.artigo AND (dl.lote='' OR dl.lote=l.lote) AND dl.stacked=d.stacked
        AND p.quantidade-ddn_iberbag_pending_balance(1,p.id)>=NEW.quantity
        AND NOT EXISTS (SELECT 1 FROM iberbag_pending_decisions x WHERE x.context_id=1 AND x.pending_id=p.id AND x.kind='cancel')
    )) THEN RAISE EXCEPTION 'Incompatible or fully supplied pending order' USING ERRCODE='23514'; END IF;
 SELECT c.id INTO blocked FROM receipt_corrections c WHERE c.context_id=1 AND c.line_id=l.id AND c.kind='occurrence'
   AND NOT EXISTS (SELECT 1 FROM receipt_occurrence_proofs p WHERE p.context_id=1 AND p.occurrence_id=c.id)
   AND NOT EXISTS (SELECT 1 FROM iberbag_allocation_events e WHERE e.occurrence_id=c.id)
 ORDER BY c.id LIMIT 1;
 IF NEW.kind IN ('move','reassign','release','collect') AND blocked IS NOT NULL THEN
   RAISE EXCEPTION 'Allocation occurrence requires administrative evidence' USING ERRCODE='23514'; END IF;
 IF NEW.kind IN ('locate','reassign','release','resolve') THEN
   proof:=NEW.evidence::jsonb;
   observed:=CASE WHEN NEW.kind='locate' THEN NEW.destination ELSE NEW.source END;
   IF (proof->>'article',proof->>'lot',proof->>'load',proof->>'position',proof->>'stacked',proof->>'quantity')
       IS DISTINCT FROM (l.artigo,l.lote,r.code,observed,d.stacked::text,NEW.quantity::text)
       OR coalesce(length(btrim(proof->>'reference')),0) NOT BETWEEN 1 AND 2000
       OR NOT EXISTS (SELECT 1 FROM receipt_documents WHERE context_id=1 AND receipt_id=r.id) THEN
     RAISE EXCEPTION 'Specific allocation identity, count and original document required' USING ERRCODE='23514'; END IF;
   IF NEW.kind IN ('locate','resolve') THEN
     SELECT coalesce(sum(s.quantidade),0) INTO free_units FROM stock s WHERE s.context_id=1
       AND (s.artigo,s.lote,s.carga,s.stacked)=(l.artigo,l.lote,r.code,d.stacked) AND s.local=observed;
     IF units<>NEW.quantity OR free_units<>0 OR EXISTS (SELECT 1 FROM pending_allocations other
          WHERE other.context_id=1 AND other.receipt_line_id=l.id AND other.id<>a.id)
        OR EXISTS (SELECT 1 FROM dispatch_picks p JOIN dispatch_lines dl ON dl.context_id=p.context_id AND dl.id=p.line_id
          JOIN dispatch_orders o ON o.context_id=dl.context_id AND o.id=dl.order_id WHERE p.context_id=1 AND o.status='confirmed'
          AND (dl.artigo,dl.lote,p.carga,dl.stacked)=(l.artigo,l.lote,r.code,d.stacked)) THEN
       RAISE EXCEPTION 'Ambiguous physical or commercial allocation origin' USING ERRCODE='23514'; END IF;
   END IF;
 END IF;
 IF NEW.kind='resolve' AND (blocked IS DISTINCT FROM NEW.occurrence_id OR NOT EXISTS (
   SELECT 1 FROM receipt_corrections c WHERE c.id=NEW.occurrence_id AND c.stock_id IS NULL
     AND c.quantity=NEW.quantity AND NEW.quantity=a.quantidade AND a.quantidade=l.quantidade
     AND NEW.source_pending=a.pending_id AND NOT EXISTS (
       SELECT 1 FROM putaways p WHERE p.context_id=1 AND p.line_id=l.id AND p.status='confirmed')
 )) THEN RAISE EXCEPTION 'Occurrence also requires proof outside this assignment' USING ERRCODE='23514'; END IF;
 IF NEW.kind='release' THEN
   SELECT id,quantidade INTO NEW.credited_stock_id,NEW.credit_before FROM stock
     WHERE context_id=1 AND (artigo,lote,carga,local,stacked)=(l.artigo,l.lote,r.code,NEW.source,d.stacked);
   IF NOT FOUND THEN
     INSERT INTO stock(context_id,artigo,lote,carga,local,stacked,quantidade)
       VALUES(1,l.artigo,l.lote,r.code,NEW.source,d.stacked,0) RETURNING id,quantidade INTO NEW.credited_stock_id,NEW.credit_before;
   END IF;
   IF NEW.credit_before::bigint+NEW.quantity>2147483647 THEN
     RAISE EXCEPTION 'Released allocation exceeds stock capacity' USING ERRCODE='23514'; END IF;
 ELSIF NEW.credited_stock_id IS NOT NULL OR NEW.credit_before IS NOT NULL THEN
   RAISE EXCEPTION 'Only an audited release can credit stock' USING ERRCODE='23514';
 END IF;
 NEW.created_at:=timezone('UTC',clock_timestamp());
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_allocation_guard BEFORE INSERT ON iberbag_allocation_events
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_allocation_guard();
CREATE TRIGGER iberbag_allocation_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON iberbag_allocation_events
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();

CREATE FUNCTION ddn_iberbag_allocation_effects() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE rack integer; stock_id integer; loc text;
BEGIN
 IF NEW.kind='release' THEN
   UPDATE stock SET quantidade=NEW.credit_before+NEW.quantity
   WHERE context_id=1 AND id=NEW.credited_stock_id AND quantidade=NEW.credit_before
   RETURNING id INTO stock_id;
   IF NOT FOUND THEN RAISE EXCEPTION 'Allocation credit did not match owned stock' USING ERRCODE='23514'; END IF;
 END IF;
 IF NEW.kind IN ('move','release','collect') AND NEW.source<>'Chão' THEN
   SELECT physical_id INTO rack FROM physical_location_access pa JOIN physical_locations h ON h.id=pa.physical_id
     WHERE pa.context_id=1 AND h.label=NEW.source;
   IF rack IS NULL THEN RAISE EXCEPTION 'Missing source rack' USING ERRCODE='23514'; END IF;
   INSERT INTO physical_location_events(context_id,physical_id,kind,ref_id,stock_id,actor_id,reason,created_at)
   VALUES(1,rack,CASE WHEN NEW.kind='release' THEN 'allocation_stock' ELSE 'allocation_out' END,
          NEW.id,stock_id,NEW.actor_id,NEW.reason,NEW.created_at);
 END IF;
 IF NEW.kind IN ('locate','move') AND NEW.destination<>'Chão' THEN
   SELECT physical_id INTO rack FROM physical_location_access pa JOIN physical_locations h ON h.id=pa.physical_id
     WHERE pa.context_id=1 AND h.label=NEW.destination;
   IF rack IS NULL THEN RAISE EXCEPTION 'Missing destination rack' USING ERRCODE='23514'; END IF;
   INSERT INTO physical_location_events(context_id,physical_id,kind,ref_id,actor_id,reason,created_at)
   VALUES(1,rack,'allocation_in',NEW.id,NEW.actor_id,NEW.reason,NEW.created_at);
 END IF;
 FOR loc IN SELECT DISTINCT x FROM unnest(ARRAY[NEW.source,NEW.destination]) x WHERE x='Chão' LOOP
   INSERT INTO location_clocks(context_id,local,version) VALUES(1,loc,1)
     ON CONFLICT(context_id,local) DO UPDATE SET version=location_clocks.version+1;
 END LOOP;
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_allocation_effects AFTER INSERT ON iberbag_allocation_events
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_allocation_effects();

CREATE FUNCTION ddn_iberbag_receive_allocation() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 -- Reconciled legacy imports load the receipt as draft, then restore its original status.
 IF NEW.context_id<>1 OR NOT EXISTS (
   SELECT 1 FROM receipt_lines l JOIN receipts r ON r.context_id=l.context_id AND r.id=l.receipt_id
   WHERE l.context_id=1 AND l.id=NEW.receipt_line_id AND r.status='confirmed'
 ) THEN RETURN NEW; END IF;
 INSERT INTO iberbag_allocation_events(context_id,allocation_id,kind,source_pending,target_pending,source,destination,
   quantity,previous_id,source_clock,target_clock,request_key,reviewed_digest,actor_id,reason,evidence,created_at)
 VALUES(1,NEW.id,'receive',NEW.pending_id,NEW.pending_id,'','Chão',NEW.quantidade,0,0,
   coalesce((SELECT version FROM location_clocks WHERE context_id=1 AND local='Chão'),0),'receipt:'||NEW.id,'',
   (SELECT id FROM users WHERE username=NEW.actor AND active),'Material separado na receção conforme atribuição confirmada.','{}',NEW.created_at);
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_receive_allocation AFTER INSERT ON pending_allocations
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_receive_allocation();

CREATE FUNCTION ddn_iberbag_legacy_allocation_collection() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NEW.context_id=1 THEN
   IF current_user=pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid=TG_RELID)) AND EXISTS (
       SELECT 1 FROM pending_allocations a JOIN receipt_lines l ON l.context_id=a.context_id AND l.id=a.receipt_line_id
       JOIN receipts r ON r.context_id=l.context_id AND r.id=l.receipt_id
       WHERE a.context_id=1 AND a.id=NEW.allocation_id AND r.status='draft'
   ) THEN RETURN NEW; END IF;
   RAISE EXCEPTION 'Iberbag allocation collections require a reviewed physical position' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_legacy_allocation_collection BEFORE INSERT ON allocation_collections
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_legacy_allocation_collection();

REVOKE ALL ON FUNCTION ddn_iberbag_pending_balance(integer,integer),ddn_iberbag_allocation_positions(integer),
 ddn_iberbag_allocation_guard(),ddn_iberbag_allocation_effects(),ddn_iberbag_receive_allocation(),
 ddn_iberbag_legacy_allocation_collection() FROM PUBLIC;
CREATE FUNCTION ddn_iberbag_discount_proof_guard() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE pick dispatch_picks; line dispatch_lines; ord dispatch_orders; s stock; observed jsonb;
BEGIN
 IF NEW.context_id<>1 OR current_setting('transaction_isolation')<>'read committed' OR NOT EXISTS (
    SELECT 1 FROM storage_contexts WHERE id=1 AND active AND client_id=1 AND warehouse_id=1
 ) THEN RAISE EXCEPTION 'Invalid commercial proof context' USING ERRCODE='23514'; END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 SELECT * INTO pick FROM dispatch_picks WHERE context_id=1 AND id=NEW.pick_id;
 SELECT * INTO line FROM dispatch_lines WHERE context_id=1 AND id=pick.line_id;
 SELECT * INTO ord FROM dispatch_orders WHERE context_id=1 AND id=line.order_id;
 SELECT * INTO s FROM stock WHERE context_id=1 AND id=pick.stock_id;
 observed:=NEW.evidence::jsonb;
 IF NOT EXISTS (SELECT 1 FROM users WHERE id=NEW.actor_id AND role='admin' AND active)
    OR NEW.reviewed_digest !~ '^[a-f0-9]{64}$' OR NEW.request_key !~ '^[a-f0-9]{32}$'
    OR length(btrim(NEW.reason)) NOT BETWEEN 1 AND 2000
    OR ord.status IS DISTINCT FROM 'confirmed' OR NOT ord.office OR s.id IS NULL OR s.quantidade<>0
    OR (s.artigo,s.lote,s.carga,s.local,s.stacked) IS DISTINCT FROM (line.artigo,line.lote,pick.carga,pick.local,line.stacked)
    OR (observed->>'article',observed->>'lot',observed->>'load',observed->>'position',observed->>'stacked',observed->>'quantity')
       IS DISTINCT FROM (s.artigo,s.lote,s.carga,s.local,s.stacked::text,pick.quantidade::text)
    OR coalesce(length(btrim(observed->>'reference')),0) NOT BETWEEN 1 AND 2000
    OR NEW.position_clock<>coalesce((SELECT version FROM location_clocks WHERE context_id=1 AND local=pick.local),0)
    OR NOT EXISTS (SELECT 1 FROM locations WHERE context_id=1 AND codigo=pick.local AND active)
    OR NOT EXISTS (SELECT 1 FROM dispatch_documents WHERE context_id=1 AND order_id=ord.id AND sha256=NEW.document_sha256)
    OR EXISTS (SELECT 1 FROM preparation_completions WHERE context_id=1 AND order_id=ord.id)
    OR EXISTS (SELECT 1 FROM preparation_compensations WHERE context_id=1 AND order_id=ord.id)
    OR EXISTS (SELECT 1 FROM iberbag_loading_events WHERE context_id=1 AND order_id=ord.id AND kind IN ('loaded','reopened'))
    OR EXISTS (SELECT 1 FROM iberbag_pick_collections WHERE context_id=1 AND pick_id=pick.id)
    OR EXISTS (SELECT 1 FROM stock incident_stock WHERE incident_stock.context_id=1 AND incident_stock.quantidade>0
       AND incident_stock.local=pick.local AND (pick.local<>'Chão' OR
       (incident_stock.artigo,incident_stock.lote,incident_stock.carga,incident_stock.stacked)=(s.artigo,s.lote,s.carga,s.stacked)))
    OR EXISTS (SELECT 1 FROM dispatch_picks fx JOIN dispatch_lines fl ON fl.context_id=fx.context_id AND fl.id=fx.line_id
       JOIN dispatch_orders fo ON fo.context_id=fl.context_id AND fo.id=fl.order_id
       WHERE fx.context_id=1 AND fo.status='confirmed' AND fx.id<>pick.id
         AND (fl.artigo,fl.lote,fx.carga,fl.stacked)=(s.artigo,s.lote,s.carga,s.stacked))
    OR EXISTS (SELECT 1 FROM pending_allocations a JOIN receipt_lines l ON l.context_id=a.context_id AND l.id=a.receipt_line_id
       JOIN receipts r ON r.context_id=l.context_id AND r.id=l.receipt_id
       WHERE a.context_id=1 AND (l.artigo,l.lote,r.code)=(s.artigo,s.lote,s.carga))
    OR EXISTS (SELECT 1 FROM physical_locations loc JOIN physical_location_access pa ON pa.physical_id=loc.id
       JOIN physical_location_state st ON st.physical_id=loc.id
       WHERE pa.context_id=1 AND loc.label=pick.local AND (st.state,st.source_kind,st.source_id,st.stock_id,st.context_id)
         IS DISTINCT FROM ('awaiting_collection','dispatch',ord.id,pick.stock_id,1)) THEN
   RAISE EXCEPTION 'Discounted material requires current and unique original dispatch proof' USING ERRCODE='23514';
 END IF;
 IF (NEW.incident_id IS NULL)=(NEW.occurrence_id IS NULL) OR
    (NEW.incident_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM stock_incidents WHERE context_id=1 AND id=NEW.incident_id
        AND pick_id=pick.id AND status IN ('open','resolved') AND quantidade<=pick.quantidade
        AND NOT EXISTS (SELECT 1 FROM iberbag_pick_proofs p WHERE p.context_id=1 AND p.incident_id=NEW.incident_id))) OR
    (NEW.occurrence_id IS NOT NULL AND NOT EXISTS (
      SELECT 1 FROM receipt_corrections c JOIN receipt_lines l ON l.context_id=c.context_id AND l.id=c.line_id
      JOIN receipts r ON r.context_id=l.context_id AND r.id=l.receipt_id
      WHERE c.context_id=1 AND c.id=NEW.occurrence_id AND c.kind='occurrence'
        AND (l.artigo,l.lote,r.code)=(s.artigo,s.lote,s.carga)
        AND c.stock_id IS NOT DISTINCT FROM s.id AND c.quantity=pick.quantidade
        AND NOT EXISTS (SELECT 1 FROM receipt_occurrence_proofs p WHERE p.context_id=1 AND p.occurrence_id=c.id)
        AND NOT EXISTS (SELECT 1 FROM iberbag_allocation_events e WHERE e.occurrence_id=c.id)
    )) THEN RAISE EXCEPTION 'Proof does not identify this occurrence and discounted material' USING ERRCODE='23514'; END IF;
 NEW.inherited_resolution:=EXISTS (SELECT 1 FROM stock_incidents WHERE context_id=1 AND id=NEW.incident_id AND status='resolved');
 NEW.created_at:=timezone('UTC',clock_timestamp());
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_discount_proof_guard BEFORE INSERT ON iberbag_discount_proofs
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_discount_proof_guard();
CREATE TRIGGER iberbag_discount_proofs_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON iberbag_discount_proofs
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();

CREATE FUNCTION ddn_iberbag_discount_incident_resolution() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NEW.context_id=1 AND OLD.pick_id IS NOT NULL AND OLD.status='open' AND NEW.status='resolved' AND EXISTS (
    SELECT 1 FROM dispatch_picks p JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
    JOIN dispatch_orders o ON o.context_id=l.context_id AND o.id=l.order_id
    WHERE p.context_id=1 AND p.id=OLD.pick_id AND o.status='confirmed' AND o.office
 ) AND NOT EXISTS (SELECT 1 FROM iberbag_discount_proofs p WHERE p.incident_id=OLD.id)
   AND NOT EXISTS (SELECT 1 FROM iberbag_pick_proofs p WHERE p.context_id=1 AND p.incident_id=OLD.id) THEN
   RAISE EXCEPTION 'Discounted stock incident requires specific immutable proof' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER iberbag_discount_incident_resolution AFTER UPDATE OF status ON stock_incidents
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_discount_incident_resolution();
CREATE FUNCTION ddn_iberbag_discount_proof_complete() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NEW.incident_id IS NOT NULL AND NOT EXISTS (
   SELECT 1 FROM stock_incidents i JOIN users u ON u.id=NEW.actor_id
   WHERE i.context_id=1 AND i.id=NEW.incident_id AND i.pick_id=NEW.pick_id
     AND i.status='resolved' AND ((NOT NEW.inherited_resolution AND i.resolution=NEW.reason
       AND i.resolved_by=u.username AND i.resolved_at=NEW.created_at) OR (NEW.inherited_resolution AND i.resolved_at<NEW.created_at))
 ) THEN RAISE EXCEPTION 'Discount proof and resolution must commit together' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER iberbag_discount_proof_complete AFTER INSERT ON iberbag_discount_proofs
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_discount_proof_complete();
REVOKE ALL ON FUNCTION ddn_iberbag_discount_proof_guard(), ddn_iberbag_discount_incident_resolution(),
 ddn_iberbag_discount_proof_complete() FROM PUBLIC;

CREATE FUNCTION ddn_iberbag_discount_completion_guard() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NEW.context_id<>1 OR NOT EXISTS (
    SELECT 1 FROM dispatch_orders WHERE context_id=1 AND id=NEW.order_id AND office AND status='confirmed'
 ) THEN RETURN NEW; END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 IF EXISTS (
   SELECT 1 FROM stock_incidents i JOIN dispatch_picks p ON p.context_id=i.context_id AND p.id=i.pick_id
   JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
   WHERE i.context_id=1 AND l.order_id=NEW.order_id AND (i.status='open' OR (i.status='resolved'
      AND NOT EXISTS (SELECT 1 FROM iberbag_discount_proofs pp WHERE pp.incident_id=i.id)))
 ) THEN RAISE EXCEPTION 'Legacy dispatch requires specific commercial evidence for its reported incidents' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_discount_completion_guard BEFORE INSERT ON preparation_completions
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_discount_completion_guard();
REVOKE ALL ON FUNCTION ddn_iberbag_discount_completion_guard() FROM PUBLIC;

-- SHARED RACK BRANCH
  ELSIF NEW.kind IN ('allocation_in','allocation_out','allocation_stock') THEN
    IF NEW.context_id<>1 OR NOT EXISTS (
      SELECT 1 FROM iberbag_allocation_events e WHERE e.id=NEW.ref_id AND e.actor_id=NEW.actor_id
        AND e.reason=NEW.reason AND e.created_at=NEW.created_at AND e.xmin=pg_current_xact_id()::xid
        AND ((NEW.kind='allocation_in' AND e.destination=p.label AND e.kind IN ('locate','move'))
             OR (NEW.kind='allocation_out' AND e.source=p.label AND e.kind IN ('move','collect'))
             OR (NEW.kind='allocation_stock' AND e.source=p.label AND e.kind='release'))
    ) THEN RAISE EXCEPTION 'Rack requires allocation event in the same transaction' USING ERRCODE='23514'; END IF;
    IF NEW.kind='allocation_in' THEN
      IF h.state<>'free' OR NEW.stock_id IS NOT NULL THEN
        RAISE EXCEPTION 'Allocated pallet requires a free shared rack' USING ERRCODE='23514'; END IF;
      n.state:='pending_putaway';n.context_id:=1;n.source_kind:='iberbag_allocation';
      SELECT allocation_id INTO n.source_id FROM iberbag_allocation_events WHERE id=NEW.ref_id;
    ELSE
      IF h.state<>'pending_putaway' OR h.source_kind<>'iberbag_allocation' OR h.context_id<>1
          OR h.source_id IS DISTINCT FROM (SELECT allocation_id FROM iberbag_allocation_events WHERE id=NEW.ref_id) THEN
        RAISE EXCEPTION 'Rack holds another physical pallet' USING ERRCODE='23514'; END IF;
      IF NEW.kind='allocation_stock' THEN
        SELECT * INTO stk FROM stock WHERE id=NEW.stock_id AND context_id=1 AND local=p.label AND quantidade=1;
        IF NOT FOUND THEN RAISE EXCEPTION 'Missing stock restored by allocation release' USING ERRCODE='23514'; END IF;
        n.state:='occupied';n.stock_id:=stk.id;n.source_kind:='stock';n.source_id:=stk.id;
      ELSE
        IF NEW.stock_id IS NOT NULL THEN RAISE EXCEPTION 'Allocation movement cannot release stock' USING ERRCODE='23514'; END IF;
        n.state:='free';n.context_id:=NULL;n.stock_id:=NULL;n.source_kind:=NULL;n.source_id:=NULL;
      END IF;
    END IF;
