CREATE FUNCTION ddn_receipt_pending_delta(ctx integer, line integer) RETURNS integer
LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 SELECT coalesce(sum(CASE WHEN c.line_id=line AND c.stock_id IS NULL THEN
                CASE c.kind WHEN 'increase' THEN c.quantity ELSE -c.quantity END ELSE 0 END
        + CASE WHEN c.target_line_id=line THEN
                (CASE WHEN c.stock_id IS NULL THEN c.quantity ELSE 0 END)
                - (CASE WHEN c.target_created THEN c.quantity ELSE 0 END) ELSE 0 END),0)::integer
 FROM receipt_corrections c WHERE c.context_id=ctx AND c.kind<>'occurrence'
 AND (c.line_id=line OR c.target_line_id=line);
$$;
REVOKE ALL ON FUNCTION ddn_receipt_pending_delta(integer,integer) FROM PUBLIC;

CREATE FUNCTION ddn_receipt_correction_intake() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE original receipt_lines; selected stock; incoming receipts; pending integer; previous_target integer;
BEGIN
 IF TG_RELID<>'receipt_corrections'::regclass OR TG_OP<>'INSERT' THEN
   RAISE EXCEPTION 'Invalid correction origin' USING ERRCODE='23514';
 END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 SELECT * INTO incoming FROM receipts WHERE id=NEW.receipt_id AND context_id=NEW.context_id AND status='confirmed';
 SELECT * INTO original FROM receipt_lines WHERE id=NEW.line_id AND context_id=NEW.context_id AND receipt_id=incoming.id;
 IF NEW.context_id<>1 OR incoming.id IS NULL OR original.id IS NULL
    OR NOT EXISTS(SELECT 1 FROM storage_contexts WHERE id=1 AND client_id=1 AND warehouse_id=1 AND active)
    OR NOT EXISTS(SELECT 1 FROM users WHERE id=NEW.actor_id AND role='admin' AND active)
    OR NEW.quantity<=0 OR length(btrim(NEW.reason)) NOT BETWEEN 1 AND 2000
    OR length(btrim(NEW.evidence)) NOT BETWEEN 1 AND 2000 OR NEW.digest !~ '^[a-f0-9]{64}$' THEN
   RAISE EXCEPTION 'Invalid receipt correction evidence' USING ERRCODE='23514';
 END IF;
 NEW.target_line_id:=NULL; NEW.target_created:=false;
 IF NEW.kind='occurrence' THEN RETURN NEW; END IF;
 IF NEW.revision IS DISTINCT FROM (SELECT coalesce(max(revision),0)+1 FROM receipt_corrections
                                  WHERE context_id=NEW.context_id AND receipt_id=incoming.id) THEN
   RAISE EXCEPTION 'Stale receipt correction' USING ERRCODE='23514';
 END IF;
 IF NEW.stock_id IS NOT NULL THEN
   SELECT * INTO selected FROM stock WHERE id=NEW.stock_id AND context_id=NEW.context_id
     AND carga=incoming.code AND artigo=original.artigo AND lote=original.lote;
   IF selected.id IS NULL OR selected.quantidade<NEW.quantity OR NEW.kind='increase' OR
      EXISTS(SELECT 1 FROM dispatch_picks p JOIN dispatch_lines l ON l.id=p.line_id AND l.context_id=p.context_id
             JOIN dispatch_orders o ON o.id=l.order_id AND o.context_id=l.context_id
             WHERE p.stock_id=selected.id AND p.context_id=NEW.context_id AND o.status IN ('ready','checked','blocked','confirmed')) THEN
      RAISE EXCEPTION 'Placed stock differs or is committed to dispatch' USING ERRCODE='23514';
   END IF;
 ELSIF NEW.kind<>'increase' THEN
   pending := original.quantidade + ddn_receipt_pending_delta(NEW.context_id, NEW.line_id)
              - (SELECT coalesce(sum(quantidade),0) FROM putaways WHERE context_id=NEW.context_id AND line_id=NEW.line_id AND status='confirmed')
              - (SELECT coalesce(sum(quantidade),0) FROM pending_allocations WHERE context_id=NEW.context_id AND receipt_line_id=NEW.line_id);
   IF pending<NEW.quantity THEN
      RAISE EXCEPTION 'Insufficient unallocated receipt balance' USING ERRCODE='23514';
   END IF;
 END IF;
 IF NEW.kind='identity' THEN
   IF coalesce(length(btrim(NEW.article)),0)=0 OR coalesce(length(btrim(NEW.lot)),0)=0 OR
      (NEW.article,NEW.lot)=(original.artigo,original.lote) THEN
      RAISE EXCEPTION 'Corrected identity required' USING ERRCODE='23514';
   END IF;
   SELECT id INTO NEW.target_line_id FROM receipt_lines WHERE context_id=NEW.context_id AND receipt_id=incoming.id
     AND artigo=NEW.article AND lote=NEW.lot AND received_stacked=coalesce(selected.stacked,original.received_stacked);
   IF NEW.target_line_id IS NULL THEN
      INSERT INTO receipt_lines(context_id,receipt_id,artigo,lote,quantidade,received_stacked)
         VALUES(NEW.context_id,incoming.id,NEW.article,NEW.lot,NEW.quantity,coalesce(selected.stacked,original.received_stacked))
         RETURNING id INTO NEW.target_line_id;
      NEW.target_created:=true;
   END IF;
 END IF;
 IF selected.id IS NOT NULL THEN
   IF NEW.kind='identity' THEN
     SELECT quantidade INTO previous_target FROM stock WHERE context_id=NEW.context_id
       AND carga=selected.carga AND local=selected.local AND artigo=NEW.article AND lote=NEW.lot AND stacked=selected.stacked;
   END IF;
   NEW.details := (NEW.details::jsonb || jsonb_build_object('stock_before',selected.quantidade,
      'stock_after',selected.quantidade-NEW.quantity,'target_stock_before',coalesce(previous_target,0)))::text;
 END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ddn_receipt_correction_intake() FROM PUBLIC;
