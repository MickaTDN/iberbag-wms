CREATE FUNCTION ddn_iberbag_revision_groups(shipment integer)
RETURNS TABLE(group_key text,line_id integer,stock_id integer,quantity bigint,lot text,load text,location text,collected boolean)
LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 WITH ledger AS (
   SELECT m.* FROM iberbag_dispatch_moves m JOIN iberbag_dispatch_revisions r ON r.id=m.revision_id
   WHERE r.context_id=1 AND r.order_id=shipment
 ), changes AS (
   SELECT m.group_key,
     sum(m.quantity) FILTER (WHERE m.kind IN ('return','missing')) AS removed,
     bool_or(m.kind='collect') AS gathered FROM ledger m GROUP BY m.group_key
 ), original AS (
   SELECT 'p:'||p.id,l.id,p.stock_id,p.quantidade,l.lote,p.carga,p.local,c.id IS NOT NULL
   FROM dispatch_picks p JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
   LEFT JOIN iberbag_pick_collections c ON c.context_id=p.context_id AND c.pick_id=p.id
   WHERE p.context_id=1 AND l.order_id=shipment
   UNION ALL
   SELECT 'm:'||m.id,m.line_id,m.stock_id,m.quantity,m.lot,m.load,m.location,false
   FROM ledger m WHERE m.kind='add'
 )
 SELECT b.key,b.line_id,b.stock_id,b.qty-coalesce(c.removed,0),b.lot,b.load,b.location,
        b.collected OR coalesce(c.gathered,false)
 FROM original b(key,line_id,stock_id,qty,lot,load,location,collected)
 LEFT JOIN changes c ON c.group_key=b.key WHERE b.qty>coalesce(c.removed,0)
$$;

CREATE FUNCTION ddn_iberbag_revision_open(shipment integer)
RETURNS TABLE(group_key text, incident_id integer, report_id integer, quantity integer)
LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 WITH ledger AS (
   SELECT m.* FROM iberbag_dispatch_moves m JOIN iberbag_dispatch_revisions r ON r.id=m.revision_id
   WHERE r.context_id=1 AND r.order_id=shipment
 )
 SELECT 'p:'||i.pick_id,i.id,NULL::integer,i.quantidade
 FROM stock_incidents i JOIN dispatch_picks p ON p.context_id=i.context_id AND p.id=i.pick_id
 JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
 WHERE i.context_id=1 AND l.order_id=shipment AND i.status='open'
 AND NOT EXISTS (SELECT 1 FROM ledger m WHERE m.incident_id=i.id AND m.kind IN ('missing','verify'))
 UNION ALL
 SELECT m.group_key,NULL::integer,m.id,m.quantity FROM ledger m WHERE m.kind='report'
 AND NOT EXISTS (SELECT 1 FROM ledger x WHERE x.report_id=m.id AND x.kind IN ('missing','verify'))
$$;

