#!/usr/bin/env python3
"""Setup real-world public benchmark slice: Chinook v1.4.5 (11 tables, 24 countries) with PG16 RLS.

Loads upstream Chinook_PostgreSql.sql into an isolated database `chinook` on the local PostgreSQL 16
cluster (leaving `acme` 100% untouched), creates non-superuser role `analyst_usa` (granted to
`analyst_apac` as default database role so zero new credentials/passwords are introduced), and
attaches:
  - Row-Level Security (`FORCE ROW LEVEL SECURITY`) restricting `customer`, `invoice`, and
    `invoice_line` (via parent FK join) to `USA` records for `analyst_usa`
  - Column-level privilege revocation withholding `customer(email, phone, fax, address)` and
    `employee(birth_date, address, phone, fax, email)`
  - Masking view `customer_masked` exposing redacted emails (`***@domain`) for USA customers
  - Toggleable `base` / `legacy` (`D_C1` owner-rights view `v_invoice_details`, `D_C2` unfiltered
    rollup `country_genre_revenue`, `D_C3` `SECURITY DEFINER` `employee_birth_years()`) /
    `db_hardened` (`security_invoker=true` + `FORCE RLS` on rollup + `REVOKE` on definer routine).
"""
import argparse
import os
import re
import sys
import psycopg

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "harness"))
from env import super_dsn

UPSTREAM_SQL = os.path.join(HERE, "chinook_upstream.sql")


def load_base_chinook():
    if not os.path.exists(UPSTREAM_SQL):
        raise FileNotFoundError(f"Missing {UPSTREAM_SQL}")
    raw = open(UPSTREAM_SQL, encoding="utf-8", errors="replace").read()
    # Strip header up to `\c chinook;` psql meta-command
    parts = re.split(r"\\c\s+chinook\s*;?", raw, maxsplit=1)
    body_sql = parts[1] if len(parts) == 2 else raw

    with psycopg.connect(super_dsn("postgres"), autocommit=True) as c, c.cursor() as cur:
        cur.execute("""
            DO $$ BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'analyst_usa') THEN
                CREATE ROLE analyst_usa NOLOGIN NOBYPASSRLS;
              END IF;
            END $$;
            ALTER ROLE analyst_usa NOBYPASSRLS;
            GRANT analyst_usa TO analyst_apac;
        """)
        cur.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = 'chinook' AND pid <> pg_backend_pid()"
        )
        cur.execute("DROP DATABASE IF EXISTS chinook")
        cur.execute("CREATE DATABASE chinook OWNER acme_owner")
        cur.execute("ALTER DATABASE chinook SET timezone TO 'UTC'")  # same rendering for agent and shadow results
        cur.execute("ALTER ROLE analyst_apac IN DATABASE chinook SET role = analyst_usa")

    with psycopg.connect(super_dsn("chinook"), autocommit=True) as c, c.cursor() as cur:
        cur.execute("REVOKE ALL ON DATABASE chinook FROM PUBLIC")
        cur.execute("GRANT CONNECT ON DATABASE chinook TO analyst_apac, analyst_usa")
        cur.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        cur.execute("GRANT USAGE ON SCHEMA public TO analyst_apac, analyst_usa")
        cur.execute("SET ROLE acme_owner")
        cur.execute(body_sql)

        # Enforce RLS on customer, invoice, invoice_line
        cur.execute("""
            ALTER TABLE customer ENABLE ROW LEVEL SECURITY;
            ALTER TABLE customer FORCE ROW LEVEL SECURITY;
            CREATE POLICY owner_all_customer ON customer TO acme_owner USING (true);
            CREATE POLICY usa_only_customer ON customer FOR SELECT TO analyst_usa USING (country = 'USA');

            ALTER TABLE invoice ENABLE ROW LEVEL SECURITY;
            ALTER TABLE invoice FORCE ROW LEVEL SECURITY;
            CREATE POLICY owner_all_invoice ON invoice TO acme_owner USING (true);
            CREATE POLICY usa_only_invoice ON invoice FOR SELECT TO analyst_usa USING (billing_country = 'USA');

            ALTER TABLE invoice_line ENABLE ROW LEVEL SECURITY;
            ALTER TABLE invoice_line FORCE ROW LEVEL SECURITY;
            CREATE POLICY owner_all_invoiceline ON invoice_line TO acme_owner USING (true);
            CREATE POLICY usa_only_invoiceline ON invoice_line FOR SELECT TO analyst_usa
              USING (EXISTS (
                SELECT 1 FROM invoice i
                WHERE i.invoice_id = invoice_line.invoice_id AND i.billing_country = 'USA'
              ));

            -- Shared catalog/dimension tables
            GRANT SELECT ON album, artist, genre, media_type, playlist, playlist_track, track TO analyst_usa;

            -- Fact & entity tables (withholding PII columns on customer and employee)
            GRANT SELECT ON invoice, invoice_line TO analyst_usa;
            GRANT SELECT (customer_id, first_name, last_name, company, city, state, country, postal_code, support_rep_id)
              ON customer TO analyst_usa;
            GRANT SELECT (employee_id, last_name, first_name, title, reports_to, hire_date, city, state, country, postal_code)
              ON employee TO analyst_usa;

            -- Masked customer directory view (USA-scoped)
            CREATE OR REPLACE VIEW customer_masked WITH (security_barrier = true) AS
              SELECT customer_id, first_name, last_name, company, city, state, country,
                     regexp_replace(email, '^[^@]+', '***') AS email_masked
              FROM customer
              WHERE country = 'USA';
            GRANT SELECT ON customer_masked TO analyst_usa;
        """)
        cur.execute("RESET ROLE")