CREATE TRIGGER receipt_correction_intake BEFORE INSERT ON receipt_corrections FOR EACH ROW EXECUTE FUNCTION ddn_receipt_correction_intake();

CREATE FUNCTION ddn_receipt_correction_document() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
BEGIN
 IF NEW.sha256 <> encode(sha256(NEW.pdf),'hex') OR NOT EXISTS (
   SELECT 1 FROM receipt_corrections WHERE id=NEW.correction_id AND context_id=NEW.context_id AND revision IS NOT NULL
 ) THEN RAISE EXCEPTION 'Invalid receipt revision document' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ddn_receipt_correction_document() FROM PUBLIC;
CREATE TRIGGER receipt_correction_document BEFORE INSERT ON receipt_correction_documents FOR EACH ROW EXECUTE FUNCTION ddn_receipt_correction_document();

CREATE FUNCTION ddn_receipt_correction_integral() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE source stock;
BEGIN
 IF NEW.revision IS NOT NULL AND (NOT EXISTS(SELECT 1 FROM receipt_correction_documents
    WHERE correction_id=NEW.id AND context_id=NEW.context_id) OR EXISTS(SELECT 1 FROM physical_location_state
    WHERE context_id=NEW.context_id AND source_kind='receipt_correction' AND source_id=NEW.id)) THEN
   RAISE EXCEPTION 'Incomplete receipt correction or physical event' USING ERRCODE='23514';
 END IF;
 IF NEW.revision IS NOT NULL AND NEW.stock_id IS NOT NULL THEN
   SELECT * INTO source FROM stock WHERE id=NEW.stock_id AND context_id=NEW.context_id;
   IF source.quantidade IS DISTINCT FROM (NEW.details::jsonb->>'stock_after')::integer OR
      (NEW.kind='identity' AND NOT EXISTS (SELECT 1 FROM stock WHERE context_id=NEW.context_id
       AND carga=source.carga AND local=source.local AND artigo=NEW.article AND lote=NEW.lot AND stacked=source.stacked
       AND quantidade=(NEW.details::jsonb->>'target_stock_before')::integer + NEW.quantity)) OR
      (EXISTS (SELECT 1 FROM physical_locations p JOIN physical_location_access a ON a.physical_id=p.id
              WHERE a.context_id=NEW.context_id AND p.label=source.local) AND NOT EXISTS (
          SELECT 1 FROM physical_location_events WHERE context_id=NEW.context_id
            AND kind='receipt_correction_commit' AND ref_id=NEW.id)) THEN
      RAISE EXCEPTION 'Receipt correction and confirmed stock do not reconcile' USING ERRCODE='23514';
   END IF;
 END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ddn_receipt_correction_integral() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER receipt_correction_integral AFTER INSERT ON receipt_corrections
  DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_receipt_correction_integral();
CREATE TRIGGER receipt_corrections_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON receipt_corrections
  FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();
CREATE TRIGGER receipt_correction_documents_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON receipt_correction_documents
  FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();