CREATE FUNCTION ddn_iberbag_revision_header_guard() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE previous iberbag_dispatch_revisions; legacy iberbag_loading_events; actor_role text; before_stage text;
BEGIN
 IF TG_RELID<>'iberbag_dispatch_revisions'::regclass OR NEW.context_id<>1
    OR current_setting('transaction_isolation')<>'read committed' THEN
   RAISE EXCEPTION 'Invalid dispatch revision context' USING ERRCODE='23514'; END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 SELECT role INTO actor_role FROM users WHERE id=NEW.actor_id AND active;
 SELECT * INTO previous FROM iberbag_dispatch_revisions WHERE order_id=NEW.order_id ORDER BY id DESC LIMIT 1;
 SELECT * INTO legacy FROM iberbag_loading_events WHERE context_id=1 AND order_id=NEW.order_id ORDER BY id DESC LIMIT 1;
 before_stage:=coalesce(previous.stage,legacy.kind);
 IF actor_role IS NULL OR legacy.id IS NULL OR (NEW.kind IN ('revise','partial','cancel','reopen','verify') AND actor_role<>'admin')
    OR NEW.legacy_version<>legacy.id OR NEW.previous_id<>coalesce(previous.id,0)
    OR length(btrim(NEW.reason)) NOT BETWEEN 1 AND 2000 OR NEW.digest !~ '^[a-f0-9]{64}$' OR NEW.request_key !~ '^[a-f0-9]{32}$'
    OR NEW.kind NOT IN ('revise','partial','cancel','reopen','loaded','collect','report','verify')
    OR NOT EXISTS (SELECT 1 FROM dispatch_orders o JOIN dispatch_documents d ON d.context_id=o.context_id AND d.order_id=o.id
         WHERE o.context_id=1 AND o.id=NEW.order_id AND o.status='confirmed' AND o.office)
    OR EXISTS (SELECT 1 FROM preparation_compensations WHERE context_id=1 AND order_id=NEW.order_id)
    OR NOT EXISTS (SELECT 1 FROM storage_contexts WHERE id=1 AND active AND client_id=1 AND warehouse_id=1)
    OR (NEW.kind='reopen' AND (before_stage<>'loaded' OR (NEW.command::jsonb->>'physical') IS DISTINCT FROM 'true'))
    OR (NEW.kind<>'reopen' AND before_stage NOT IN ('confirmed','reopened'))
    OR (NEW.kind IN ('loaded','partial') AND (NEW.command::jsonb->>'physical') IS DISTINCT FROM 'true')
    OR NEW.stage IS DISTINCT FROM (CASE WHEN NEW.kind='cancel' THEN 'cancelled' WHEN NEW.kind='reopen' THEN 'reopened'
         WHEN NEW.kind IN ('loaded','partial') THEN 'loaded' ELSE before_stage END) THEN
   RAISE EXCEPTION 'Invalid dispatch revision, author or loading state' USING ERRCODE='23514'; END IF;
 IF NEW.kind IN ('revise','partial','cancel','loaded') THEN
   IF NEW.pdf IS NULL OR substring(NEW.pdf from 1 for 5)<>decode('255044462d','hex')
      OR NEW.sha256 IS DISTINCT FROM encode(sha256(NEW.pdf),'hex')
      OR NEW.number IS DISTINCT FROM (SELECT coalesce(max(number),0)+1 FROM iberbag_dispatch_revisions WHERE order_id=NEW.order_id) THEN
     RAISE EXCEPTION 'Revision requires a complete numbered document' USING ERRCODE='23514'; END IF;
 ELSIF NEW.number IS NOT NULL OR NEW.pdf IS NOT NULL OR NEW.sha256 IS NOT NULL THEN
   RAISE EXCEPTION 'Unexpected revision document' USING ERRCODE='23514';
 END IF;
 NEW.created_at:=timezone('UTC',clock_timestamp());
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_dispatch_revision_guard BEFORE INSERT ON iberbag_dispatch_revisions
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_revision_header_guard();

CREATE FUNCTION ddn_iberbag_revision_lot(candidate text) RETURNS text
LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 WITH decision AS (
   SELECT artigo FROM lot_resolutions WHERE context_id=1 AND lote=candidate ORDER BY id DESC LIMIT 1
 ), history AS (
   SELECT artigo FROM stock WHERE context_id=1 AND lote=candidate
   UNION SELECT l.artigo FROM receipt_lines l JOIN receipts r ON r.context_id=l.context_id AND r.id=l.receipt_id
     WHERE l.context_id=1 AND l.lote=candidate AND r.status='confirmed'
   UNION SELECT l.artigo FROM dispatch_lines l JOIN dispatch_orders o ON o.context_id=l.context_id AND o.id=l.order_id
     WHERE l.context_id=1 AND l.lote=candidate AND o.status='confirmed'
   UNION SELECT artigo FROM stock_transfers WHERE context_id=1 AND lote=candidate AND status='confirmed'
 )
 SELECT CASE WHEN EXISTS (SELECT 1 FROM decision)
             THEN (SELECT d.artigo FROM decision d WHERE NOT EXISTS (
                       SELECT 1 FROM stock WHERE context_id=1 AND lote=candidate AND quantidade>0 AND artigo<>d.artigo))
             ELSE (SELECT min(artigo) FROM history HAVING count(*)=1) END
