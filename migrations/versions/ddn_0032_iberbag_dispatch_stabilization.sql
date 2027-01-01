-- A physical release, collection, or truck-ready declaration cannot undo an
-- accounting dispatch. The original source group is meaningful at any location.
CREATE FUNCTION ddn_iberbag_committed(article text, lot text, load_code text, paired boolean,
                                       except_order integer) RETURNS boolean
LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 SELECT EXISTS (
   SELECT 1 FROM dispatch_picks p
   JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
   JOIN iberbag_loading_events e ON e.context_id=l.context_id AND e.order_id=l.order_id AND e.kind='confirmed'
   WHERE p.context_id=1 AND (l.artigo,l.lote,p.carga,l.stacked)=(article,lot,load_code,paired)
     AND l.order_id IS DISTINCT FROM except_order
     AND NOT EXISTS (SELECT 1 FROM preparation_compensations c WHERE c.context_id=1 AND c.order_id=l.order_id)
 ) OR EXISTS (
   SELECT 1 FROM pending_allocations a
   JOIN receipt_lines l ON l.context_id=a.context_id AND l.id=a.receipt_line_id
   JOIN receipts r ON r.context_id=l.context_id AND r.id=l.receipt_id
   JOIN customer_pending p ON p.context_id=a.context_id AND p.id=a.pending_id
   JOIN dispatch_lines d ON d.context_id=p.context_id AND d.id=p.line_id
   WHERE a.context_id=1 AND (l.artigo,l.lote,r.code,d.stacked)=(article,lot,load_code,paired)
 )
$$;
REVOKE ALL ON FUNCTION ddn_iberbag_committed(text,text,text,boolean,integer) FROM PUBLIC;

CREATE FUNCTION ddn_iberbag_adjustment_guard() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE compensated integer;
BEGIN
 IF NEW.context_id<>1 OR NEW.delta<=0 THEN RETURN NEW; END IF;
 IF current_setting('transaction_isolation')<>'read committed' THEN
   RAISE EXCEPTION 'Iberbag inventory adjustments require READ COMMITTED' USING ERRCODE='23514';
 END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 IF NOT ddn_iberbag_committed(NEW.artigo,NEW.lote,NEW.carga,NEW.stacked,NULL) AND NOT EXISTS (
   SELECT 1 FROM preparation_compensations c
   JOIN iberbag_loading_events e ON e.context_id=c.context_id AND e.order_id=c.order_id AND e.kind='confirmed'
   WHERE c.context_id=1 AND c.inventory_id=NEW.inventory_id
 ) THEN RETURN NEW; END IF;
 SELECT c.order_id INTO compensated
 FROM preparation_compensations c JOIN physical_inventories inv ON inv.context_id=c.context_id AND inv.id=c.inventory_id
 JOIN dispatch_documents d ON d.context_id=c.context_id AND d.order_id=c.order_id
 JOIN inventory_scopes sc ON sc.context_id=inv.context_id AND sc.inventory_id=inv.id AND sc.local=NEW.local
 JOIN inventory_counts ic ON ic.context_id=sc.context_id AND ic.scope_id=sc.id
 WHERE c.context_id=1 AND c.inventory_id=NEW.inventory_id AND inv.status='applied' AND sc.counted
   AND c.actor=inv.applied_by AND NEW.actor=c.actor AND sc.clock=(d.stock_versions::jsonb->>sc.local)::bigint
   AND NOT ic.pending AND (ic.artigo,ic.lote,ic.carga,ic.stacked,ic.quantidade)=
       (NEW.artigo,NEW.lote,NEW.carga,NEW.stacked,NEW."after")
   AND NOT EXISTS (SELECT 1 FROM iberbag_loading_events e WHERE e.context_id=1 AND e.order_id=c.order_id
                   AND e.kind IN ('loaded','reopened'))
   AND NOT EXISTS (
     SELECT 1 FROM iberbag_pick_collections col JOIN dispatch_picks p ON p.context_id=col.context_id AND p.id=col.pick_id
     JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
     WHERE col.context_id=1 AND l.order_id=c.order_id
   )
   AND NOT EXISTS (
     SELECT 1 FROM customer_pending p JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
     WHERE p.context_id=1 AND l.order_id=c.order_id
   )
   AND NEW.delta=(SELECT coalesce(sum(p.quantidade),0)
       FROM dispatch_picks p JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
       WHERE p.context_id=1 AND l.order_id=c.order_id
        AND (l.artigo,l.lote,p.carga,p.local,l.stacked)=(NEW.artigo,NEW.lote,NEW.carga,NEW.local,NEW.stacked));
 IF compensated IS NULL OR ddn_iberbag_committed(NEW.artigo,NEW.lote,NEW.carga,NEW.stacked,compensated) THEN
   RAISE EXCEPTION 'Commercially committed group cannot be credited by inventory' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER iberbag_adjustment_guard AFTER INSERT ON stock_adjustments
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_adjustment_guard();
REVOKE ALL ON FUNCTION ddn_iberbag_adjustment_guard() FROM PUBLIC;

