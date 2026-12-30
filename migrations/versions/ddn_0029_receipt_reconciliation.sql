-- A balance augmented by inventory, or moved after putaway, cannot prove
-- which of its otherwise identical units originally came from this line.
CREATE FUNCTION ddn_receipt_placed_origin(ctx integer, line integer, position_stock integer)
RETURNS bigint LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 SELECT CASE WHEN EXISTS (
   SELECT 1 FROM stock_adjustments a WHERE a.context_id=ctx AND a.stock_id=position_stock AND a.delta>0
 ) OR EXISTS (
   SELECT 1 FROM stock_transfers t WHERE t.context_id=ctx AND t.status='confirmed'
    AND position_stock IN (t.source_stock_id,t.destination_stock_id)
 ) THEN 0 ELSE
   (SELECT coalesce(sum(p.quantidade),0) FROM putaways p
    WHERE p.context_id=ctx AND p.line_id=line AND p.stock_id=position_stock AND p.status='confirmed')
   - (SELECT coalesce(sum(c.quantity),0) FROM receipt_corrections c
      WHERE c.context_id=ctx AND c.line_id=line AND c.stock_id=position_stock AND c.revision IS NOT NULL)
   + (SELECT coalesce(sum(c.quantity),0) FROM receipt_corrections c
      JOIN stock old ON old.id=c.stock_id AND old.context_id=c.context_id
      JOIN stock s ON s.id=position_stock AND s.context_id=c.context_id
       AND (s.carga,s.local,s.stacked)=(old.carga,old.local,old.stacked)
      WHERE c.context_id=ctx AND c.target_line_id=line AND c.revision IS NOT NULL)
 END
$$;
REVOKE ALL ON FUNCTION ddn_receipt_placed_origin(integer,integer,integer) FROM PUBLIC;

CREATE FUNCTION ddn_receipt_correction_provenance() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE effective bigint;
BEGIN
 IF current_setting('transaction_isolation')<>'read committed' THEN
   RAISE EXCEPTION 'Receipt corrections require READ COMMITTED' USING ERRCODE='23514';
 END IF;
 IF NEW.stock_id IS NOT NULL AND NOT EXISTS (
   SELECT 1 FROM stock s JOIN receipts h ON h.id=NEW.receipt_id AND h.context_id=NEW.context_id
   JOIN receipt_lines l ON l.id=NEW.line_id AND l.context_id=h.context_id
   WHERE s.id=NEW.stock_id AND s.context_id=h.context_id AND (s.carga,s.artigo,s.lote)=(h.code,l.artigo,l.lote)
 ) THEN RAISE EXCEPTION 'Invalid correction stock scope' USING ERRCODE='23514'; END IF;
 IF NEW.revision IS NULL THEN RETURN NEW; END IF;
 IF EXISTS (
   SELECT 1 FROM receipt_corrections c
   LEFT JOIN receipt_occurrence_resolutions r ON r.context_id=c.context_id AND r.occurrence_id=c.id
   WHERE c.context_id=NEW.context_id AND c.kind='occurrence' AND r.id IS NULL
     AND ((c.stock_id IS NULL AND (c.line_id=NEW.line_id OR c.line_id=NEW.target_line_id))
           OR c.stock_id=NEW.stock_id)
 ) THEN RAISE EXCEPTION 'Unresolved material discrepancy' USING ERRCODE='23514'; END IF;
 IF NEW.kind='increase' OR NEW.stock_id IS NULL THEN RETURN NEW; END IF;
 SELECT l.quantidade + coalesce((SELECT sum(
    CASE WHEN c.line_id=l.id THEN CASE WHEN c.kind='increase' THEN c.quantity ELSE -c.quantity END ELSE 0 END
    + CASE WHEN c.target_line_id=l.id AND NOT c.target_created THEN c.quantity ELSE 0 END
 ) FROM receipt_corrections c WHERE c.context_id=l.context_id AND c.revision IS NOT NULL
       AND l.id IN (c.line_id,c.target_line_id)),0)
 INTO effective FROM receipt_lines l WHERE l.context_id=NEW.context_id AND l.id=NEW.line_id;
 IF NEW.quantity > ddn_receipt_placed_origin(NEW.context_id, NEW.line_id, NEW.stock_id)
    OR effective-NEW.quantity < (SELECT coalesce(sum(a.quantidade),0) FROM pending_allocations a
                                 WHERE a.context_id=NEW.context_id AND a.receipt_line_id=NEW.line_id)
 THEN RAISE EXCEPTION 'Correction exceeds proven unallocated receipt origin' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ddn_receipt_correction_provenance() FROM PUBLIC;
