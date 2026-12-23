CREATE FUNCTION ddn_container_move() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE pallet iberbag_container_pallets; previous iberbag_container_movements;
        movement iberbag_container_movements; observation text; master physical_locations;
        actor users;
BEGIN
  PERFORM pg_advisory_xact_lock(72834001);
  SELECT * INTO pallet FROM iberbag_container_pallets WHERE id=NEW.pallet_id AND context_id=NEW.context_id;
  SELECT * INTO actor FROM users WHERE id=NEW.actor_id AND active AND role IN ('admin','operador');
  IF pallet.id IS NULL OR actor.id IS NULL OR length(btrim(NEW.reason)) NOT BETWEEN 1 AND 2000
     OR NOT EXISTS(SELECT 1 FROM storage_contexts c JOIN clients o ON o.id=c.client_id
                   JOIN warehouses w ON w.id=c.warehouse_id
                   WHERE c.id=NEW.context_id AND c.client_id=1 AND c.warehouse_id=1
                   AND c.active AND o.active AND w.active) THEN
    RAISE EXCEPTION 'Container pallet or authorization refused' USING ERRCODE='23514';
  END IF;
  SELECT * INTO previous FROM iberbag_container_movements WHERE pallet_id=pallet.id AND context_id=pallet.context_id
    AND kind NOT IN ('count_seen','count_missing') ORDER BY id DESC LIMIT 1;
  SELECT kind INTO observation FROM iberbag_container_movements WHERE pallet_id=pallet.id AND context_id=pallet.context_id
    AND kind IN ('count_seen','count_missing') ORDER BY id DESC LIMIT 1;

  IF NEW.kind='place' THEN
    SELECT p.* INTO master FROM physical_locations p JOIN physical_location_access a ON a.physical_id=p.id
       JOIN physical_location_state s ON s.physical_id=p.id
       WHERE a.context_id=NEW.context_id AND p.label=NEW.local AND s.state='free';
    IF previous.id IS NOT NULL OR master.id IS NULL THEN
      RAISE EXCEPTION 'Container placement requires a free shared position' USING ERRCODE='23514';
    END IF;
  ELSE
    IF previous.id IS NULL OR previous.kind='ship' OR NEW.local IS NOT NULL THEN
      RAISE EXCEPTION 'Container movement requires an existing rack presence' USING ERRCODE='23514';
    END IF;
    NEW.local:=previous.local;
    IF NEW.kind='reserve' THEN
      IF previous.kind NOT IN ('place','release') OR observation='count_missing' THEN
        RAISE EXCEPTION 'Container pallet is unavailable' USING ERRCODE='23514';
      END IF;
      IF pallet.kind<>'mista' AND EXISTS (
        SELECT 1 FROM iberbag_container_pallets p JOIN iberbag_container_receipts recep ON recep.id=p.receipt_id
         JOIN iberbag_container_receipts current_reception ON current_reception.id=pallet.receipt_id
         JOIN LATERAL (
          SELECT kind FROM iberbag_container_movements m WHERE m.pallet_id=p.id AND m.context_id=p.context_id
          AND kind NOT IN ('count_seen','count_missing') ORDER BY m.id DESC LIMIT 1
         ) current_state ON current_state.kind IN ('place','release')
         WHERE p.context_id=NEW.context_id AND p.kind=pallet.kind
         AND lower(p.components::jsonb->0->>'measure')=lower(pallet.components::jsonb->0->>'measure')
         AND (recep.created_at,p.id)<(current_reception.created_at,pallet.id)
         AND (SELECT kind FROM iberbag_container_movements m WHERE m.pallet_id=p.id AND m.context_id=p.context_id
              AND kind IN ('count_seen','count_missing') ORDER BY m.id DESC LIMIT 1) IS DISTINCT FROM 'count_missing'
      ) THEN RAISE EXCEPTION 'Earlier eligible pallet of the same kind and measure' USING ERRCODE='23514'; END IF;
    ELSIF NEW.kind='release' THEN
      IF previous.kind<>'reserve' THEN
        RAISE EXCEPTION 'Container pallet reservation is absent' USING ERRCODE='23514';
      END IF;
    ELSIF NEW.kind='ship' THEN
      IF previous.kind<>'reserve' OR actor.role<>'admin' OR observation='count_missing' THEN
        RAISE EXCEPTION 'Administrative shipment requires an eligible reserved pallet' USING ERRCODE='23514';
      END IF;
    END IF;
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER container_movement_check BEFORE INSERT ON iberbag_container_movements
  FOR EACH ROW EXECUTE FUNCTION ddn_container_move();

CREATE FUNCTION ddn_container_physical() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER AS $$
BEGIN
 IF TG_RELID<>'iberbag_container_movements'::regclass OR TG_OP<>'INSERT' THEN
   RAISE EXCEPTION 'Untrusted container movement origin' USING ERRCODE='23514';
 END IF;
 IF NEW.kind IN ('place','ship') THEN
   INSERT INTO physical_location_events(context_id,physical_id,kind,ref_id,actor_id,reason,created_at)
   SELECT NEW.context_id,p.id,CASE WHEN NEW.kind='place' THEN 'container_place' ELSE 'container_ship' END,
          NEW.id,NEW.actor_id,NEW.reason,NEW.created_at
   FROM physical_locations p JOIN physical_location_access a ON a.physical_id=p.id
   WHERE a.context_id=NEW.context_id AND p.label=NEW.local;
   IF NOT FOUND THEN RAISE EXCEPTION 'Container rack position absent' USING ERRCODE='23514'; END IF;
 END IF;
 RETURN NEW;
END $$;

CREATE TRIGGER container_physical_event AFTER INSERT ON iberbag_container_movements
  FOR EACH ROW EXECUTE FUNCTION ddn_container_physical();