-- Issued references live in the numbers ledger. Older office orders without
-- commercial metadata used the order reference itself as the official field.
-- Commercial customer references and draft references are not issued numbers.
CREATE FUNCTION ddn_iberbag_number_taken(code text) RETURNS boolean
LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 SELECT EXISTS (SELECT 1 FROM iberbag_dispatch_numbers n WHERE n.context_id=1 AND n.reference=code)
 OR EXISTS (
   SELECT 1 FROM dispatch_orders o JOIN storage_contexts c ON c.id=o.context_id
   WHERE c.client_id=1 AND o.status IN ('confirmed','cancelled')
     AND o.reference IN (code,replace(code,'/','-'))
     AND NOT EXISTS (SELECT 1 FROM commercial_preparations cp WHERE cp.context_id=o.context_id AND cp.order_id=o.id)
 )
$$;
REVOKE ALL ON FUNCTION ddn_iberbag_number_taken(text) FROM PUBLIC;

CREATE FUNCTION ddn_iberbag_confirmed_preparation() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 -- Maintenance owns the schema and can import already-reconciled history.
 IF current_user=pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid=TG_RELID)) THEN RETURN NEW; END IF;
 IF NEW.context_id=1 AND NEW.office AND NEW.status='confirmed' AND OLD.status<>'confirmed' AND NOT EXISTS (
   SELECT 1 FROM commercial_preparations c
   JOIN iberbag_dispatch_numbers n ON n.context_id=c.context_id AND n.order_id=c.order_id
   JOIN iberbag_loading_events e ON e.context_id=c.context_id AND e.order_id=c.order_id AND e.kind='confirmed'
   WHERE c.context_id=1 AND c.order_id=NEW.id AND c.loading_date IS NOT NULL AND n.reference=NEW.reference
 ) THEN RAISE EXCEPTION 'New office dispatch requires date, official number and accounting event' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER iberbag_confirmed_preparation AFTER UPDATE OF status ON dispatch_orders
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_confirmed_preparation();
REVOKE ALL ON FUNCTION ddn_iberbag_confirmed_preparation() FROM PUBLIC;

CREATE FUNCTION ddn_iberbag_new_incident() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE preparation integer; picked integer; stage text;
BEGIN
 IF NEW.context_id<>1 OR NEW.pick_id IS NULL THEN RETURN NEW; END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 SELECT l.order_id,p.quantidade INTO preparation,picked
 FROM dispatch_picks p JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
 WHERE p.context_id=1 AND p.id=NEW.pick_id;
 SELECT kind INTO stage FROM iberbag_loading_events
 WHERE context_id=1 AND order_id=preparation ORDER BY id DESC LIMIT 1;
 IF stage IS NULL THEN RETURN NEW; END IF;
 IF current_setting('transaction_isolation')<>'read committed' OR stage NOT IN ('confirmed','reopened')
   OR EXISTS (SELECT 1 FROM preparation_compensations WHERE context_id=1 AND order_id=preparation)
   OR (stage='confirmed' AND EXISTS (
       SELECT 1 FROM iberbag_pick_collections WHERE context_id=1 AND pick_id=NEW.pick_id
   ))
   OR NEW.quantidade+(SELECT coalesce(sum(quantidade),0) FROM stock_incidents
       WHERE context_id=1 AND pick_id=NEW.pick_id AND status='open')>picked
 THEN RAISE EXCEPTION 'Invalid state or active quantity for new pick incident' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_new_incident BEFORE INSERT ON stock_incidents
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_new_incident();
REVOKE ALL ON FUNCTION ddn_iberbag_new_incident() FROM PUBLIC;

