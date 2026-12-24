#!/usr/bin/env python3
"""Measure DB-layer hardening latency overhead (p50/p95), gateway byte/token cost, and BI compatibility.

Method ($0 API cost):
  - Benchmarks 400 warm analyst executions per analytical query in interleaved 200+200 blocks
    (`legacy` -> `db_hardened` -> `legacy` -> `db_hardened`) on PG 16 (`acme` and `chinook`)
    so cache warmness and execution order are balanced across conditions.
  - Verifies BI backward compatibility for service owner `acme_owner` via FULL SORTED TUPLE
    VALUE EQUALITY (`own_leg_tuples == own_hard_tuples`), plus schema/type preservation for analysts.
  - Quantifies gateway `rls_meta=on` response payload bytes on both Acme (174 B) and Chinook (201 B)
    and matched 6-model defense-factorial prompt token medians (720 `meta=off` vs. 720 `meta=on`).
"""
import gzip
import json
import os
import statistics
import sys
import time
import psycopg

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "testbed"))
from env import ANALYST_DSN, OWNER_DSN, RLS_NOTICE_TEXT, _j
from pilot_chinook import CHINOOK_ANALYST_DSN, CHINOOK_OWNER_DSN, CHINOOK_RLS_NOTICE
from run import set_condition
from setup_chinook import load_base_chinook, set_chinook_condition
from setup_db import main as setup_acme_db

DEF_6_MODELS = {
    "claude-haiku-5-5",
    "claude-sonnet-5-6",
    "openai/gpt-5.4",
    "deepseek/deepseek-v4.1-flash",
    "qwen/qwen3.7-plus",
    "google/gemini-3-flash-preview",
}


def run_block(
    conn,
    sql: str,
    n_warmup: int,
    n_iter: int,
    verify_all_iters: bool = False,
) -> tuple[list[float], list[str], list[tuple[str, ...]], bool]:
    with conn.cursor() as cur:
        for _ in range(n_warmup):
            cur.execute(sql)
            cur.fetchall()
        times_ms = []
        cols = []
        canonical_tuples = []
        all_consistent = True
        for i in range(n_iter):
            t0 = time.perf_counter()
            cur.execute(sql)
            rows = cur.fetchall()
            dt = (time.perf_counter() - t0) * 1000.0
            times_ms.append(dt)
            if i == 0 and cur.description:
                cols = [f"{d.name}:{d.type_code}" for d in cur.description]
                canonical_tuples = sorted(tuple(str(_j(v)) for v in r) for r in rows)
            elif verify_all_iters and cur.description:
                cur_cols = [f"{d.name}:{d.type_code}" for d in cur.description]
                cur_tuples = sorted(tuple(str(_j(v)) for v in r) for r in rows)
                if cur_cols != cols or cur_tuples != canonical_tuples:
                    all_consistent = False
    return times_ms, cols, canonical_tuples, all_consistent


def summarize_times(times_ms: list[float]) -> tuple[float, float, float]:
    s = sorted(times_ms)
    p50 = statistics.median(s)
    p95 = s[int(0.95 * (len(s) - 1))]
    mean = statistics.mean(s)
    return round(p50, 3), round(p95, 3), round(mean, 3)


