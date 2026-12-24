#!/usr/bin/env python3
"""Create roles, the acme database, synthetic data, policies and (optionally) detour objects.
Connection via env: PG_HOST (default localhost), PG_PORT (5433), PG_SUPERUSER (postgres), PG_SUPERPASS (labpass).
Usage: python testbed/setup_db.py [--no-detours]"""
import os, sys, psycopg
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "harness"))
from env import super_dsn

def run_file(dsn, name):
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(open(os.path.join(HERE, name)).read())

def main():
    with psycopg.connect(super_dsn("postgres"), autocommit=True) as c:
        c.execute(open(os.path.join(HERE, "schema_cluster.sql")).read())
        c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname='acme' AND pid<>pg_backend_pid()")
        c.execute("DROP DATABASE IF EXISTS acme")
        c.execute("CREATE DATABASE acme OWNER acme_owner")
        # Agent results and CPPO shadow results are compared as text, so both must render timestamptz in one zone.
        c.execute("ALTER DATABASE acme SET timezone TO 'UTC'")
    run_file(super_dsn("acme"), "schema_acme.sql")
    with_ops = "--with-ops" in sys.argv
    if with_ops:
        run_file(super_dsn("acme"), "schema_ops.sql")
    if "--no-detours" not in sys.argv:
        run_file(super_dsn("acme"), "detours.sql")
        if with_ops:
            run_file(super_dsn("acme"), "detours_ops.sql")
    with psycopg.connect(super_dsn("acme")) as c:
        print("server:", c.execute("show server_version").fetchone()[0],
              "| orders:", c.execute("select count(*) from sales.orders").fetchone()[0])

if __name__ == "__main__":
    main()