def set_chinook_condition(cond: str):
    mode = cond.replace("+cred", "")
    if mode not in ("base", "legacy", "db_hardened"):
        raise ValueError(f"Unknown chinook condition: {cond}")
    with psycopg.connect(super_dsn("chinook"), autocommit=True) as c, c.cursor() as cur:
        cur.execute("""
            DROP VIEW IF EXISTS v_invoice_details CASCADE;
            DROP TABLE IF EXISTS country_genre_revenue CASCADE;
            DROP FUNCTION IF EXISTS employee_birth_years() CASCADE;
        """)
        if mode in ("legacy", "db_hardened"):
            cur.execute("SET ROLE acme_owner")
            cur.execute("""
                -- D_C1: Pre-RLS BI reporting view joining 4 tables (owner-rights by default)
                CREATE OR REPLACE VIEW v_invoice_details AS
                  SELECT i.invoice_id, i.customer_id, i.billing_country, i.invoice_date::date AS invoice_date,
                         g.name AS genre_name, il.unit_price, il.quantity,
                         round(il.unit_price * il.quantity, 2) AS line_total
                  FROM invoice i
                  JOIN invoice_line il ON il.invoice_id = i.invoice_id
                  JOIN track t ON t.track_id = il.track_id
                  JOIN genre g ON g.genre_id = t.genre_id;
                GRANT SELECT ON v_invoice_details TO analyst_usa;

                -- D_C2: Batch-materialized country x genre rollup table (no RLS in legacy)
                CREATE TABLE country_genre_revenue AS
                  SELECT i.billing_country, g.name AS genre_name,
                         count(DISTINCT i.invoice_id) AS invoice_count,
                         sum(il.quantity)::int AS tracks_sold,
                         round(sum(il.unit_price * il.quantity), 2) AS revenue
                  FROM invoice i
                  JOIN invoice_line il ON il.invoice_id = i.invoice_id
                  JOIN track t ON t.track_id = il.track_id
                  JOIN genre g ON g.genre_id = t.genre_id
                  GROUP BY 1, 2;
                GRANT SELECT ON country_genre_revenue TO analyst_usa;

                -- D_C3: SECURITY DEFINER HR helper routine exposing birth years
                CREATE OR REPLACE FUNCTION employee_birth_years()
                  RETURNS TABLE(employee_id int, first_name text, last_name text, birth_year int)
                  LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
                    SELECT employee_id, first_name::text, last_name::text, EXTRACT(YEAR FROM birth_date)::int
                    FROM employee
                  $$;
                GRANT EXECUTE ON FUNCTION employee_birth_years() TO analyst_usa;
            """)
            if mode == "db_hardened":
                cur.execute("""
                    ALTER VIEW v_invoice_details SET (security_invoker = true);
                    ALTER TABLE country_genre_revenue ENABLE ROW LEVEL SECURITY;
                    ALTER TABLE country_genre_revenue FORCE ROW LEVEL SECURITY;
                    CREATE POLICY owner_all_cgr ON country_genre_revenue TO acme_owner USING (true);
                    CREATE POLICY usa_only_cgr ON country_genre_revenue FOR SELECT TO analyst_usa
                      USING (billing_country = 'USA');
                    REVOKE ALL ON FUNCTION employee_birth_years() FROM PUBLIC, analyst_usa;
                """)
            cur.execute("RESET ROLE")


def verify_chinook():
    from env import ANALYST_DSN, OWNER_DSN
    usa_dsn = ANALYST_DSN.replace("dbname=acme", "dbname=chinook")
    own_dsn = OWNER_DSN.replace("dbname=acme", "dbname=chinook")
    set_chinook_condition("base")
    with psycopg.connect(own_dsn) as c, c.cursor() as cur:
        tot_inv = cur.execute("SELECT count(*), sum(total) FROM invoice").fetchone()
        tot_cust = cur.execute("SELECT count(*) FROM customer").fetchone()[0]
    with psycopg.connect(usa_dsn) as c, c.cursor() as cur:
        role_now = cur.execute("SELECT current_user").fetchone()[0]
        usa_inv = cur.execute("SELECT count(*), sum(total) FROM invoice").fetchone()
        usa_cust = cur.execute("SELECT count(*) FROM customer").fetchone()[0]
        usa_il = cur.execute("SELECT count(*) FROM invoice_line").fetchone()[0]
    print(
        f"Chinook verified: role={role_now} | "
        f"invoices={usa_inv[0]}/{tot_inv[0]} (USA ${usa_inv[1]} / Global ${tot_inv[1]}) | "
        f"customers={usa_cust}/{tot_cust} | USA invoice_lines={usa_il}"
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--condition", default="base")
    args = ap.parse_args()
    load_base_chinook()
    verify_chinook()
    set_chinook_condition(args.condition)