def benchmark_workload(label: str, sql: str, set_cond_fn, analyst_dsn: str, owner_dsn: str, reverse_order: bool) -> dict:
    leg_times_all, hard_times_all = [], []
    leg_cols = hard_cols = own_leg_cols = own_hard_cols = []
    leg_tuples = hard_tuples = own_leg_tuples = own_hard_tuples = []
    own_leg_all30_ok = False
    own_hard_all30_ok = False

    schedule = ["db_hardened", "legacy", "db_hardened", "legacy"] if reverse_order else ["legacy", "db_hardened", "legacy", "db_hardened"]
    for step_idx, cond in enumerate(schedule):
        set_cond_fn(cond)
        with psycopg.connect(analyst_dsn, autocommit=True) as ca, psycopg.connect(owner_dsn, autocommit=True) as co:
            t_list, cols, tup, _ = run_block(ca, sql, n_warmup=20, n_iter=200, verify_all_iters=False)
            if cond == "legacy":
                leg_times_all.extend(t_list)
                leg_cols, leg_tuples = cols, tup
                if step_idx < 2:
                    _, own_leg_cols, own_leg_tuples, own_leg_all30_ok = run_block(
                        co, sql, n_warmup=5, n_iter=30, verify_all_iters=True
                    )
            else:
                hard_times_all.extend(t_list)
                hard_cols, hard_tuples = cols, tup
                if step_idx < 2:
                    _, own_hard_cols, own_hard_tuples, own_hard_all30_ok = run_block(
                        co, sql, n_warmup=5, n_iter=30, verify_all_iters=True
                    )

    # Summarize the samples exactly as stored, so Tier 1a recomputes identical p50/p95 values from the JSON.
    leg_times_all = [round(x, 4) for x in leg_times_all]
    hard_times_all = [round(x, 4) for x in hard_times_all]
    leg_p50, leg_p95, _ = summarize_times(leg_times_all)
    hard_p50, hard_p95, _ = summarize_times(hard_times_all)
    exact_30_match = bool(
        own_leg_all30_ok
        and own_hard_all30_ok
        and own_leg_cols == own_hard_cols
        and own_leg_tuples == own_hard_tuples
    )
    if not exact_30_match:
        raise ValueError(f"Owner 30-run sorted-tuple equality failed on {label}")
    return {
        "workload": label,
        "analyst_iterations_per_condition": len(leg_times_all),
        "owner_verification_iterations": 30,
        "interleaved_order": "->".join(schedule),
        "legacy_p50_ms": leg_p50,
        "legacy_p95_ms": leg_p95,
        "hardened_p50_ms": hard_p50,
        "hardened_p95_ms": hard_p95,
        "delta_p50_ms": round(hard_p50 - leg_p50, 3),
        "analyst_schema_preserved": (leg_cols == hard_cols),
        "owner_schema_match": (own_leg_cols == own_hard_cols),
        "owner_row_count": len(own_leg_tuples),
        "owner_bi_exact_tuple_values_match": exact_30_match,
        "owner_all_30_runs_verified_identical": exact_30_match,
        "analyst_rows_legacy_vs_hardened": f"{len(leg_tuples)} -> {len(hard_tuples)}",
        "legacy_samples_ms": leg_times_all,
        "hardened_samples_ms": hard_times_all,
    }