CREATE TRIGGER receipt_correction_provenance BEFORE INSERT ON receipt_corrections
 FOR EACH ROW EXECUTE FUNCTION ddn_receipt_correction_provenance();

CREATE FUNCTION ddn_receipt_review_allocation() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE review receipt_corrections;
BEGIN
 IF NEW.context_id=1 AND EXISTS (
   SELECT 1 FROM receipt_corrections c
   LEFT JOIN receipt_occurrence_resolutions r ON r.occurrence_id=c.id AND r.context_id=c.context_id
   WHERE c.context_id=NEW.context_id AND c.line_id=NEW.receipt_line_id AND c.kind='occurrence'
     AND c.stock_id IS NULL AND r.id IS NULL
 ) THEN RAISE EXCEPTION 'Unresolved receipt allocation discrepancy' USING ERRCODE='23514'; END IF;
 IF NEW.correction_id IS NULL THEN RETURN NEW; END IF;
 SELECT * INTO review FROM receipt_corrections WHERE context_id=NEW.context_id AND id=NEW.correction_id;
 IF review.revision IS NULL OR review.stock_id IS NOT NULL OR NOT (
       (review.kind='increase' AND review.line_id=NEW.receipt_line_id)
       OR (review.kind='identity' AND review.target_line_id=NEW.receipt_line_id)
    ) OR (SELECT sum(quantidade) FROM pending_allocations
          WHERE context_id=NEW.context_id AND correction_id=review.id)>review.quantity
 THEN RAISE EXCEPTION 'Allocation exceeds receipt revision or origin' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ddn_receipt_review_allocation() FROM PUBLIC;
-- Sort after the existing consistency trigger, which takes the stock lock.
CREATE CONSTRAINT TRIGGER zz_receipt_review_allocation AFTER INSERT ON pending_allocations
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_receipt_review_allocation();

CREATE INDEX ix_receipt_corrections_open_stock ON receipt_corrections(context_id,stock_id) WHERE kind='occurrence';

CREATE FUNCTION ddn_receipt_occurrence_resolution() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE incident receipt_corrections; origin receipt_lines; load receipts; verification physical_inventories;
  material stock; position_count inventory_scopes; checked boolean := false;
