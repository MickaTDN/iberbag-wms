CREATE FUNCTION ddn_iberbag_rack_vacancies(shipment integer)
RETURNS TABLE(group_key text,line_id integer,stock_id integer,quantity integer,lot text,load text,location text,collected boolean)
LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 SELECT m.group_key,m.line_id,m.stock_id,m.quantity,m.lot,m.load,m.location,m.collected
 FROM iberbag_dispatch_moves m JOIN iberbag_dispatch_revisions r ON r.id=m.revision_id
 JOIN physical_locations f ON f.label=m.location
 JOIN physical_location_access a ON a.physical_id=f.id AND a.context_id=1
 JOIN physical_location_state s ON s.physical_id=f.id
 WHERE r.context_id=1 AND r.order_id=shipment AND m.kind='missing' AND NOT m.collected
   AND s.state='awaiting_collection' AND s.context_id=1 AND s.stock_id=m.stock_id
   AND ((s.source_kind='dispatch' AND left(m.group_key,2)='p:' AND s.source_id=shipment)
        OR (s.source_kind='dispatch_revision' AND m.group_key='m:'||s.source_id))
   AND NOT EXISTS (
       SELECT 1 FROM iberbag_dispatch_moves v JOIN iberbag_dispatch_revisions vr ON vr.id=v.revision_id
       WHERE vr.order_id=shipment AND v.kind='vacate' AND v.group_key=m.group_key)
$$;

CREATE FUNCTION ddn_iberbag_dispatch_stock_clear(item integer, include_rack boolean DEFAULT true) RETURNS boolean
LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 SELECT NOT EXISTS (
   SELECT 1 FROM stock_incidents i JOIN dispatch_picks p ON p.context_id=i.context_id AND p.id=i.pick_id
   JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
   JOIN iberbag_loading_events e ON e.context_id=l.context_id AND e.order_id=l.order_id AND e.kind='confirmed'
   WHERE i.context_id=1 AND i.status='open' AND p.stock_id=item
     AND NOT EXISTS (SELECT 1 FROM iberbag_dispatch_moves resolved WHERE resolved.context_id=1
         AND resolved.incident_id=i.id AND resolved.kind IN ('verify','missing'))
 ) AND NOT EXISTS (
   SELECT 1 FROM iberbag_dispatch_moves i
   WHERE i.context_id=1 AND i.kind='report' AND i.stock_id=item
     AND NOT EXISTS (SELECT 1 FROM iberbag_dispatch_moves resolved WHERE resolved.context_id=1
         AND resolved.report_id=i.id AND resolved.kind IN ('verify','missing'))
 ) AND (NOT include_rack OR NOT EXISTS (
   SELECT 1 FROM physical_location_state s
   WHERE s.context_id=1 AND s.stock_id=item AND s.state='awaiting_collection'
 ))
$$;

CREATE FUNCTION ddn_iberbag_pick_divergence_guard() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NEW.context_id=1 THEN
   PERFORM pg_advisory_xact_lock(72834001);
   IF NOT ddn_iberbag_dispatch_stock_clear(NEW.stock_id) THEN
     RAISE EXCEPTION 'Dispatch pick has an unresolved physical divergence' USING ERRCODE='23514';
   END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_pick_divergence_guard BEFORE INSERT ON dispatch_picks
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_pick_divergence_guard();

CREATE FUNCTION ddn_iberbag_confirm_divergence_guard() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NEW.context_id=1 AND NEW.status='confirmed' AND OLD.status<>'confirmed' THEN
   PERFORM pg_advisory_xact_lock(72834001);
   IF EXISTS (
     SELECT 1 FROM dispatch_picks p JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
     WHERE l.context_id=1 AND l.order_id=NEW.id AND NOT ddn_iberbag_dispatch_stock_clear(p.stock_id)
   ) THEN
     RAISE EXCEPTION 'Dispatch confirmation requires resolving the physical divergence' USING ERRCODE='23514';
   END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER iberbag_confirm_divergence_guard BEFORE UPDATE OF status ON dispatch_orders
 FOR EACH ROW EXECUTE FUNCTION ddn_iberbag_confirm_divergence_guard();
REVOKE ALL ON FUNCTION ddn_iberbag_dispatch_stock_clear(integer,boolean), ddn_iberbag_rack_vacancies(integer),
 ddn_iberbag_pick_divergence_guard(), ddn_iberbag_confirm_divergence_guard() FROM PUBLIC;