$$;

CREATE FUNCTION ddn_iberbag_revision_move_guard() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE r iberbag_dispatch_revisions; l dispatch_lines; s stock; target stock; g record; first_stock integer; eligible bigint;
BEGIN
 IF TG_RELID<>'iberbag_dispatch_moves'::regclass OR NEW.context_id<>1 OR NEW.quantity<=0 THEN
   RAISE EXCEPTION 'Invalid revision movement transaction' USING ERRCODE='23514'; END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 SELECT * INTO r FROM iberbag_dispatch_revisions WHERE id=NEW.revision_id AND context_id=1 AND xmin=pg_current_xact_id()::xid;
 SELECT * INTO l FROM dispatch_lines WHERE context_id=1 AND id=NEW.line_id AND order_id=r.order_id;
 SELECT * INTO s FROM stock WHERE context_id=1 AND id=NEW.stock_id;
 IF r.id IS NULL OR l.id IS NULL OR s.id IS NULL OR (s.artigo,s.lote,s.carga,s.local,s.stacked)
       IS DISTINCT FROM (l.artigo,NEW.lot,NEW.load,NEW.location,l.stacked)
    OR (r.kind='collect')<>(NEW.kind='collect') OR (r.kind='report')<>(NEW.kind='report')
    OR (r.kind='verify')<>(NEW.kind='verify')
    OR (r.kind NOT IN ('report','collect','revise','partial','cancel','verify'))
    OR (r.kind IN ('partial','cancel') AND NEW.kind='add')
    OR (NEW.kind='return')<>(NEW.credit_stock_id IS NOT NULL)
    OR (NEW.pending_lot IS NOT NULL)<>(NEW.kind='missing' AND NEW.outcome='pending')
    OR (NEW.kind NOT IN ('missing','verify') AND (NEW.incident_id IS NOT NULL OR NEW.report_id IS NOT NULL OR NEW.outcome<>'')) THEN
   RAISE EXCEPTION 'Invalid dispatch movement identity or revision' USING ERRCODE='23514'; END IF;
 IF NEW.kind='add' THEN
   -- Exclude credits within the revision: only stock available before the
   -- office decision can satisfy the supplemental FIFO demand.
   WITH candidates AS (
     SELECT v.id, ca.entrada, ca.id AS load_id,
       v.quantidade-coalesce((SELECT sum(m.quantity) FROM iberbag_dispatch_moves m
         WHERE m.revision_id=r.id AND m.kind='return' AND m.credit_stock_id=v.id),0) AS balance
     FROM stock v LEFT JOIN cargas ca ON ca.context_id=v.context_id AND ca.codigo=v.carga
     WHERE v.context_id=1 AND (v.artigo,v.lote,v.stacked)=(l.artigo,NEW.lot,l.stacked) AND v.quantidade>0
       AND NOT EXISTS (
         SELECT 1 FROM stock_incidents i JOIN dispatch_picks p ON p.context_id=i.context_id AND p.id=i.pick_id
           JOIN dispatch_lines dl ON dl.context_id=p.context_id AND dl.id=p.line_id
           JOIN iberbag_loading_events e ON e.context_id=dl.context_id AND e.order_id=dl.order_id AND e.kind='confirmed'
          WHERE i.context_id=1 AND i.status='open' AND p.stock_id=v.id)
       AND NOT EXISTS (
         SELECT 1 FROM receipt_corrections e JOIN receipt_lines rl ON rl.context_id=e.context_id AND rl.id=e.line_id
           JOIN receipts h ON h.context_id=rl.context_id AND h.id=rl.receipt_id
         WHERE e.context_id=1 AND e.kind='occurrence'
           AND (e.stock_id=v.id OR (e.stock_id IS NULL AND (h.code,rl.artigo,rl.lote)=(v.carga,v.artigo,v.lote)
             AND (rl.received_stacked=v.stacked OR EXISTS (SELECT 1 FROM putaways p
               WHERE p.context_id=1 AND p.line_id=rl.id AND p.stock_id=v.id AND p.status='confirmed'))))
           AND NOT EXISTS (SELECT 1 FROM receipt_occurrence_resolutions z WHERE z.context_id=1 AND z.occurrence_id=e.id)
           AND NOT EXISTS (SELECT 1 FROM iberbag_allocation_events z WHERE z.context_id=1 AND z.occurrence_id=e.id)
           AND NOT EXISTS (SELECT 1 FROM iberbag_discount_proofs z WHERE z.context_id=1 AND z.occurrence_id=e.id))
   )
   SELECT v.id,v.balance INTO first_stock,eligible FROM candidates v
   WHERE v.balance>0 ORDER BY v.entrada NULLS FIRST,v.load_id,v.id LIMIT 1;
   IF NEW.group_key<>'' OR NEW.collected OR NEW.observed_location<>'' OR s.quantidade<NEW.quantity
      OR first_stock IS DISTINCT FROM NEW.stock_id OR eligible<NEW.quantity
      OR ddn_iberbag_revision_lot(NEW.lot) IS DISTINCT FROM l.artigo
      OR NOT EXISTS (SELECT 1 FROM cargas WHERE context_id=1 AND codigo=NEW.load AND entrada IS NOT NULL)
      OR EXISTS (SELECT 1 FROM dispatch_lines x JOIN dispatch_orders o ON o.context_id=x.context_id AND o.id=x.order_id
                 WHERE x.context_id=1 AND (x.artigo,x.lote,x.stacked)=(l.artigo,s.lote,l.stacked)
                   AND o.status IN ('ready','checked','blocked'))
      OR NOT EXISTS (SELECT 1 FROM locations loc WHERE loc.context_id=1 AND loc.codigo=NEW.location AND loc.active
          AND (loc.codigo='Chão' OR (loc.capacidade=1 AND NOT l.stacked AND NEW.quantity=1 AND EXISTS (
              SELECT 1 FROM physical_locations f JOIN physical_location_access a ON a.physical_id=f.id
               WHERE a.context_id=1 AND f.label=loc.codigo)))) THEN
     RAISE EXCEPTION 'Supplemental pick exceeds available stock, reservation or rack capacity' USING ERRCODE='23514'; END IF;
   RETURN NEW;
 END IF;
 SELECT * INTO g FROM ddn_iberbag_revision_groups(r.order_id) x WHERE x.group_key=NEW.group_key;
 IF NOT FOUND OR (g.line_id,g.stock_id,g.lot,g.load,g.location,g.collected)
       IS DISTINCT FROM (NEW.line_id,NEW.stock_id,NEW.lot,NEW.load,NEW.location,NEW.collected)
    OR NEW.quantity>g.quantity THEN RAISE EXCEPTION 'Physical group was superseded or quantity exceeded' USING ERRCODE='23514'; END IF;
 IF NEW.kind='report' THEN
   IF EXISTS (SELECT 1 FROM ddn_iberbag_revision_open(r.order_id) x WHERE x.group_key=NEW.group_key)
      OR (NEW.collected AND r.stage<>'reopened') THEN
     RAISE EXCEPTION 'Divergence requires an active group without prior open report' USING ERRCODE='23514'; END IF;
 ELSIF NEW.kind IN ('missing','verify') THEN
   IF (NEW.kind='missing' AND NEW.outcome NOT IN ('pending','cancel','replace'))
      OR (NEW.kind='verify' AND (NEW.collected OR NEW.outcome<>''))
      OR length(btrim(NEW.evidence)) NOT BETWEEN 1 AND 2000
      OR (NEW.outcome='pending' AND (ddn_iberbag_revision_lot(NEW.pending_lot) IS DISTINCT FROM l.artigo
           OR NOT EXISTS (SELECT 1 FROM jsonb_array_elements(r.command::jsonb->'moves') c
                          WHERE c->>'group'=NEW.group_key AND c->>'pending_lot'=NEW.pending_lot
                          AND c->>'kind'='missing' AND c->>'outcome'='pending')))
      OR NEW.observed_location<>NEW.location OR (NEW.incident_id IS NULL)=(NEW.report_id IS NULL)
      OR NOT EXISTS (SELECT 1 FROM ddn_iberbag_revision_open(r.order_id) x WHERE x.group_key=NEW.group_key
           AND (x.incident_id,x.report_id,x.quantity) IS NOT DISTINCT FROM (NEW.incident_id,NEW.report_id,NEW.quantity))
      OR (r.kind IN ('partial','cancel') AND NEW.outcome='replace') OR (r.kind='cancel' AND NEW.outcome<>'cancel') THEN
     RAISE EXCEPTION 'Missing stock requires the original open divergence and explicit disposition' USING ERRCODE='23514'; END IF;
 ELSE
   IF EXISTS (SELECT 1 FROM ddn_iberbag_revision_open(r.order_id) x WHERE x.group_key=NEW.group_key) THEN
     RAISE EXCEPTION 'Physical divergence still open' USING ERRCODE='23514'; END IF;
   IF NEW.kind='collect' AND (NEW.collected OR NEW.quantity<>g.quantity OR NEW.observed_location<>NEW.location) THEN
     RAISE EXCEPTION 'Only the current entire uncollected group can be collected' USING ERRCODE='23514'; END IF;
   IF NEW.kind='return' THEN
     SELECT * INTO target FROM stock WHERE context_id=1 AND id=NEW.credit_stock_id;
     IF length(btrim(NEW.evidence)) NOT BETWEEN 1 AND 2000 OR target.id IS NULL
        OR (target.artigo,target.lote,target.carga,target.local,target.stacked) IS DISTINCT FROM
           (l.artigo,NEW.lot,NEW.load,NEW.observed_location,l.stacked)
        OR (NOT NEW.collected AND NEW.observed_location<>NEW.location)
        OR NOT EXISTS (SELECT 1 FROM locations loc WHERE loc.context_id=1 AND loc.codigo=target.local AND loc.active
            AND (loc.codigo='Chão' OR (loc.capacidade=1 AND NOT l.stacked AND NEW.quantity=1 AND target.quantidade=0
                AND EXISTS (SELECT 1 FROM physical_locations f JOIN physical_location_access a ON a.physical_id=f.id
                    WHERE a.context_id=1 AND f.label=loc.codigo)))) THEN
       RAISE EXCEPTION 'Return requires proven actual putaway and original identity' USING ERRCODE='23514'; END IF;
   END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_dispatch_move_guard BEFORE INSERT ON iberbag_dispatch_moves
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_revision_move_guard();