BEGIN
 IF current_setting('transaction_isolation')<>'read committed' THEN
   RAISE EXCEPTION 'Occurrence resolutions require READ COMMITTED' USING ERRCODE='23514';
 END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 SELECT * INTO incident FROM receipt_corrections WHERE context_id=NEW.context_id AND id=NEW.occurrence_id;
 SELECT * INTO origin FROM receipt_lines WHERE context_id=NEW.context_id AND id=incident.line_id;
 SELECT * INTO load FROM receipts WHERE context_id=NEW.context_id AND id=incident.receipt_id;
 SELECT * INTO verification FROM physical_inventories WHERE context_id=NEW.context_id AND id=NEW.inventory_id;
 IF NEW.context_id<>1 OR incident.kind IS DISTINCT FROM 'occurrence'
    OR verification.status IS DISTINCT FROM 'applied' OR verification.applied_at<=incident.created_at
    OR NEW.created_at<verification.applied_at
    OR NOT EXISTS (SELECT 1 FROM users WHERE id=NEW.actor_id AND role='admin' AND active)
    OR length(btrim(NEW.evidence)) NOT BETWEEN 1 AND 2000
 THEN RAISE EXCEPTION 'Occurrence resolution requires a subsequent reconciled inventory' USING ERRCODE='23514'; END IF;
 FOR material IN
   SELECT s.* FROM stock s WHERE s.context_id=NEW.context_id AND (
     s.id=incident.stock_id OR (
       incident.stock_id IS NULL AND s.quantidade>0 AND (s.carga,s.artigo,s.lote)=(load.code,origin.artigo,origin.lote)
       AND (s.stacked=origin.received_stacked OR EXISTS (
         SELECT 1 FROM putaways p WHERE p.context_id=NEW.context_id AND p.status='confirmed'
           AND p.line_id=origin.id AND p.stock_id=s.id
       ))
     )
   )
 LOOP
   checked := true;
   SELECT * INTO position_count FROM inventory_scopes WHERE context_id=NEW.context_id
     AND inventory_id=verification.id AND local=material.local AND counted AND counted_at>=incident.created_at;
   IF position_count.id IS NULL OR material.quantidade <> coalesce((
     SELECT ic.quantidade FROM inventory_counts ic
     WHERE ic.context_id=NEW.context_id AND ic.scope_id=position_count.id AND NOT ic.pending
       AND (ic.artigo,ic.lote,ic.carga,ic.stacked)=(material.artigo,material.lote,material.carga,material.stacked)
   ),0) THEN RAISE EXCEPTION 'Inventory does not verify affected material' USING ERRCODE='23514'; END IF;
 END LOOP;
 IF NOT checked AND NOT EXISTS (
   SELECT 1 FROM inventory_scopes sc WHERE sc.context_id=NEW.context_id AND sc.inventory_id=verification.id
    AND sc.local='Chão' AND sc.counted AND sc.counted_at>=incident.created_at
 ) THEN RAISE EXCEPTION 'Missing verification of the receipt group' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ddn_receipt_occurrence_resolution() FROM PUBLIC;
CREATE TRIGGER receipt_occurrence_resolution BEFORE INSERT ON receipt_occurrence_resolutions
 FOR EACH ROW EXECUTE FUNCTION ddn_receipt_occurrence_resolution();
CREATE TRIGGER receipt_occurrence_resolutions_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON receipt_occurrence_resolutions
 FOR EACH STATEMENT EXECUTE FUNCTION wms_append_only();

CREATE FUNCTION ddn_receipt_putaway_balance() RETURNS trigger LANGUAGE plpgsql
SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
DECLARE incoming bigint; used bigint;
BEGIN
 IF NEW.context_id<>1 OR NEW.status<>'confirmed' THEN RETURN NEW; END IF;
 IF current_setting('transaction_isolation')<>'read committed' THEN
   RAISE EXCEPTION 'Receipt balance checks require READ COMMITTED' USING ERRCODE='23514';
 END IF;
 PERFORM pg_advisory_xact_lock(72834001);
 SELECT quantidade + ddn_receipt_pending_delta(NEW.context_id, NEW.line_id) INTO incoming
 FROM receipt_lines WHERE context_id=NEW.context_id AND id=NEW.line_id;
 SELECT coalesce(sum(quantidade),0) INTO used FROM putaways WHERE context_id=NEW.context_id
   AND line_id=NEW.line_id AND status='confirmed';
 used := used + (SELECT coalesce(sum(quantidade),0) FROM pending_allocations
                 WHERE context_id=NEW.context_id AND receipt_line_id=NEW.line_id);
 IF incoming IS NULL OR used>incoming THEN
   RAISE EXCEPTION 'Putaway exceeds receipt balance' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION ddn_receipt_putaway_balance() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER receipt_putaway_balance AFTER INSERT OR UPDATE OF status ON putaways
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION ddn_receipt_putaway_balance();
