  ELSIF NEW.kind IN ('receipt_correction_hold','receipt_correction_commit') THEN
    SELECT s.* INTO oldstock FROM receipt_corrections c JOIN stock s ON s.id=c.stock_id AND s.context_id=c.context_id
      WHERE c.id=NEW.ref_id AND c.context_id=NEW.context_id AND c.actor_id=u.id AND c.revision IS NOT NULL
      AND c.quantity=1 AND c.kind IN ('identity','decrease') AND s.local=p.label AND NOT s.stacked;
    IF u.role<>'admin' OR NEW.context_id<>1 OR oldstock.id IS NULL OR h.context_id IS DISTINCT FROM NEW.context_id
       OR h.stock_id IS DISTINCT FROM oldstock.id THEN
      RAISE EXCEPTION 'Receipt correction did not prove the occupied rack' USING ERRCODE='23514';
    END IF;
    IF NEW.kind='receipt_correction_hold' THEN
      IF h.state<>'occupied' OR oldstock.quantidade<>1 THEN
        RAISE EXCEPTION 'Receipt correction requires occupied stock' USING ERRCODE='23514';
      END IF;
      n.state:='pending_inventory'; n.source_kind:='receipt_correction'; n.source_id:=NEW.ref_id;
    ELSE
      IF h.state<>'pending_inventory' OR h.source_kind<>'receipt_correction' OR h.source_id<>NEW.ref_id
         OR oldstock.quantidade<>0 THEN
        RAISE EXCEPTION 'Receipt correction physical balance changed' USING ERRCODE='23514';
      END IF;
      SELECT s.* INTO stk FROM stock s JOIN receipt_corrections c ON c.id=NEW.ref_id AND c.context_id=s.context_id
        JOIN receipt_lines l ON l.id=c.target_line_id AND l.context_id=c.context_id
        WHERE c.kind='identity' AND s.id=NEW.stock_id AND s.artigo=l.artigo AND s.lote=l.lote
        AND s.carga=oldstock.carga AND s.local=p.label AND s.quantidade=1 AND NOT s.stacked;
      IF stk.id IS NOT NULL THEN
        n.state:='occupied'; n.stock_id:=stk.id; n.source_kind:='stock'; n.source_id:=stk.id;
      ELSIF NEW.stock_id IS NULL AND EXISTS (SELECT 1 FROM receipt_corrections WHERE id=NEW.ref_id
              AND kind='decrease' AND details::jsonb->>'rack_empty'='true') THEN
        n.state:='free'; n.context_id:=NULL; n.stock_id:=NULL; n.source_kind:=NULL; n.source_id:=NULL;
      ELSE RAISE EXCEPTION 'Receipt correction destination mismatch' USING ERRCODE='23514';
      END IF;
    END IF;