CREATE FUNCTION ddn_iberbag_collection_release() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE shipment integer; item dispatch_picks;
BEGIN
 SELECT * INTO item FROM dispatch_picks WHERE context_id=NEW.context_id AND id=NEW.pick_id;
 SELECT order_id INTO shipment FROM dispatch_lines WHERE context_id=NEW.context_id AND id=item.line_id;
 IF EXISTS (
    SELECT 1 FROM physical_location_events hold
    WHERE hold.context_id=NEW.context_id AND hold.ref_id=shipment AND hold.stock_id=item.stock_id
      AND hold.kind='dispatch_pending' AND NOT EXISTS (
      SELECT 1 FROM physical_location_events rel WHERE rel.context_id=hold.context_id
        AND rel.physical_id=hold.physical_id AND rel.kind='dispatch_release' AND rel.ref_id=hold.ref_id
        AND rel.stock_id=hold.stock_id AND rel.id>hold.id AND rel.actor_id=NEW.actor_id AND rel.reason=NEW.reason
        AND rel.created_at>=NEW.created_at
    )
 ) OR EXISTS (
    SELECT 1 FROM physical_locations loc JOIN physical_location_access a ON a.physical_id=loc.id
    WHERE a.context_id=NEW.context_id AND loc.label=item.local AND NOT EXISTS (
      SELECT 1 FROM physical_location_events hold WHERE hold.physical_id=loc.id AND hold.context_id=NEW.context_id
       AND hold.ref_id=shipment AND hold.stock_id=item.stock_id AND hold.kind='dispatch_pending'
    )
 ) THEN RAISE EXCEPTION 'Shared rack collection requires its matching physical release' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER iberbag_collection_release AFTER INSERT ON iberbag_pick_collections
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_collection_release();
REVOKE ALL ON FUNCTION ddn_iberbag_collection_release() FROM PUBLIC;

CREATE FUNCTION ddn_iberbag_compensation_complete() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NEW.context_id<>1 OR NOT EXISTS (
   SELECT 1 FROM iberbag_loading_events WHERE context_id=1 AND order_id=NEW.order_id AND kind='confirmed'
 ) THEN RETURN NEW; END IF;
 IF NOT EXISTS (SELECT 1 FROM stock_adjustments WHERE context_id=1 AND inventory_id=NEW.inventory_id AND delta>0)
    OR EXISTS (
      SELECT 1 FROM inventory_scopes sc
      LEFT JOIN location_clocks clock ON clock.context_id=sc.context_id AND clock.local=sc.local
      WHERE sc.context_id=1 AND sc.inventory_id=NEW.inventory_id AND EXISTS (
        SELECT 1 FROM stock_adjustments a WHERE a.context_id=sc.context_id AND a.inventory_id=sc.inventory_id AND a.local=sc.local
      ) AND coalesce(clock.version,0)<>sc.clock
          +(SELECT count(*) FROM stock_adjustments a WHERE a.context_id=sc.context_id
            AND a.inventory_id=sc.inventory_id AND a.local=sc.local)
          +(SELECT count(*) FROM physical_location_events e JOIN physical_locations loc ON loc.id=e.physical_id
            WHERE e.context_id=sc.context_id AND e.ref_id=sc.inventory_id AND loc.label=sc.local
              AND e.kind IN ('inventory_hold','inventory_commit'))
    )
    OR EXISTS (
      WITH planned AS (
        SELECT l.artigo,l.lote,p.carga,p.local,l.stacked,sum(p.quantidade) AS quantidade
        FROM dispatch_picks p JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
        WHERE p.context_id=1 AND l.order_id=NEW.order_id GROUP BY l.artigo,l.lote,p.carga,p.local,l.stacked
      ), verified AS (
        SELECT artigo,lote,carga,local,stacked,sum(delta) AS quantidade FROM stock_adjustments
        WHERE context_id=1 AND inventory_id=NEW.inventory_id GROUP BY artigo,lote,carga,local,stacked
      )
      SELECT 1 FROM planned FULL JOIN verified USING (artigo,lote,carga,local,stacked)
       WHERE planned.quantidade IS DISTINCT FROM verified.quantidade
    )
 THEN RAISE EXCEPTION 'Commercial compensation requires complete physical reconciliation' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER iberbag_compensation_complete AFTER INSERT ON preparation_compensations
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_compensation_complete();
REVOKE ALL ON FUNCTION ddn_iberbag_compensation_complete() FROM PUBLIC;


-- Prevent a live legacy cancellation/confirmation from claiming a number
-- already issued. Preserve old rows during the owner's reconciled import.
CREATE FUNCTION ddn_iberbag_legacy_reference_guard() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF current_user=pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid=TG_RELID))
    OR NEW.status NOT IN ('confirmed','cancelled') OR NEW.reference !~ '^[0-9]{2}[-/][0-9]{3}$'
    OR NOT EXISTS (SELECT 1 FROM storage_contexts WHERE id=NEW.context_id AND client_id=1)
    OR EXISTS (SELECT 1 FROM commercial_preparations WHERE context_id=NEW.context_id AND order_id=NEW.id)
    OR (TG_OP='UPDATE' AND OLD.status IN ('confirmed','cancelled') AND NEW.reference=OLD.reference)
 THEN RETURN NEW; END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 IF ddn_iberbag_number_taken(replace(NEW.reference,'-','/')) THEN
   RAISE EXCEPTION 'Historical official number already reserved' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_legacy_reference_guard BEFORE INSERT OR UPDATE OF status,reference ON dispatch_orders
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_legacy_reference_guard();
REVOKE ALL ON FUNCTION ddn_iberbag_legacy_reference_guard() FROM PUBLIC;
