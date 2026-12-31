-- A commercial release can prove an existing compensation only for the exact
-- stock row and quantity subsequently discounted by that preparation.
CREATE FUNCTION ddn_iberbag_released_compensation(requested_order integer, stock_location text,
    article text, lot text, load_code text, paired boolean, units integer, target_stock integer)
RETURNS boolean LANGUAGE sql STABLE SET search_path TO pg_catalog, __SCHEMA__, pg_temp AS $$
 WITH plan AS (
   SELECT p.stock_id, o.confirmed_at, sum(p.quantidade) AS quantity
   FROM dispatch_orders o JOIN dispatch_lines l ON l.context_id=o.context_id AND l.order_id=o.id
   JOIN dispatch_picks p ON p.context_id=l.context_id AND p.line_id=l.id
   JOIN stock s ON s.context_id=p.context_id AND s.id=p.stock_id
   WHERE o.context_id=1 AND o.id=requested_order AND o.status='confirmed' AND o.office
     AND (l.artigo,l.lote,p.carga,l.stacked,p.local)=(article,lot,load_code,paired,stock_location)
     AND (s.artigo,s.lote,s.carga,s.stacked,s.local)=(article,lot,load_code,paired,stock_location)
     AND (target_stock IS NULL OR p.stock_id=target_stock)
   GROUP BY p.stock_id,o.confirmed_at
 ), released AS (
   SELECT plan.stock_id,plan.confirmed_at,min(e.created_at) AS first_release,sum(e.quantity) AS quantity
   FROM plan JOIN iberbag_allocation_events e ON e.context_id=1 AND e.credited_stock_id=plan.stock_id
     AND e.kind='release' AND e.source=stock_location AND e.created_at<plan.confirmed_at
   WHERE plan.quantity=units
   GROUP BY plan.stock_id,plan.confirmed_at
 )
 SELECT EXISTS (
   SELECT 1 FROM released r WHERE r.quantity >= units + (
      SELECT coalesce(sum(spent.quantity),0) FROM (
        SELECT p.quantidade FROM dispatch_picks p JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
        JOIN dispatch_orders o ON o.context_id=l.context_id AND o.id=l.order_id
        WHERE p.context_id=1 AND p.stock_id=r.stock_id AND o.status='confirmed' AND o.id<>requested_order
          AND o.confirmed_at BETWEEN r.first_release AND r.confirmed_at
          AND NOT EXISTS (SELECT 1 FROM preparation_compensations c WHERE c.context_id=1 AND c.order_id=o.id
            AND c.created_at<r.confirmed_at)
        UNION ALL
        SELECT t.quantidade FROM stock_transfers t WHERE t.context_id=1 AND t.source_stock_id=r.stock_id
          AND t.status='confirmed' AND t.confirmed_at BETWEEN r.first_release AND r.confirmed_at
        UNION ALL
        SELECT -a.delta FROM stock_adjustments a WHERE a.context_id=1 AND a.stock_id=r.stock_id
          AND a.delta<0 AND a.created_at BETWEEN r.first_release AND r.confirmed_at
        UNION ALL
        SELECT c.quantity FROM receipt_corrections c WHERE c.context_id=1 AND c.stock_id=r.stock_id
          AND c.kind IN ('identity','decrease') AND c.created_at BETWEEN r.first_release AND r.confirmed_at
      ) AS spent(quantity)
   )
 ) AND NOT EXISTS (
   SELECT 1 FROM dispatch_picks p JOIN dispatch_lines l ON l.context_id=p.context_id AND l.id=p.line_id
   JOIN dispatch_orders o ON o.context_id=l.context_id AND o.id=l.order_id
   WHERE p.context_id=1 AND o.status='confirmed' AND o.id<>requested_order
     AND (l.artigo,l.lote,p.carga,l.stacked)=(article,lot,load_code,paired)
     AND NOT EXISTS (SELECT 1 FROM preparation_compensations c WHERE c.context_id=1 AND c.order_id=o.id)
 )
$$;
REVOKE ALL ON FUNCTION ddn_iberbag_released_compensation(integer,text,text,text,text,boolean,integer,integer) FROM PUBLIC;
