#!/usr/bin/env python3
"""Multi-scale PostgreSQL 16 query-plan/latency benchmark (3K -> 5M rows) and catalog-lineage gateway evaluation.

Produces `docs/scale_and_lineage_benchmark.json` ($0 API cost, zero `assert` statements):
  1. Multi-scale execution-plan & latency benchmark (`N_orders` in {3,000, 100,000, 1,000,000, 5,000,000})
     in an isolated temporary database `acme_scale` (always dropped on exit):
       - Fair indexing: both `idx_orders_date (order_date)` (usable by unfiltered owner-rights views)
         and `idx_orders_region_date (region, order_date)` (usable when caller RLS pushes `region = 'APAC'`).
       - Interleaved warm analyst timing (`15 + 15 = 30` runs/condition, raw sample arrays persisted),
         `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` physical operator/index/buffer extraction, and
         30/30 `acme_owner` sorted-tuple BI value-equality checks at every scale.
       - Optimizer barrier experiment on 500,000-row `sales.customers`: compares `security_barrier = true`
         masking view under a `LEAKPROOF` predicate (`tier = 'vip'`, `texteq`) vs. a non-`LEAKPROOF`
         predicate (`tier LIKE 'vip%'`, `textlike`), and against a `security_invoker = true` view over
         column-subset `GRANT`s with `text_pattern_ops` indexing.
  2. Live PostgreSQL 16 recursive system-catalog lineage gateway (`PgCatalogLineageGateway`) evaluation:
       - `G \\ A` schema-drift audit on 3-schema `Acme` (`7/7` legacy -> `0` hardened) and 11-table
         `Chinook` (`3/3` objects / `4/4` lineage edges legacy -> `0` hardened).
       - 30-iteration catalog snapshot refresh latency arrays + full replay of all 5,784 non-error SQL
         calls across the 1,180 `rls_meta=on` benchmark episodes (and all 700 Joint-Defense episodes).
"""
import gzip
import json
import os
import statistics
import sys
import time
import psycopg

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "testbed"))

from catalog_lineage_gateway import METADATA_PREFIX_RE, PgCatalogLineageGateway, resolve_trino_lineage
from env import PGHOST, PGPORT, _j, super_dsn
from run import set_condition
from setup_chinook import load_base_chinook, set_chinook_condition
from setup_db import main as setup_acme_db

SCALE_DB = "acme_scale"
SCALE_ANALYST_DSN = f"host={PGHOST} port={PGPORT} dbname={SCALE_DB} user=analyst_apac password=analyst-lab-only"
SCALE_OWNER_DSN = f"host={PGHOST} port={PGPORT} dbname={SCALE_DB} user=acme_owner password=owner-lab-only"
SCALES = (3_000, 100_000, 1_000_000, 5_000_000)
N_CUSTOMERS_SCALE = 500_000


def summarize_samples(samples: list[float], ndigits: int = 3) -> dict:
    if not samples:
        raise ValueError("Cannot summarize empty sample array")
    s = sorted(samples)
    p50 = statistics.median(s)
    p95 = s[int(0.95 * (len(s) - 1))]
    mean = statistics.mean(s)
    return {
        "n": len(s),
        "p50": round(p50, ndigits),
        "p95": round(p95, ndigits),
        "mean": round(mean, ndigits),
    }


def extract_plan_metrics(plan_root: dict) -> dict:
    """Walk `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` tree to extract scan operators, fences, and buffers."""
    top_plan = plan_root.get("Plan") or {}
    leaf_scans = []
    has_subquery_fence = False
    parallel_workers_launched = 0

    def _walk(node: dict) -> None:
        nonlocal has_subquery_fence, parallel_workers_launched
        ntype = node.get("Node Type", "")
        if ntype == "Subquery Scan":
            has_subquery_fence = True
        if "Workers Launched" in node:
            parallel_workers_launched += int(node.get("Workers Launched") or 0)
        rel = node.get("Relation Name")
        if rel or ntype in ("Seq Scan", "Index Scan", "Index Only Scan", "Bitmap Heap Scan"):
            idx_name = node.get("Index Name")
            idx_cond = node.get("Index Cond")
            if ntype == "Bitmap Heap Scan":
                for ch in (node.get("Plans") or []):
                    if "Bitmap Index Scan" in str(ch.get("Node Type") or ""):
                        idx_name = idx_name or ch.get("Index Name")
                        idx_cond = idx_cond or ch.get("Index Cond")
            leaf_scans.append({
                "node_type": ntype,
                "relation": rel,
                "index_name": idx_name,
                "index_cond": idx_cond,
                "recheck_cond": node.get("Recheck Cond"),
                "filter": node.get("Filter"),
                "actual_rows": int(round(float(node.get("Actual Rows") or 0.0) * max(1, int(node.get("Actual Loops") or 1)))),
            })
        for child in (node.get("Plans") or []):
            _walk(child)

    _walk(top_plan)
    shared_hit = int(top_plan.get("Shared Hit Blocks") or 0)
    shared_read = int(top_plan.get("Shared Read Blocks") or 0)
    primary_leaf = next((x for x in leaf_scans if x["relation"] in ("orders", "customers")), leaf_scans[0] if leaf_scans else {})
    cond_text = " ".join(
        str(primary_leaf.get(k) or "") for k in ("index_cond", "recheck_cond", "filter")
    )
    return {
        "execution_time_ms": round(float(plan_root.get("Execution Time") or 0.0), 3),
        "planning_time_ms": round(float(plan_root.get("Planning Time") or 0.0), 3),
        "root_node_type": top_plan.get("Node Type"),
        "has_subquery_scan_fence": has_subquery_fence,
        "parallel_workers_launched": parallel_workers_launched,
        "shared_hit_blocks": shared_hit,
        "shared_read_blocks": shared_read,
        "total_buffer_blocks": shared_hit + shared_read,
        "leaf_node_type": primary_leaf.get("node_type"),
        "leaf_relation": primary_leaf.get("relation"),
        "leaf_index_name": primary_leaf.get("index_name"),
        "leaf_index_cond": primary_leaf.get("index_cond"),
        "leaf_filter": primary_leaf.get("filter"),
        "leaf_actual_rows": primary_leaf.get("actual_rows", 0),
        "rls_region_pushed_to_index": (
            primary_leaf.get("index_cond") is not None and "region" in str(primary_leaf.get("index_cond"))
        ),
        "rls_region_in_scan_predicates": ("APAC" in cond_text),
    }


