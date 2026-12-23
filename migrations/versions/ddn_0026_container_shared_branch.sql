  ELSIF NEW.kind IN('container_place','container_ship') THEN
    IF pg_trigger_depth()<2 OR NOT EXISTS (
      SELECT 1 FROM iberbag_container_movements m
      WHERE m.id=NEW.ref_id AND m.context_id=NEW.context_id AND m.actor_id=NEW.actor_id
      AND m.local=p.label AND (NEW.kind,m.kind) IN (('container_place','place'),('container_ship','ship'))
      AND ((m.kind='place' AND h.state='free')
           OR (m.kind='ship' AND h.context_id=m.context_id AND h.state='pending_putaway'
               AND h.source_kind='iberbag_container' AND h.source_id=m.pallet_id))
    ) THEN RAISE EXCEPTION 'Proven container positioning or shipment required' USING ERRCODE='23514';END IF;
    IF NEW.kind='container_place' THEN
      n.state:='pending_putaway';n.context_id:=NEW.context_id;n.stock_id:=NULL;n.source_kind:='iberbag_container';
      SELECT pallet_id INTO n.source_id FROM iberbag_container_movements WHERE id=NEW.ref_id;
    ELSE
      n.state:='free';n.context_id:=NULL;n.stock_id:=NULL;n.source_kind:=NULL;n.source_id:=NULL;
    END IF;