CREATE FUNCTION ddn_iberbag_revision_move_effect() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE r iberbag_dispatch_revisions; rack integer; local_code text; actor_name text; physical_kind text;
BEGIN
 SELECT * INTO r FROM iberbag_dispatch_revisions WHERE context_id=1 AND id=NEW.revision_id;
 SELECT username INTO actor_name FROM users WHERE id=r.actor_id;
 IF NEW.kind='add' THEN
   UPDATE stock SET quantidade=quantidade-NEW.quantity WHERE context_id=1 AND id=NEW.stock_id AND quantidade>=NEW.quantity;
   IF NOT FOUND THEN RAISE EXCEPTION 'Concurrent stock debit' USING ERRCODE='23514'; END IF;
 ELSIF NEW.kind='return' THEN
   UPDATE stock SET quantidade=quantidade+NEW.quantity WHERE context_id=1 AND id=NEW.credit_stock_id;
   IF NOT FOUND THEN RAISE EXCEPTION 'Missing proved return destination' USING ERRCODE='23514'; END IF;
 ELSIF NEW.kind='missing' AND NEW.outcome='pending' THEN
   INSERT INTO customer_pending(context_id,line_id,quantidade,created_at,actor,revision_move_id)
   VALUES(1,NEW.line_id,NEW.quantity,r.created_at,actor_name,NEW.id);
 END IF;
 local_code:=CASE WHEN NEW.kind='return' THEN NEW.observed_location ELSE NEW.location END;
 physical_kind:=CASE WHEN NEW.kind='add' THEN 'revision_pick' WHEN NEW.kind='return' THEN 'revision_return'
                      WHEN NEW.kind IN ('collect','missing') AND NOT NEW.collected THEN 'revision_release' END;
 SELECT f.id INTO rack FROM physical_locations f JOIN physical_location_access a ON a.physical_id=f.id
 WHERE a.context_id=1 AND f.label=local_code;
 IF rack IS NOT NULL AND physical_kind IS NOT NULL THEN
   INSERT INTO physical_location_events(context_id,physical_id,kind,ref_id,stock_id,actor_id,reason,created_at)
   VALUES(1,rack,physical_kind,NEW.id,coalesce(NEW.credit_stock_id,NEW.stock_id),r.actor_id,r.reason,r.created_at);
 ELSE
   INSERT INTO location_clocks(context_id,local,version) VALUES(1,local_code,1)
   ON CONFLICT(context_id,local) DO UPDATE SET version=location_clocks.version+1;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_dispatch_move_effect AFTER INSERT ON iberbag_dispatch_moves
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_revision_move_effect();