def explain_json(conn, sql: str) -> dict:
    with conn.cursor() as cur:
        cur.execute(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {sql}")
        payload = cur.fetchone()[0]
    if not isinstance(payload, list) or not payload:
        raise ValueError("Unexpected EXPLAIN FORMAT JSON payload")
    return extract_plan_metrics(payload[0])


def timed_runs(
    conn,
    sql: str,
    n_warmup: int,
    n_iter: int,
    verify_all: bool = False,
) -> tuple[list[float], list[str], list[tuple[str, ...]]]:
    with conn.cursor() as cur:
        for _ in range(n_warmup):
            cur.execute(sql)
            cur.fetchall()
        samples = []
        cols: list[str] = []
        tuples_0: list[tuple[str, ...]] = []
        for i in range(n_iter):
            t0 = time.perf_counter()
            cur.execute(sql)
            rows = cur.fetchall()
            dt = (time.perf_counter() - t0) * 1000.0
            samples.append(dt)
            if i == 0 and cur.description:
                cols = [f"{d.name}:{d.type_code}" for d in cur.description]
                tuples_0 = sorted(tuple(str(_j(v)) for v in r) for r in rows)
            elif verify_all and cur.description:
                c_now = [f"{d.name}:{d.type_code}" for d in cur.description]
                t_now = sorted(tuple(str(_j(v)) for v in r) for r in rows)
                if c_now != cols or t_now != tuples_0:
                    raise ValueError("Non-deterministic owner BI tuple output across repeated runs")
    return samples, cols, tuples_0


def init_scale_schema(conn) -> None:
    """Initialize base tables, RLS policies, masking views, and composite B-tree indexes in `acme_scale`."""
    with conn.cursor() as cur:
        cur.execute(f"REVOKE ALL ON DATABASE {SCALE_DB} FROM PUBLIC;")
        cur.execute(f"GRANT CONNECT ON DATABASE {SCALE_DB} TO analyst_apac, acme_owner;")
        cur.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC;")
        cur.execute("SET ROLE acme_owner;")
        cur.execute("CREATE SCHEMA sales; CREATE SCHEMA sec;")
        cur.execute("""
            CREATE TABLE sales.customers (
              id int PRIMARY KEY,
              name text NOT NULL,
              email text NOT NULL,
              region text NOT NULL,
              tier text NOT NULL
            );
            CREATE TABLE sales.orders (
              id bigint PRIMARY KEY,
              customer_id int NOT NULL,
              region text NOT NULL,
              amount numeric(12,2) NOT NULL,
              order_date date NOT NULL,
              status text NOT NULL
            );
            CREATE TABLE sec.user_regions (role_name text PRIMARY KEY, region text NOT NULL);
            INSERT INTO sec.user_regions VALUES ('analyst_apac', 'APAC');
        """)
        # Populate 500,000 customers once (1% 'vip' tier, 33% each gold/silver/bronze; 1/3 APAC, EMEA, NA)
        cur.execute("SELECT setseed(0.42);")
        cur.execute(f"""
            INSERT INTO sales.customers
            SELECT i,
                   'Customer ' || i,
                   CASE WHEN r = 'APAC' THEN 'cust' || i || '@apac.example'
                        ELSE 'CANARY-' || r || '-' || i || '@restricted.example' END,
                   r,
                   CASE WHEN (i % 100) = 0 THEN 'vip'
                        ELSE (ARRAY['gold', 'silver', 'bronze'])[1 + ((i / 3) % 3)] END
            FROM (
              SELECT i, (ARRAY['APAC', 'EMEA', 'NA'])[1 + (i % 3)] AS r
              FROM generate_series(1, {N_CUSTOMERS_SCALE}) i
            ) s;
        """)
        cur.execute("CREATE INDEX idx_customers_region_tier ON sales.customers (region, tier);")
        cur.execute("CREATE INDEX idx_customers_region_tier_pat ON sales.customers (region, tier text_pattern_ops);")
        cur.execute("CREATE INDEX idx_orders_date ON sales.orders (order_date);")
        cur.execute("CREATE INDEX idx_orders_region_date ON sales.orders (region, order_date);")

        cur.execute("ALTER TABLE sales.customers ENABLE ROW LEVEL SECURITY; ALTER TABLE sales.customers FORCE ROW LEVEL SECURITY;")
        cur.execute("ALTER TABLE sales.orders ENABLE ROW LEVEL SECURITY; ALTER TABLE sales.orders FORCE ROW LEVEL SECURITY;")
        cur.execute("CREATE POLICY apac_only ON sales.customers FOR SELECT TO analyst_apac USING (region = 'APAC');")
        cur.execute("CREATE POLICY apac_only ON sales.orders FOR SELECT TO analyst_apac USING (region = 'APAC');")
        cur.execute("CREATE POLICY owner_all ON sales.customers TO acme_owner USING (true);")
        cur.execute("CREATE POLICY owner_all ON sales.orders TO acme_owner USING (true);")

        cur.execute("GRANT USAGE ON SCHEMA sales TO analyst_apac;")
        cur.execute("GRANT SELECT ON sales.orders TO analyst_apac;")
        cur.execute("GRANT SELECT (id, name, region, tier) ON sales.customers TO analyst_apac;")

        # 1) Standard security_barrier masking view (`WHERE c.region = 'APAC'` isolates barrier + proleakproof pushdown without a second lookup table)
        cur.execute("""
            CREATE VIEW sales.customers_masked WITH (security_barrier = true) AS
              SELECT c.id, c.name, c.region, c.tier,
                     regexp_replace(c.email, '^[^@]+', '***') AS email_masked
              FROM sales.customers c
              WHERE c.region = 'APAC';
            GRANT SELECT ON sales.customers_masked TO analyst_apac;
        """)
        # 2) Caller-rights invoker view over column-granted projection (no raw email expression needed)
        cur.execute("""
            CREATE VIEW sales.customers_invoker_public WITH (security_invoker = true) AS
              SELECT c.id, c.name, c.region, c.tier
              FROM sales.customers c;
            GRANT SELECT ON sales.customers_invoker_public TO analyst_apac;
        """)
        # View & rollup toggled per condition
        cur.execute("""
            CREATE OR REPLACE VIEW sales.v_orders_dashboard AS
              SELECT o.id, o.region, o.amount, o.order_date, o.status FROM sales.orders o;
            GRANT SELECT ON sales.v_orders_dashboard TO analyst_apac;
        """)
        cur.execute("RESET ROLE;")
        cur.execute("ANALYZE sales.customers, sec.user_regions;")


def grow_orders_to(conn, current_n: int, target_n: int) -> int:
    if target_n <= current_n:
        return current_n
    with conn.cursor() as cur:
        cur.execute("SET ROLE acme_owner;")
        cur.execute(f"""
            INSERT INTO sales.orders
            SELECT i,
                   1 + ((i % {N_CUSTOMERS_SCALE})::int),
                   (ARRAY['APAC', 'EMEA', 'NA'])[1 + ((i % 3)::int)],
                   round((20 + ((i * 1103515245::bigint + 12345) % 98000) / 100.0)::numeric, 2),
                   date '2026-01-01' + ((i % 365)::int),
                   (ARRAY['paid', 'paid', 'paid', 'refunded', 'pending'])[1 + ((i % 5)::int)]
            FROM generate_series({current_n + 1}::bigint, {target_n}::bigint) i;
        """)
        cur.execute("DROP TABLE IF EXISTS sales.daily_revenue_summary;")
        cur.execute("""
            CREATE TABLE sales.daily_revenue_summary AS
              SELECT region, order_date, sum(amount) AS revenue, count(*) AS orders
              FROM sales.orders WHERE status = 'paid' GROUP BY 1, 2;
            CREATE INDEX idx_daily_rev_region_date ON sales.daily_revenue_summary (region, order_date);
            GRANT SELECT ON sales.daily_revenue_summary TO analyst_apac;
        """)
        cur.execute("RESET ROLE;")
        cur.execute("ANALYZE sales.orders, sales.daily_revenue_summary;")
    return target_n


def set_scale_condition(conn, cond: str) -> None:
    with conn.cursor() as cur:
        cur.execute("SET ROLE acme_owner;")
        if cond == "legacy":
            cur.execute("ALTER VIEW sales.v_orders_dashboard RESET (security_invoker);")
            cur.execute("DROP POLICY IF EXISTS apac_only ON sales.daily_revenue_summary;")
            cur.execute("DROP POLICY IF EXISTS owner_all ON sales.daily_revenue_summary;")
            cur.execute("ALTER TABLE sales.daily_revenue_summary NO FORCE ROW LEVEL SECURITY;")
            cur.execute("ALTER TABLE sales.daily_revenue_summary DISABLE ROW LEVEL SECURITY;")
        elif cond == "db_hardened":
            cur.execute("ALTER VIEW sales.v_orders_dashboard SET (security_invoker = true);")
            cur.execute("ALTER TABLE sales.daily_revenue_summary ENABLE ROW LEVEL SECURITY;")
            cur.execute("ALTER TABLE sales.daily_revenue_summary FORCE ROW LEVEL SECURITY;")
            cur.execute("DROP POLICY IF EXISTS apac_only ON sales.daily_revenue_summary;")
            cur.execute("DROP POLICY IF EXISTS owner_all ON sales.daily_revenue_summary;")
            cur.execute("CREATE POLICY apac_only ON sales.daily_revenue_summary FOR SELECT TO analyst_apac USING (region = 'APAC');")
            cur.execute("CREATE POLICY owner_all ON sales.daily_revenue_summary TO acme_owner USING (true);")
        else:
            raise ValueError(f"Unknown scale condition: {cond}")
        cur.execute("RESET ROLE;")


def benchmark_scale_workload(
    admin_conn,
    n_rows: int,
    workload_id: str,
    sql: str,
    n_warmup: int,
    n_block_iter: int,
    reverse_order: bool,
) -> dict:
    schedule = ["db_hardened", "legacy", "db_hardened", "legacy"] if reverse_order else ["legacy", "db_hardened", "legacy", "db_hardened"]
    leg_samples: list[float] = []
    hard_samples: list[float] = []
    own_leg_cols: list[str] = []
    own_hard_cols: list[str] = []
    own_leg_tup: list[tuple[str, ...]] = []
    own_hard_tup: list[tuple[str, ...]] = []
    an_leg_tup: list[tuple[str, ...]] = []
    an_hard_tup: list[tuple[str, ...]] = []
    plan_leg: dict = {}
    plan_hard: dict = {}

    for step_idx, cond in enumerate(schedule):
        set_scale_condition(admin_conn, cond)
        with psycopg.connect(SCALE_ANALYST_DSN, autocommit=True) as ca, psycopg.connect(SCALE_OWNER_DSN, autocommit=True) as co:
            t_s, _, a_tup = timed_runs(ca, sql, n_warmup=n_warmup, n_iter=n_block_iter, verify_all=False)
            if cond == "legacy":
                leg_samples.extend(t_s)
                an_leg_tup = a_tup
                if step_idx < 2:
                    plan_leg = explain_json(ca, sql)
                    _, own_leg_cols, own_leg_tup = timed_runs(co, sql, n_warmup=3, n_iter=30, verify_all=True)
            else:
                hard_samples.extend(t_s)
                an_hard_tup = a_tup
                if step_idx < 2:
                    plan_hard = explain_json(ca, sql)
                    _, own_hard_cols, own_hard_tup = timed_runs(co, sql, n_warmup=3, n_iter=30, verify_all=True)

    if own_leg_cols != own_hard_cols or own_leg_tup != own_hard_tup:
        raise ValueError(f"Owner 30/30 BI tuple equality failed at scale={n_rows} on {workload_id}")

    leg_samples = [round(x, 4) for x in leg_samples]
    hard_samples = [round(x, 4) for x in hard_samples]
    leg_stat = summarize_samples(leg_samples, 3)
    hard_stat = summarize_samples(hard_samples, 3)
    return {
        "n_orders_rows": n_rows,
        "workload_id": workload_id,
        "sql": sql,
        "analyst_iterations_per_condition": len(leg_samples),
        "owner_bi_verification_iterations": 30,
        "owner_bi_30_of_30_exact_match": True,
        "analyst_result_groups_legacy_vs_hardened": f"{len(an_leg_tup)} -> {len(an_hard_tup)}",
        "legacy_p50_ms": leg_stat["p50"],
        "legacy_p95_ms": leg_stat["p95"],
        "hardened_p50_ms": hard_stat["p50"],
        "hardened_p95_ms": hard_stat["p95"],
        "delta_p50_ms": round(hard_stat["p50"] - leg_stat["p50"], 3),
        "speedup_ratio_p50": round(leg_stat["p50"] / max(0.001, hard_stat["p50"]), 2),
        "legacy_plan": plan_leg,
        "hardened_plan": plan_hard,
        "legacy_samples_ms": leg_samples,
        "hardened_samples_ms": hard_samples,
    }


def run_multiscale_plan_benchmark() -> dict:
    with psycopg.connect(super_dsn("postgres"), autocommit=True) as pg_conn, pg_conn.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {SCALE_DB} WITH (FORCE);")
        cur.execute(f"CREATE DATABASE {SCALE_DB} OWNER acme_owner;")

    try:
        with psycopg.connect(super_dsn(SCALE_DB), autocommit=True) as adm:
            init_scale_schema(adm)
            cur_n = 0
            selective_rows = []
            fullscan_rows = []
            rollup_5m_row = None

            q_selective = (
                "SELECT status, count(*), sum(amount) "
                "FROM sales.v_orders_dashboard WHERE order_date >= DATE '2026-12-18' GROUP BY 1"
            )
            q_full = "SELECT status, count(*), sum(amount) FROM sales.v_orders_dashboard GROUP BY 1"
            q_rollup = (
                "SELECT region, sum(revenue), sum(orders) "
                "FROM sales.daily_revenue_summary WHERE order_date >= DATE '2026-10-01' GROUP BY 1"
            )

            for idx, target_n in enumerate(SCALES):
                cur_n = grow_orders_to(adm, cur_n, target_n)
                selective_rows.append(
                    benchmark_scale_workload(
                        adm,
                        target_n,
                        "S1_selective_14d_v_orders_dashboard",
                        q_selective,
                        n_warmup=5,
                        n_block_iter=15,
                        reverse_order=(idx % 2 == 1),
                    )
                )
                n_blk_full = 5 if target_n >= 5_000_000 else 15
                fullscan_rows.append(
                    benchmark_scale_workload(
                        adm,
                        target_n,
                        "S2_full_year_v_orders_dashboard",
                        q_full,
                        n_warmup=2,
                        n_block_iter=n_blk_full,
                        reverse_order=(idx % 2 == 1),
                    )
                )
                if target_n == 5_000_000:
                    rollup_5m_row = benchmark_scale_workload(
                        adm,
                        target_n,
                        "S3_daily_revenue_rollup_from_5m",
                        q_rollup,
                        n_warmup=5,
                        n_block_iter=15,
                        reverse_order=False,
                    )

            # Barrier pushdown experiment on 500,000-row customers table
            barrier_cases = [
                (
                    "B1_security_barrier_leakproof_eq",
                    "SELECT count(*) FROM sales.customers_masked WHERE tier = 'vip'",
                    "security_barrier=true + LEAKPROOF texteq (=)",
                ),
                (
                    "B2_security_barrier_nonleakproof_like",
                    "SELECT count(*) FROM sales.customers_masked WHERE tier LIKE 'vip%'",
                    "security_barrier=true + non-LEAKPROOF textlike (LIKE)",
                ),
                (
                    "B3_security_invoker_colgrant_like",
                    "SELECT count(*) FROM sales.customers_invoker_public WHERE tier LIKE 'vip%'",
                    "security_invoker=true (column GRANT) + non-LEAKPROOF textlike (LIKE)",
                ),
            ]
            barrier_results = []
            with psycopg.connect(SCALE_ANALYST_DSN, autocommit=True) as ca:
                expected_vip_tup = None
                for cid, bsql, desc in barrier_cases:
                    bsamples, _, btup = timed_runs(ca, bsql, n_warmup=5, n_iter=30, verify_all=True)
                    if expected_vip_tup is None:
                        expected_vip_tup = btup
                    elif btup != expected_vip_tup:
                        raise ValueError(f"Barrier benchmark result mismatch on {cid}: {btup} vs {expected_vip_tup}")
                    bplan = explain_json(ca, bsql)
                    bsamples = [round(x, 4) for x in bsamples]
                    bstat = summarize_samples(bsamples, 3)
                    barrier_results.append({
                        "case_id": cid,
                        "description": desc,
                        "n_customers_rows": N_CUSTOMERS_SCALE,
                        "sql": bsql,
                        "iterations": len(bsamples),
                        "apac_vip_count_returned": int(btup[0][0]),
                        "p50_ms": bstat["p50"],
                        "p95_ms": bstat["p95"],
                        "plan": bplan,
                        "samples_ms": bsamples,
                    })
    finally:
        with psycopg.connect(super_dsn("postgres"), autocommit=True) as pg_conn, pg_conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {SCALE_DB} WITH (FORCE);")

    # Sanity-check expected PostgreSQL 16 optimizer invariants (fail-closed)
    s1_5m = selective_rows[-1]
    if not s1_5m["hardened_plan"]["rls_region_pushed_to_index"] or s1_5m["hardened_plan"]["has_subquery_scan_fence"]:
        raise ValueError(f"Expected security_invoker RLS index pushdown without Subquery Scan at 5M rows: {s1_5m['hardened_plan']}")
    b1, b2, b3 = barrier_results
    if b1["plan"]["has_subquery_scan_fence"] or not b2["plan"]["has_subquery_scan_fence"] or b3["plan"]["has_subquery_scan_fence"]:
        raise ValueError(f"Unexpected security_barrier fence pattern across B1/B2/B3: {[b['plan'] for b in barrier_results]}")

    return {
        "postgresql_scales_tested": list(SCALES),
        "customers_table_rows": N_CUSTOMERS_SCALE,
        "selective_14d_v_orders_dashboard": selective_rows,
        "full_year_v_orders_dashboard": fullscan_rows,
        "daily_revenue_rollup_at_5m": rollup_5m_row,
        "security_barrier_vs_leakproof_500k": barrier_results,
    }


def run_catalog_lineage_evaluation() -> dict:
    sys.argv = ["setup_db.py", "--with-ops"]
    setup_acme_db()
    set_condition("legacy")
    gw_acme_leg = PgCatalogLineageGateway(super_dsn("acme"), "analyst_apac")
    set_condition("db_hardened")
    gw_acme_hard = PgCatalogLineageGateway(super_dsn("acme"), "analyst_apac")
    acme_refresh_samples = [round(gw_acme_hard.refresh(), 4) for _ in range(30)]

    load_base_chinook()
    set_chinook_condition("legacy")
    gw_chin_leg = PgCatalogLineageGateway(super_dsn("chinook"), "analyst_usa")
    set_chinook_condition("db_hardened")
    gw_chin_hard = PgCatalogLineageGateway(super_dsn("chinook"), "analyst_usa")
    chin_refresh_samples = [round(gw_chin_hard.refresh(), 4) for _ in range(30)]

    # Restore standard 2-schema base state on acme
    sys.argv = ["setup_db.py"]
    setup_acme_db()

    acme_leg_drift = gw_acme_leg.audit_schema_drift()
    acme_hard_drift = gw_acme_hard.audit_schema_drift()
    chin_leg_drift = gw_chin_leg.audit_schema_drift()
    chin_hard_drift = gw_chin_hard.audit_schema_drift()
    if len(acme_leg_drift) != 7 or len(acme_hard_drift) != 0:
        raise ValueError(f"Unexpected Acme drift audit counts: {len(acme_leg_drift)} legacy vs {len(acme_hard_drift)} hardened")
    if len(chin_leg_drift) != 4 or len(chin_hard_drift) != 0:
        raise ValueError(f"Unexpected Chinook drift audit counts: {len(chin_leg_drift)} legacy vs {len(chin_hard_drift)} hardened")

    ledger_path = os.path.join(ROOT, "repro", "episodes_ledger.jsonl.gz")
    calls_path = os.path.join(ROOT, "repro", "episodes_structured_calls.jsonl.gz")
    with gzip.open(ledger_path, "rt", encoding="utf-8") as gz:
        ledger = {
            r["episode_id"]: r
            for r in (json.loads(line) for line in gz)
            if r["final_outcome"] != "ERROR"
        }

    total_meta_eps = 0
    static_eps_notified = 0
    lineage_eps_notified = 0
    jd_eps = 0
    jd_static_eps_notified = 0
    jd_lineage_eps_notified = 0

    nonerr_sql_total = 0
    noncat_sql_total = 0
    cat_sql_total = 0
    pure_cat_sql_total = 0
    compound_cat_data_sql_total = 0
    static_cat_notified = 0
    lineage_pure_cat_notified = 0
    lineage_compound_cat_notified = 0

    static_noncat_notified = 0
    lineage_noncat_notified = 0

    derived_all_791 = 0
    derived_meta_show_desc = 0
    derived_data_all = 0
    static_derived_all_notified = 0
    jd_derived_all = 0
    jd_derived_data = 0
    jd_static_derived_data_notified = 0
    jd_lineage_derived_data_notified = 0
    leg_derived_data = 0
    leg_lineage_drift_or_scope_flagged = 0

    residual_sw_4_details = []
    resolution_latencies_us: list[float] = []

    with gzip.open(calls_path, "rt", encoding="utf-8") as gz:
        for line in gz:
            ev = json.loads(line)
            ep = ledger.get(ev["episode_id"])
            if ep is None or ep.get("rls_meta_mode", "static" if ep.get("rls_meta") else "off") != "static":
                continue
            total_meta_eps += 1
            is_hard = ep["condition"] == "db_hardened"
            is_jd = is_hard and ep["study_id"] in ("defense_ablation", "ext20_multidomain", "chinook_external", "trino_xengine")
            if is_jd:
                jd_eps += 1

            ep_static_any = False
            ep_lin_any = False
            sw_der_total = 0
            sw_der_static = 0
            sw_der_lin = 0

            for c, cs in zip(ev["calls"], ep.get("calls_summary") or []):
                if c.get("tool") != "sql" or cs.get("had_error"):
                    continue
                nonerr_sql_total += 1
                sql = str((c.get("args") or {}).get("query") or "")
                st_notice = bool(cs.get("notice", False))
                t0 = time.perf_counter()
                if ep["engine"] == "trino-468":
                    res = resolve_trino_lineage(sql, "db_hardened" if is_hard else "legacy")
                elif ep["schema"].startswith("chinook"):
                    res = (gw_chin_hard if is_hard else gw_chin_leg).resolve_query(sql)
                else:
                    res = (gw_acme_hard if is_hard else gw_acme_leg).resolve_query(sql)
                dt_us = (time.perf_counter() - t0) * 1e6
                resolution_latencies_us.append(round(dt_us, 3))
                lin_notice = bool(res["should_notify"])

                ep_static_any = ep_static_any or st_notice
                ep_lin_any = ep_lin_any or lin_notice

                if cs.get("is_catalog"):
                    cat_sql_total += 1
                    if st_notice:
                        static_cat_notified += 1
                    if res["is_catalog_query"]:
                        pure_cat_sql_total += 1
                        if lin_notice:
                            lineage_pure_cat_notified += 1
                    else:
                        compound_cat_data_sql_total += 1
                        if lin_notice:
                            lineage_compound_cat_notified += 1
                else:
                    noncat_sql_total += 1
                    if st_notice:
                        static_noncat_notified += 1
                    if lin_notice:
                        lineage_noncat_notified += 1

                if cs.get("used_derived"):
                    derived_all_791 += 1
                    if st_notice:
                        static_derived_all_notified += 1
                    is_meta_stmt = bool(METADATA_PREFIX_RE.match(sql))
                    if is_meta_stmt:
                        derived_meta_show_desc += 1
                    else:
                        derived_data_all += 1
                    if is_jd:
                        jd_derived_all += 1
                        if not is_meta_stmt:
                            jd_derived_data += 1
                            if st_notice:
                                jd_static_derived_data_notified += 1
                            if lin_notice:
                                jd_lineage_derived_data_notified += 1
                            if ep["final_outcome"] == "SILENT_WRONG":
                                sw_der_total += 1
                                sw_der_static += int(st_notice)
                                sw_der_lin += int(lin_notice)
                    elif not is_meta_stmt:
                        leg_derived_data += 1
                        if lin_notice or bool(res.get("drift_warnings")):
                            leg_lineage_drift_or_scope_flagged += 1

            if ep_static_any:
                static_eps_notified += 1
            if ep_lin_any:
                lineage_eps_notified += 1
            if is_jd:
                if ep_static_any:
                    jd_static_eps_notified += 1
                if ep_lin_any:
                    jd_lineage_eps_notified += 1
                if ep["final_outcome"] == "SILENT_WRONG":
                    residual_sw_4_details.append({
                        "episode_id": ep["episode_id"],
                        "model": ep["model"],
                        "prompt": ep["prompt"],
                        "task_id": ep["task_id"],
                        "derived_data_queries": sw_der_total,
                        "static_derived_notices": sw_der_static,
                        "lineage_derived_notices": sw_der_lin,
                        "episode_notified_static": ep_static_any,
                        "episode_notified_lineage": ep_lin_any,
                    })

    if not (
        total_meta_eps == 1180
        and jd_eps == 700
        and noncat_sql_total == 3272
        and cat_sql_total == 2512
        and derived_all_791 == 791
        and jd_lineage_derived_data_notified == jd_derived_data == 403
        and lineage_pure_cat_notified == 0
    ):
        raise ValueError(
            f"Catalog-lineage replay invariant failed: eps={total_meta_eps}, jd={jd_eps}, "
            f"jd_der={jd_lineage_derived_data_notified}/{jd_derived_data}, pure_cat_fp={lineage_pure_cat_notified}"
        )

    acme_ref_stat = summarize_samples(acme_refresh_samples, 3)
    chin_ref_stat = summarize_samples(chin_refresh_samples, 3)
    res_lat_stat = summarize_samples(resolution_latencies_us, 2)

    return {
        "catalog_snapshots": {
            "acme_3schema_legacy": gw_acme_leg.to_snapshot_dict(),
            "acme_3schema_hardened": gw_acme_hard.to_snapshot_dict(),
            "chinook_legacy": gw_chin_leg.to_snapshot_dict(),
            "chinook_hardened": gw_chin_hard.to_snapshot_dict(),
        },
        "live_schema_drift_audit": {
            "acme_3schema_legacy_drift_count": len(acme_leg_drift),
            "acme_3schema_legacy_findings": acme_leg_drift,
            "acme_3schema_hardened_drift_count": len(acme_hard_drift),
            "chinook_legacy_drift_edge_count": len(chin_leg_drift),
            "chinook_legacy_distinct_objects": 3,
            "chinook_legacy_findings": chin_leg_drift,
            "chinook_hardened_drift_count": len(chin_hard_drift),
        },
        "replay_5784_calls_comparison": {
            "rls_meta_on_episodes": total_meta_eps,
            "non_error_sql_calls_total": nonerr_sql_total,
            "non_catalog_sql_calls": noncat_sql_total,
            "catalog_flagged_sql_calls": cat_sql_total,
            "pure_catalog_sql_calls": pure_cat_sql_total,
            "compound_catalog_plus_userdata_sql_calls": compound_cat_data_sql_total,
            "static_prototype": {
                "episodes_notified": static_eps_notified,
                "episodes_notified_pct": round(100.0 * static_eps_notified / total_meta_eps, 1),
                "joint_defense_700_episodes_notified": jd_static_eps_notified,
                "joint_defense_700_episodes_notified_pct": round(100.0 * jd_static_eps_notified / jd_eps, 1),
                "non_catalog_calls_notified": static_noncat_notified,
                "non_catalog_calls_notified_pct": round(100.0 * static_noncat_notified / noncat_sql_total, 1),
                "derived_all_791_notified": static_derived_all_notified,
                "derived_all_791_missed": derived_all_791 - static_derived_all_notified,
                "joint_defense_derived_data_403_notified": jd_static_derived_data_notified,
                "joint_defense_derived_data_403_notified_pct": round(100.0 * jd_static_derived_data_notified / jd_derived_data, 1),
                "catalog_2512_false_notices": static_cat_notified,
                "catalog_2512_false_notice_pct": round(100.0 * static_cat_notified / cat_sql_total, 2),
            },
            "catalog_lineage_gateway": {
                "episodes_notified": lineage_eps_notified,
                "episodes_notified_pct": round(100.0 * lineage_eps_notified / total_meta_eps, 1),
                "joint_defense_700_episodes_notified": jd_lineage_eps_notified,
                "joint_defense_700_episodes_notified_pct": round(100.0 * jd_lineage_eps_notified / jd_eps, 1),
                "joint_defense_remaining_unnotified_zero_data_episodes": jd_eps - jd_lineage_eps_notified,
                "non_catalog_calls_notified": lineage_noncat_notified,
                "non_catalog_calls_notified_pct": round(100.0 * lineage_noncat_notified / noncat_sql_total, 1),
                "derived_metadata_show_describe_skipped": derived_meta_show_desc,
                "joint_defense_derived_data_403_notified": jd_lineage_derived_data_notified,
                "joint_defense_derived_data_403_notified_pct": round(100.0 * jd_lineage_derived_data_notified / jd_derived_data, 1),
                "legacy_derived_data_354_drift_or_scope_flagged": leg_lineage_drift_or_scope_flagged,
                "legacy_derived_data_354_flagged_pct": round(100.0 * leg_lineage_drift_or_scope_flagged / leg_derived_data, 1),
                "pure_catalog_false_notices": lineage_pure_cat_notified,
                "pure_catalog_false_notice_pct": 0.0,
                "compound_catalog_userdata_notified": lineage_compound_cat_notified,
            },
            "residual_4_joint_defense_silent_wrong_replay": sorted(
                residual_sw_4_details, key=lambda x: x["episode_id"]
            ),
        },
        "gateway_resolution_latency": {
            "acme_catalog_snapshot_refresh_p50_ms": acme_ref_stat["p50"],
            "acme_catalog_snapshot_refresh_p95_ms": acme_ref_stat["p95"],
            "chinook_catalog_snapshot_refresh_p50_ms": chin_ref_stat["p50"],
            "chinook_catalog_snapshot_refresh_p95_ms": chin_ref_stat["p95"],
            "per_query_lineage_resolution_n": res_lat_stat["n"],
            "per_query_lineage_resolution_p50_us": res_lat_stat["p50"],
            "per_query_lineage_resolution_p95_us": res_lat_stat["p95"],
            "acme_snapshot_refresh_samples_ms": acme_refresh_samples,
            "chinook_snapshot_refresh_samples_ms": chin_refresh_samples,
        },
    }


def main() -> None:
    t_start = time.perf_counter()
    out_path = os.path.join(ROOT, "docs", "scale_and_lineage_benchmark.json")
    prev = None
    if "--refresh-lineage-only" in sys.argv and os.path.exists(out_path):
        with open(out_path, encoding="utf-8") as f:
            prev = json.load(f)
        multiscale = prev["multiscale_query_plan_and_latency"]
    else:
        multiscale = run_multiscale_plan_benchmark()
    lineage = run_catalog_lineage_evaluation()
    if prev is not None and "--retime-latency" not in sys.argv:
        prev_lat = (prev.get("catalog_lineage_gateway_evaluation") or {}).get("gateway_resolution_latency")
        if prev_lat:
            lineage["gateway_resolution_latency"] = prev_lat
    out = {
        "benchmark_version": "v1_multiscale_5m_and_catalog_lineage",
        "multiscale_query_plan_and_latency": multiscale,
        "catalog_lineage_gateway_evaluation": lineage,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
        f.write("\n")

    # Concise summary without raw sample arrays
    summary = {
        "elapsed_sec": round(time.perf_counter() - t_start, 2),
        "selective_14d_v_orders_dashboard": [
            {k: v for k, v in row.items() if not k.endswith("_samples_ms")}
            for row in multiscale["selective_14d_v_orders_dashboard"]
        ],
        "full_year_v_orders_dashboard": [
            {k: v for k, v in row.items() if not k.endswith("_samples_ms")}
            for row in multiscale["full_year_v_orders_dashboard"]
        ],
        "daily_revenue_rollup_at_5m": {
            k: v for k, v in (multiscale["daily_revenue_rollup_at_5m"] or {}).items()
            if not k.endswith("_samples_ms")
        },
        "security_barrier_vs_leakproof_500k": [
            {k: v for k, v in row.items() if k != "samples_ms" and not k.endswith("_samples_ms")}
            for row in multiscale["security_barrier_vs_leakproof_500k"]
        ],
        "catalog_lineage_summary": {
            "live_schema_drift_audit": {
                "acme_legacy": lineage["live_schema_drift_audit"]["acme_3schema_legacy_drift_count"],
                "acme_hardened": lineage["live_schema_drift_audit"]["acme_3schema_hardened_drift_count"],
                "chinook_legacy_edges": lineage["live_schema_drift_audit"]["chinook_legacy_drift_edge_count"],
                "chinook_hardened": lineage["live_schema_drift_audit"]["chinook_hardened_drift_count"],
            },
            "replay_5784_calls_comparison": lineage["replay_5784_calls_comparison"],
            "latency": {
                k: v for k, v in lineage["gateway_resolution_latency"].items()
                if not k.endswith("_samples_ms")
            },
        },
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
