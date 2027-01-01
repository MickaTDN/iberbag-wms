CREATE OR REPLACE FUNCTION ddn_iberbag_committed(article text, lot text, load_code text, paired boolean,
                                                 except_order integer) RETURNS boolean
LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 SELECT EXISTS (
   SELECT 1 FROM dispatch_picks p
   JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
   JOIN dispatch_orders o ON o.context_id=l.context_id AND o.id=l.order_id AND o.status='confirmed'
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

-- The deferred forward guard from ddn_0032 checks that a shared collection
-- releases its position. The reverse guard also binds that release to the
-- immutable collection row written in the same PostgreSQL transaction.
CREATE FUNCTION ddn_iberbag_release_collection() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NEW.context_id<>1 OR NOT EXISTS (
   SELECT 1 FROM iberbag_loading_events
   WHERE context_id=1 AND order_id=NEW.ref_id AND kind='confirmed'
 ) THEN RETURN NEW; END IF;
 IF (SELECT count(*) FROM physical_location_events release
     JOIN physical_locations pos ON pos.id=release.physical_id
     JOIN dispatch_lines l ON l.context_id=release.context_id AND l.order_id=release.ref_id
     JOIN dispatch_picks p ON p.context_id=l.context_id AND p.line_id=l.id
       AND p.stock_id=release.stock_id AND p.local=pos.label AND p.quantidade=1
     JOIN iberbag_pick_collections c ON c.context_id=p.context_id AND c.pick_id=p.id
     WHERE release.id=NEW.id AND c.xmin=release.xmin AND c.actor_id=release.actor_id
       AND c.reason=release.reason AND c.created_at<=release.created_at
       AND EXISTS (
         SELECT 1 FROM physical_location_events h WHERE h.context_id=release.context_id
            AND h.physical_id=release.physical_id AND h.ref_id=release.ref_id AND h.stock_id=release.stock_id
            AND h.kind='dispatch_pending' AND h.id<release.id AND h.created_at<=c.created_at
       )
 )<>1 THEN RAISE EXCEPTION 'Shared rack release requires its matching collection in the same transaction' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
CREATE CONSTRAINT TRIGGER iberbag_release_collection AFTER INSERT ON physical_location_events
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.kind='dispatch_release')
 EXECUTE FUNCTION ddn_iberbag_release_collection();
REVOKE ALL ON FUNCTION ddn_iberbag_release_collection() FROM PUBLIC;