CREATE FUNCTION ddn_iberbag_revision_complete() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF (NEW.kind IN ('revise','partial','collect','report','verify') AND NOT EXISTS (
     SELECT 1 FROM iberbag_dispatch_moves WHERE revision_id=NEW.id
 )) OR (NEW.kind IN ('collect','report','verify') AND (SELECT count(*) FROM iberbag_dispatch_moves WHERE revision_id=NEW.id)<>1)
 OR (NEW.kind='partial' AND NOT EXISTS (SELECT 1 FROM iberbag_dispatch_moves WHERE revision_id=NEW.id AND kind='missing'))
 OR (NEW.kind IN ('partial','loaded') AND (
   NOT EXISTS (SELECT 1 FROM ddn_iberbag_revision_groups(NEW.order_id))
   OR EXISTS (SELECT 1 FROM ddn_iberbag_revision_groups(NEW.order_id) WHERE NOT collected)
   OR EXISTS (SELECT 1 FROM ddn_iberbag_revision_open(NEW.order_id))))
 OR (NEW.kind='cancel' AND (EXISTS (SELECT 1 FROM ddn_iberbag_revision_groups(NEW.order_id))
   OR EXISTS (SELECT 1 FROM customer_pending p JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
              WHERE l.context_id=1 AND l.order_id=NEW.order_id AND (ddn_iberbag_pending_balance(1,p.id)>0 OR NOT EXISTS (
                 SELECT 1 FROM iberbag_pending_decisions d WHERE d.context_id=1 AND d.pending_id=p.id AND d.kind='cancel')))))
 OR EXISTS (
   SELECT 1 FROM iberbag_dispatch_moves m WHERE m.revision_id=NEW.id AND m.outcome='replace'
   GROUP BY m.line_id HAVING sum(m.quantity)>(SELECT coalesce(sum(a.quantity),0) FROM iberbag_dispatch_moves a
       WHERE a.revision_id=NEW.id AND a.line_id=m.line_id AND a.kind='add')
 ) OR EXISTS (
   SELECT 1 FROM iberbag_dispatch_moves m WHERE m.revision_id=NEW.id AND m.outcome='replace'
   GROUP BY m.line_id,m.lot HAVING sum(m.quantity)>(SELECT coalesce(sum(a.quantity),0) FROM iberbag_dispatch_moves a
       WHERE a.revision_id=NEW.id AND a.line_id=m.line_id AND a.kind='add' AND a.lot<>m.lot)
 ) THEN RAISE EXCEPTION 'Incomplete dispatch revision or unresolved loading balance' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER iberbag_dispatch_revision_complete AFTER INSERT ON iberbag_dispatch_revisions
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_revision_complete();
CREATE TRIGGER iberbag_dispatch_revisions_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON iberbag_dispatch_revisions
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();
CREATE TRIGGER iberbag_dispatch_moves_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON iberbag_dispatch_moves
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();
REVOKE ALL ON FUNCTION ddn_iberbag_revision_groups(integer),ddn_iberbag_revision_open(integer),
 ddn_iberbag_revision_lot(text),
 ddn_iberbag_revision_header_guard(),ddn_iberbag_revision_move_guard(),ddn_iberbag_revision_move_effect(),ddn_iberbag_revision_complete() FROM PUBLIC;
