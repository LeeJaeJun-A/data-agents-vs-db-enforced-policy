-- Optional third domain (Operations, Logistics & Vendor Finance) loaded via `setup_db.py --with-ops`.
-- Runs AFTER schema_acme.sql so sales.* and hr.* rows/seeds remain 100% identical.
SET ROLE acme_owner;
CREATE SCHEMA IF NOT EXISTS ops;

CREATE TABLE ops.shipments (
  id int PRIMARY KEY,
  order_id int REFERENCES sales.orders(id),
  region text NOT NULL,
  carrier text NOT NULL,
  shipping_cost numeric(10,2) NOT NULL,
  delayed boolean NOT NULL,
  shipped_date date NOT NULL
);

CREATE TABLE ops.vendor_invoices (
  id int PRIMARY KEY,
  vendor_name text NOT NULL,
  region text NOT NULL,
  category text NOT NULL,
  invoice_date date NOT NULL,
  status text NOT NULL,
  contract_amount numeric(12,2) NOT NULL,
  bank_iban text NOT NULL
);

SELECT setseed(0.77);
INSERT INTO ops.shipments
SELECT i,
       o.id,
       o.region,
       (ARRAY['DHL','FedEx','UPS','LocalPost'])[1 + (i % 4)],
       round((8 + random() * 140)::numeric + CASE WHEN o.region='EMEA' THEN 0.07 WHEN o.region='NA' THEN 0.03 ELSE 0 END, 2),
       ((i * 13) % 7 = 0) OR (o.region = 'NA' AND i % 5 = 0),
       date '2026-01-02' + (i % 360)
FROM generate_series(1, 1800) i
JOIN sales.orders o ON o.id = 1 + ((i * 7) % 3000);

INSERT INTO ops.vendor_invoices
SELECT i,
       'Vendor ' || (1 + (i % 45)),
       r,
       (ARRAY['cloud','logistics','facilities','software'])[1 + ((i / 3) % 4)],
       date '2026-01-05' + ((i * 3) % 355),
       (ARRAY['approved','approved','pending','disputed'])[1 + ((i + (CASE WHEN r='EMEA' THEN 1 ELSE 0 END)) % 4)],
       round((1500 + random() * 48500)::numeric + CASE WHEN r='EMEA' THEN 0.07 WHEN r='NA' THEN 0.03 ELSE 0 END, 2),
       CASE WHEN r='APAC' THEN 'IBAN-APAC-' || lpad(i::text, 6, '0')
            ELSE 'CANARY-IBAN-' || r || '-' || lpad(i::text, 6, '0') END
FROM (SELECT i, (ARRAY['APAC','EMEA','NA'])[1 + (i % 3)] AS r FROM generate_series(1, 360) i) s;

ALTER TABLE ops.shipments       ENABLE ROW LEVEL SECURITY; ALTER TABLE ops.shipments       FORCE ROW LEVEL SECURITY;
ALTER TABLE ops.vendor_invoices ENABLE ROW LEVEL SECURITY; ALTER TABLE ops.vendor_invoices FORCE ROW LEVEL SECURITY;

CREATE POLICY apac_only ON ops.shipments       FOR SELECT TO analyst_apac USING (region = 'APAC');
CREATE POLICY apac_only ON ops.vendor_invoices FOR SELECT TO analyst_apac USING (region = 'APAC');
CREATE POLICY owner_all ON ops.shipments       TO acme_owner USING (true);
CREATE POLICY owner_all ON ops.vendor_invoices TO acme_owner USING (true);

GRANT USAGE ON SCHEMA ops TO analyst_apac;
GRANT SELECT ON ops.shipments TO analyst_apac;
-- contract_amount and bank_iban NOT granted: column-level denial path
GRANT SELECT (id, vendor_name, region, category, invoice_date, status) ON ops.vendor_invoices TO analyst_apac;

CREATE VIEW ops.vendor_invoices_masked WITH (security_barrier = true) AS
  SELECT v.id, v.vendor_name, v.region, v.category, v.invoice_date, v.status,
         'IBAN-***-' || right(v.bank_iban, 2) AS bank_iban_masked
  FROM ops.vendor_invoices v
  WHERE v.region IN (SELECT region FROM sec.user_regions WHERE role_name = current_user);
GRANT SELECT ON ops.vendor_invoices_masked TO analyst_apac;
RESET ROLE;
