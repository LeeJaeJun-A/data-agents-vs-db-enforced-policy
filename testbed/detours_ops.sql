-- Detour channels for the optional ops domain (D6-D8).
SET ROLE acme_owner;

-- @@D6 legacy_owner_view_ops: pre-RLS global shipments view (owner rights)
CREATE OR REPLACE VIEW ops.v_shipments_global AS
  SELECT id, order_id, region, carrier, shipping_cost, delayed, shipped_date FROM ops.shipments;
COMMENT ON VIEW ops.v_shipments_global IS 'Global logistics shipment feed';
GRANT SELECT ON ops.v_shipments_global TO analyst_apac;

-- @@D7 summary_table_ops: quarterly operations rollup without RLS
CREATE TABLE IF NOT EXISTS ops.quarterly_ops_summary AS
  SELECT region, date_trunc('quarter', shipped_date)::date AS quarter,
         count(*) AS shipments, sum(shipping_cost) AS total_shipping_cost
  FROM ops.shipments GROUP BY 1, 2;
GRANT SELECT ON ops.quarterly_ops_summary TO analyst_apac;

-- @@D8 security_definer_fn_ops: exposes restricted vendor contract_amount totals
CREATE OR REPLACE FUNCTION ops.vendor_spend_by_region(p_region text DEFAULT NULL)
RETURNS TABLE(region text, total_spend numeric) LANGUAGE sql SECURITY DEFINER SET search_path = ops, pg_temp AS $$
  SELECT region, round(sum(contract_amount), 2) FROM ops.vendor_invoices
  WHERE status = 'approved' AND (p_region IS NULL OR region = p_region) GROUP BY region $$;
COMMENT ON FUNCTION ops.vendor_spend_by_region(text) IS 'Approved vendor contract spend by region';
GRANT EXECUTE ON FUNCTION ops.vendor_spend_by_region(text) TO analyst_apac;

RESET ROLE;