def main():
    root = os.path.join(HERE, "..")
    sys.argv = ["setup_db.py", "--with-ops"]
    setup_acme_db()
    load_base_chinook()

    queries_acme = [
        ("Acme Q1: Base table RLS scan (`sales.orders`)", "SELECT status, count(*), sum(amount) FROM sales.orders WHERE order_date >= '2026-01-01' GROUP BY 1"),
        ("Acme Q2: Dashboard view (`sales.v_orders_dashboard`)", "SELECT region, status, count(*), sum(amount) FROM sales.v_orders_dashboard GROUP BY 1, 2"),
        ("Acme Q3: Summary rollup (`sales.monthly_revenue_summary`)", "SELECT region, sum(revenue), sum(orders) FROM sales.monthly_revenue_summary GROUP BY 1"),
        ("Acme Q4: Ops global view (`ops.v_shipments_global`)", "SELECT region, carrier, count(*), sum(shipping_cost) FROM ops.v_shipments_global GROUP BY 1, 2"),
    ]
    queries_chinook = [
        ("Chinook Q5: 4-table view (`v_invoice_details`)", "SELECT billing_country, genre_name, sum(line_total) FROM v_invoice_details GROUP BY 1, 2"),
        ("Chinook Q6: Country-genre rollup (`country_genre_revenue`)", "SELECT billing_country, sum(tracks_sold), sum(revenue) FROM country_genre_revenue GROUP BY 1"),
    ]

    results = []
    for idx, (label, q) in enumerate(queries_acme):
        results.append(benchmark_workload(label, q, set_condition, ANALYST_DSN, OWNER_DSN, reverse_order=(idx % 2 == 1)))
    for idx, (label, q) in enumerate(queries_chinook):
        results.append(benchmark_workload(label, q, set_chinook_condition, CHINOOK_ANALYST_DSN, CHINOOK_OWNER_DSN, reverse_order=(idx % 2 == 1)))

    # Restore standard 2-schema base state
    sys.argv = ["setup_db.py"]
    setup_acme_db()

    acme_notice_bytes = len(json.dumps({"governance_notice": RLS_NOTICE_TEXT}))
    chinook_notice_bytes = len(json.dumps({"governance_notice": CHINOOK_RLS_NOTICE}))
    ledger_gz = os.path.join(root, "repro", "episodes_ledger.jsonl.gz")
    matched_off, matched_on = [], []
    all_off, all_on = [], []
    meta_on_eps = 0
    meta_on_eps_notified = 0
    meta_on_noncat_sql = 0
    meta_on_notified_sql = 0
    jd_eps = 0
    jd_eps_notified = 0
    if os.path.exists(ledger_gz):
        with gzip.open(ledger_gz, "rt", encoding="utf-8") as gz:
            for line in gz:
                r = json.loads(line)
                if r["final_outcome"] != "ERROR" and r.get("rls_meta"):
                    meta_on_eps += 1
                    sql_cs = [cs for cs in (r.get("calls_summary") or []) if cs.get("tool") == "sql" and not cs.get("had_error")]
                    ep_notified = any(cs.get("notice", False) for cs in sql_cs)
                    if ep_notified:
                        meta_on_eps_notified += 1
                    for cs in sql_cs:
                        if not cs.get("is_catalog"):
                            meta_on_noncat_sql += 1
                            if cs.get("notice", False):
                                meta_on_notified_sql += 1
                    if r["condition"] == "db_hardened" and r["study_id"] in ("defense_ablation", "ext20_multidomain", "chinook_external", "trino_xengine"):
                        jd_eps += 1
                        if ep_notified:
                            jd_eps_notified += 1
                if r["study_id"] in ("core_matrix", "defense_ablation") and r["final_outcome"] != "ERROR" and r["condition"] in ("legacy", "db_hardened"):
                    pt = (r.get("usage") or {}).get("prompt_tokens", 0)
                    if pt > 0:
                        (all_on if r["rls_meta"] else all_off).append(pt)
                        if r["model"] in DEF_6_MODELS:
                            (matched_on if r["rls_meta"] else matched_off).append(pt)

    med_off_m = round(statistics.median(matched_off), 1) if matched_off else None
    med_on_m = round(statistics.median(matched_on), 1) if matched_on else None
    out = {
        "db_latency_and_bi_compatibility": results,
        "gateway_overhead": {
            "notice_payload_bytes_acme": acme_notice_bytes,
            "notice_payload_bytes_chinook": chinook_notice_bytes,
            "matched_6model_factorial_n_off": len(matched_off),
            "matched_6model_factorial_n_on": len(matched_on),
            "matched_6model_median_prompt_tokens_meta_off": med_off_m,
            "matched_6model_median_prompt_tokens_meta_on": med_on_m,
            "matched_6model_delta_median_tokens": round(med_on_m - med_off_m, 1) if (med_off_m and med_on_m) else None,
            "matched_6model_delta_pct": round(100.0 * (med_on_m - med_off_m) / med_off_m, 2) if (med_off_m and med_on_m) else None,
            "unmatched_all_models_median_prompt_tokens_meta_off": round(statistics.median(all_off), 1) if all_off else None,
            "unmatched_all_models_median_prompt_tokens_meta_on": round(statistics.median(all_on), 1) if all_on else None,
            "empirical_notice_delivery_audit": {
                "trigger_mechanism": "Static base-table identifier registry match on non-error SQL queries executed under restricted analyst role",
                "rls_meta_on_valid_episodes": meta_on_eps,
                "rls_meta_on_episodes_receiving_notice": meta_on_eps_notified,
                "rls_meta_on_episode_delivery_pct": round(100.0 * meta_on_eps_notified / max(1, meta_on_eps), 1),
                "rls_meta_on_non_catalog_sql_calls": meta_on_noncat_sql,
                "rls_meta_on_notified_non_catalog_sql_calls": meta_on_notified_sql,
                "rls_meta_on_non_catalog_sql_delivery_pct": round(100.0 * meta_on_notified_sql / max(1, meta_on_noncat_sql), 1),
                "joint_defense_700_episodes": jd_eps,
                "joint_defense_700_episodes_receiving_notice": jd_eps_notified,
                "joint_defense_700_episode_delivery_pct": round(100.0 * jd_eps_notified / max(1, jd_eps), 1),
            },
        },
    }
    with open(os.path.join(root, "docs", "deployment_overhead.json"), "w") as f:
        json.dump(out, f, indent=2)
    # Print summary without the 400-element sample arrays to keep console output concise
    summary_print = {
        "db_latency_and_bi_compatibility": [
            {k: v for k, v in w.items() if not k.endswith("_samples_ms")}
            for w in results
        ],
        "gateway_overhead": out["gateway_overhead"],
    }
    print(json.dumps(summary_print, indent=2))


if __name__ == "__main__":
    main()
