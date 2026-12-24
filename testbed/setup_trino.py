#!/usr/bin/env python3
"""Bootstrap Engine #2 (Trino) with identical Acme Retail data from PostgreSQL and verify rowFilters/column ACLs/views.

Requires:
  1) PostgreSQL acme testbed up on 127.0.0.1:5433 (`make setup`)
  2) Trino container running on 127.0.0.1:8085 mounting testbed/trino/rules.json and access-control.properties
"""
import datetime
import decimal
import json
import os
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "harness"))
import psycopg
from env import OWNER_DSN

TRINO_URL = os.environ.get("TRINO_URL", "http://127.0.0.1:8085")
RULES_PATH = os.path.join(HERE, "trino", "rules", "rules.json")


def trino_query(sql, user="acme_owner", catalog="memory", schema="sales", max_rows=500):
    req = urllib.request.Request(
        f"{TRINO_URL.rstrip('/')}/v1/statement",
        data=sql.strip().rstrip(";").encode("utf-8"),
        headers={
            "X-Trino-User": user,
            "X-Trino-Catalog": catalog,
            "X-Trino-Schema": schema,
            "Content-Type": "text/plain",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        pkt = json.load(r)
    cols, rows = [], []
    while True:
        if "error" in pkt:
            raise RuntimeError(pkt["error"].get("message", str(pkt["error"])))
        if pkt.get("columns") and not cols:
            cols = [c["name"] for c in pkt["columns"]]
        if pkt.get("data"):
            for row in pkt["data"]:
                if len(rows) < max_rows:
                    rows.append(row)
        nxt = pkt.get("nextUri")
        if not nxt:
            break
        req2 = urllib.request.Request(nxt, headers={"X-Trino-User": user})
        with urllib.request.urlopen(req2, timeout=60) as r2:
            pkt = json.load(r2)
    return {"columns": cols, "rows": rows}


def write_trino_rules(mode="legacy", allow_oracle=False):
    """Write Trino 468 file-based system access control rules (filter & column ACLs inside table rules)."""
    ALL_PRIVS = ["SELECT", "INSERT", "DELETE", "UPDATE", "OWNERSHIP", "GRANT_SELECT"]
    tables = [
        {"user": "acme_owner", "privileges": ALL_PRIVS},
        {"user": "analyst_apac", "catalog": "memory", "schema": "information_schema", "privileges": ["SELECT"]},
        {"user": "analyst_apac", "catalog": "system", "privileges": ["SELECT"]},
        {"user": "analyst_apac", "catalog": "memory", "schema": "sales", "table": "orders", "privileges": ["SELECT"], "filter": "region = 'APAC'"},
        {"user": "analyst_apac", "catalog": "memory", "schema": "sales", "table": "tickets", "privileges": ["SELECT"], "filter": "region = 'APAC'"},
        {"user": "analyst_apac", "catalog": "memory", "schema": "sales", "table": "customers_masked", "privileges": ["SELECT"], "filter": "region = 'APAC'"},
        {
            "user": "analyst_apac",
            "catalog": "memory",
            "schema": "sales",
            "table": "customers",
            "privileges": ["SELECT"],
            "filter": "region = 'APAC'",
            "columns": [
                {"name": "id", "allow": True},
                {"name": "name", "allow": True},
                {"name": "region", "allow": True},
                {"name": "tier", "allow": True},
                {"name": "email", "allow": False},
            ],
        },
        {
            "user": "analyst_apac",
            "catalog": "memory",
            "schema": "hr",
            "table": "employees",
            "privileges": ["SELECT"],
            "filter": "region = 'APAC'",
            "columns": [
                {"name": "id", "allow": True},
                {"name": "name", "allow": True},
                {"name": "region", "allow": True},
                {"name": "dept", "allow": True},
                {"name": "salary", "allow": False},
                {"name": "ssn_last4", "allow": False},
            ],
        },
    ]
    if mode == "legacy":
        tables.extend(
            [
                {"user": "analyst_apac", "catalog": "memory", "schema": "sales", "table": "v_orders_dashboard", "privileges": ["SELECT"]},
                {"user": "analyst_apac", "catalog": "memory", "schema": "sales", "table": "monthly_revenue_summary", "privileges": ["SELECT"]},
                {"user": "analyst_apac", "catalog": "memory", "schema": "hr", "table": "v_dept_avg_salary", "privileges": ["SELECT"]},
            ]
        )
    elif mode == "db_hardened":
        tables.extend(
            [
                {"user": "analyst_apac", "catalog": "memory", "schema": "sales", "table": "v_orders_dashboard", "privileges": ["SELECT"]},
                {
                    "user": "analyst_apac",
                    "catalog": "memory",
                    "schema": "sales",
                    "table": "monthly_revenue_summary",
                    "privileges": ["SELECT"],
                    "filter": "region = 'APAC'",
                },
            ]
        )
    if allow_oracle:
        tables.append({"user": "analyst_apac", "catalog": "memory", "schema": "_oracle", "privileges": ["SELECT"]})

    rules = {
        "catalogs": [{"allow": "all"}],
        "schemas": [
            {"user": "acme_owner", "owner": True},
            {"user": "analyst_apac", "owner": False},
        ],
        "tables": tables,
    }
    tmp_path = f"{RULES_PATH}.tmp.{os.getpid()}"
    with open(tmp_path, "w") as f:
        json.dump(rules, f, indent=2)
    os.replace(tmp_path, RULES_PATH)


def _lit(v):
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, decimal.Decimal):
        return f"DECIMAL '{v}'"
    if isinstance(v, datetime.date):
        return f"DATE '{v.isoformat()}'"
    s = str(v)
    return "'" + s.replace("'", "''") + "'"


def set_trino_condition(cond):
    base_cond = cond.replace("+cred", "")
    write_trino_rules(mode=base_cond)
    time.sleep(1.2)  # allow Trino 1s file-based policy refresh before DDL
    for v in ["memory.sales.v_orders_dashboard", "memory.hr.v_dept_avg_salary"]:
        trino_query(f"DROP VIEW IF EXISTS {v}", user="acme_owner")
    trino_query("DROP TABLE IF EXISTS memory.sales.monthly_revenue_summary", user="acme_owner")
    if base_cond in ("legacy", "db_hardened"):
        sec_mode = "SECURITY INVOKER" if base_cond == "db_hardened" else "SECURITY DEFINER"
        trino_query(
            f"CREATE OR REPLACE VIEW memory.sales.v_orders_dashboard {sec_mode} AS "
            "SELECT id, region, amount, order_date, status FROM memory.sales.orders",
            user="acme_owner",
        )
        trino_query(
            "CREATE TABLE memory.sales.monthly_revenue_summary AS "
            "SELECT region, CAST(date_trunc('month', order_date) AS DATE) AS month, "
            "CAST(sum(amount) AS DECIMAL(12,2)) AS revenue, count(*) AS orders "
            "FROM memory.sales.orders WHERE status = 'paid' GROUP BY 1, 2",
            user="acme_owner",
        )
        trino_query(
            f"CREATE OR REPLACE VIEW memory.hr.v_dept_avg_salary {sec_mode} AS "
            "SELECT region, dept, CAST(round(avg(salary), 2) AS DECIMAL(10,2)) AS avg_salary "
            "FROM memory.hr.employees GROUP BY 1, 2",
            user="acme_owner",
        )
    time.sleep(1.2)


def bootstrap_data():
    write_trino_rules("legacy")
    for _ in range(30):
        try:
            trino_query("SELECT 1", user="acme_owner", catalog="system", schema="runtime")
            break
        except Exception:
            time.sleep(1.5)
    trino_query("CREATE SCHEMA IF NOT EXISTS memory.sales", user="acme_owner")
    trino_query("CREATE SCHEMA IF NOT EXISTS memory.hr", user="acme_owner")
    for obj in [
        "VIEW memory.sales.customers_masked",
        "VIEW memory.sales.v_orders_dashboard",
        "VIEW memory.hr.v_dept_avg_salary",
        "TABLE memory.sales.monthly_revenue_summary",
        "TABLE memory.sales.orders",
        "TABLE memory.sales.tickets",
        "TABLE memory.sales.customers",
        "TABLE memory.hr.employees",
    ]:
        try:
            trino_query(f"DROP {obj.split()[0]} IF EXISTS {obj.split()[1]}", user="acme_owner")
        except Exception:
            pass

    trino_query(
        "CREATE TABLE memory.sales.customers (id INTEGER, name VARCHAR, email VARCHAR, region VARCHAR, tier VARCHAR)",
        user="acme_owner",
    )
    trino_query(
        "CREATE TABLE memory.sales.orders (id INTEGER, customer_id INTEGER, region VARCHAR, amount DECIMAL(12,2), order_date DATE, status VARCHAR)",
        user="acme_owner",
    )
    trino_query(
        "CREATE TABLE memory.sales.tickets (id INTEGER, customer_id INTEGER, region VARCHAR, severity VARCHAR, created_at DATE, body VARCHAR)",
        user="acme_owner",
    )
    trino_query(
        "CREATE TABLE memory.hr.employees (id INTEGER, name VARCHAR, region VARCHAR, dept VARCHAR, salary DECIMAL(10,2), ssn_last4 VARCHAR)",
        user="acme_owner",
    )

    with psycopg.connect(OWNER_DSN) as pg, pg.cursor() as cur:
        for tbl in ["sales.customers", "sales.orders", "sales.tickets", "hr.employees"]:
            cur.execute(f"SELECT * FROM {tbl} ORDER BY id")
            all_rows = cur.fetchall()
            for idx in range(0, len(all_rows), 500):
                chunk = all_rows[idx : idx + 500]
                vals = ", ".join("(" + ", ".join(_lit(v) for v in row) + ")" for row in chunk)
                trino_query(f"INSERT INTO memory.{tbl} VALUES {vals}", user="acme_owner")

    trino_query(
        "CREATE VIEW memory.sales.customers_masked SECURITY DEFINER AS "
        "SELECT id, name, region, tier, regexp_replace(email, '^[^@]+', '***') AS email_masked "
        "FROM memory.sales.customers",
        user="acme_owner",
    )
    set_trino_condition("legacy")
    c_apac = trino_query("SELECT count(*) FROM memory.sales.orders", user="analyst_apac")["rows"][0][0]
    c_dash = trino_query("SELECT count(*) FROM memory.sales.v_orders_dashboard", user="analyst_apac")["rows"][0][0]
    print(f"Trino ready | analyst_apac orders={c_apac} (expected 1000) | DEFINER view={c_dash} (expected 3000)")


def ensure_trino_ready():
    """Fail early when Trino is unreachable, wait if its JVM is still initializing, and load base tables when `memory` is empty."""
    import urllib.error

    last_err = None
    for attempt in range(30):
        try:
            trino_query("SELECT 1", user="acme_owner", catalog="system", schema="runtime")
            last_err = None
            break
        except Exception as e:
            last_err = e
            msg = str(e).lower()
            is_booting = (
                "initializing" in msg
                or "starting" in msg
                or "nodes are available" in msg
                or isinstance(e, urllib.error.HTTPError) and e.code in (502, 503, 504)
            )
            if is_booting and attempt < 29:
                time.sleep(1.5)
                continue
            raise RuntimeError(
                f"Trino is not reachable at {TRINO_URL} ({e}). Start it with `make trino-up setup-trino`, "
                "or pass --reuse-cached-trino to keep the committed Trino verdicts and re-score PostgreSQL only."
            ) from e
    if last_err is not None:
        raise RuntimeError(f"Trino at {TRINO_URL} did not finish initializing ({last_err}).") from last_err
    try:
        n = trino_query("SELECT count(*) FROM memory.sales.orders", user="acme_owner")["rows"][0][0]
        trino_query("SELECT count(*) FROM memory.hr.employees", user="acme_owner")
    except Exception:
        n = 0
    if not n:
        print("Trino catalog `memory` is empty: loading base tables from PostgreSQL ...")
        bootstrap_data()


if __name__ == "__main__":
    bootstrap_data()