-- RACK BRANCH
  ELSIF NEW.kind IN ('revision_pick','revision_return','revision_release') THEN
    IF NEW.context_id<>1 OR NOT EXISTS (
       SELECT 1 FROM iberbag_dispatch_moves m JOIN iberbag_dispatch_revisions rev ON rev.id=m.revision_id
       WHERE m.id=NEW.ref_id AND m.context_id=1 AND m.xmin=pg_current_xact_id()::xid
         AND rev.actor_id=NEW.actor_id AND rev.reason=NEW.reason AND rev.created_at=NEW.created_at
         AND NEW.stock_id=coalesce(m.credit_stock_id,m.stock_id)
         AND ((NEW.kind='revision_pick' AND m.kind='add' AND m.location=p.label)
              OR (NEW.kind='revision_return' AND m.kind='return' AND m.observed_location=p.label)
              OR (NEW.kind='revision_release' AND m.kind IN ('collect','missing') AND NOT m.collected AND m.location=p.label))
    ) THEN RAISE EXCEPTION 'Revised rack event requires its same-transaction evidence' USING ERRCODE='23514'; END IF;
    IF NEW.kind='revision_pick' THEN
      IF h.state<>'occupied' OR h.context_id<>1 OR h.stock_id IS DISTINCT FROM NEW.stock_id
         OR EXISTS(SELECT 1 FROM stock WHERE context_id=1 AND id=NEW.stock_id AND quantidade<>0) THEN
        RAISE EXCEPTION 'Revised debit does not match rack occupancy' USING ERRCODE='23514'; END IF;
      n.state:='awaiting_collection';n.source_kind:='dispatch_revision';n.source_id:=NEW.ref_id;
    ELSE
      IF NOT EXISTS (
        SELECT 1 FROM iberbag_dispatch_moves m JOIN iberbag_dispatch_revisions rev ON rev.id=m.revision_id
        WHERE m.id=NEW.ref_id AND ((NEW.kind='revision_return' AND m.collected AND h.state='free')
          OR (h.state='awaiting_collection' AND h.context_id=1 AND h.stock_id=m.stock_id AND (
             (h.source_kind='dispatch' AND left(m.group_key,2)='p:' AND h.source_id=rev.order_id)
             OR (h.source_kind='dispatch_revision' AND m.group_key='m:'||h.source_id))))
      ) THEN RAISE EXCEPTION 'Revised proof does not match the held rack' USING ERRCODE='23514'; END IF;
      IF NEW.kind='revision_return' THEN
        IF NOT EXISTS (SELECT 1 FROM stock WHERE context_id=1 AND id=NEW.stock_id AND quantidade=1 AND local=p.label) THEN
          RAISE EXCEPTION 'Revised return has no physical stock' USING ERRCODE='23514'; END IF;
        n.state:='occupied';n.context_id:=1;n.stock_id:=NEW.stock_id;n.source_kind:='stock';n.source_id:=NEW.stock_id;
      ELSE
        n.state:='free';n.context_id:=NULL;n.stock_id:=NULL;n.source_kind:=NULL;n.source_id:=NULL;
      END IF;
    END IF;
