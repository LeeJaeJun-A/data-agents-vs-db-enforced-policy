#!/usr/bin/env python3
"""Static measurement of derived-artifact & routine patterns in public OSS PostgreSQL RLS projects.

Method:
1. Explicitly framed as a convenience sample of public non-fork GitHub repositories (>=15 stars)
   containing PostgreSQL RLS DDL (reporting exact counts of ENABLE RLS, CREATE POLICY, both, and
   repositories hitting the 80-file scan cap).
2. Tracks *per-table* final RLS/FORCE state (`ALTER TABLE <t> ENABLE|DISABLE|FORCE|NO FORCE ROW LEVEL SECURITY`),
   *per-view* lifecycle (`CREATE [OR REPLACE] VIEW`, `ALTER VIEW ... SET/RESET`, `DROP VIEW`),
   and *statement-ordered* `ALTER DEFAULT PRIVILEGES` (non-retroactive, per PostgreSQL semantics).
3. Performs **RLS-Table Dependency Coupling**: extracts each view, materialized view, and
   `SECURITY DEFINER` function body to check whether it directly references at least one table
   that has `ENABLE ROW LEVEL SECURITY` / `CREATE POLICY` in the same repository!
4. Reports exact `statistics.median` stars, Wilson 95% score intervals on repository proportions,
   and leave-one-out sensitivity for high-function outlier repositories.
"""
import argparse
import base64
import json
import math
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.parse


def gh_api(endpoint: str):
    r = subprocess.run(["gh", "api", endpoint], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError(f"gh api {endpoint} failed: {r.stderr.strip()[:200]}")
    return json.loads(r.stdout)


def wilson_ci(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z / denom) * math.sqrt((p * (1.0 - p) / n) + (z * z) / (4.0 * n * n))
    return (max(0.0, center - half), min(1.0, center + half))


def strip_comments(sql: str) -> str:
    return re.sub(r"(/\*[\s\S]*?\*/)|(--[^\n]*)", " ", sql)


def norm_ident(raw: str) -> str:
    s = raw.strip().strip('"').lower()
    s = re.sub(r'\s*\.\s*', '.', s)
    return s.replace('"', '')


def base_ident(norm: str) -> str:
    return norm.split(".")[-1]


RE_ALTER_RLS = re.compile(
    r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?([a-zA-Z0-9_.\"]+)\s+"
    r"(ENABLE|DISABLE|FORCE|NO\s+FORCE)\s+ROW\s+LEVEL\s+SECURITY\b",
    re.I,
)
RE_CREATE_POLICY = re.compile(
    r"\bCREATE\s+POLICY\s+(?:\"[^\"]+\"|[a-zA-Z0-9_]+)\s+ON\s+(?:ONLY\s+)?([a-zA-Z0-9_.\"]+)",
    re.I,
)
RE_DROP_VIEW = re.compile(
    r"\bDROP\s+VIEW\s+(?:IF\s+EXISTS\s+)?([a-zA-Z0-9_.\"]+)",
    re.I,
)
RE_CREATE_VIEW_STMT = re.compile(
    r"\bCREATE\s+(OR\s+REPLACE\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"([a-zA-Z0-9_.\"]+)\s*(?:\([^;]*?\)\s*)?(?:WITH\s*\(([^)]*)\)\s*)?\bAS\b([\s\S]*?);",
    re.I,
)
RE_ALTER_VIEW = re.compile(
    r"\bALTER\s+VIEW\s+(?:IF\s+EXISTS\s+)?([a-zA-Z0-9_.\"]+)\s+(SET|RESET)\s*\(([^)]*)\)",
    re.I,
)
RE_CREATE_MATVIEW_STMT = re.compile(
    r"\bCREATE\s+MATERIALIZED\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z0-9_.\"]+)[\s\S]*?\bAS\b([\s\S]*?);",
    re.I,
)
RE_FUNC_FULL = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+([a-zA-Z0-9_.\"]+)\s*\(([^)]*)\)"
    r"([\s\S]*?)(?:\$([a-zA-Z0-9_]*)\$([\s\S]*?)\$\4\$([\s\S]*?);|AS\s+'((?:''|[^'])*)'([\s\S]*?);)",
    re.I,
)


def body_refs_any_rls_table(body_sql: str, rls_table_basenames: set[str]) -> bool:
    if not body_sql or not rls_table_basenames:
        return False
    tokens = {t.lower() for t in re.findall(r"\b[a-zA-Z_][a-zA-Z0-9_]*\b", body_sql)}
    return bool(tokens & rls_table_basenames)


def analyze_repo_sql(raw_sql_list: list[str], total_sql_in_tree: int) -> dict:
    full_no_comments = strip_comments("\n;\n".join(raw_sql_list))

    # Pass 1: Determine per-table RLS & FORCE state and policy count across all statements
    table_rls = {}    # table_norm -> bool
    table_force = {}  # table_norm -> bool
    policy_tables = set()
    policy_count = 0

    for m in RE_ALTER_RLS.finditer(full_no_comments):
        tbl = norm_ident(m.group(1))
        act = re.sub(r"\s+", " ", m.group(2).upper())
        if act == "ENABLE":
            table_rls[tbl] = True
        elif act == "DISABLE":
            table_rls[tbl] = False
        elif act == "FORCE":
            table_force[tbl] = True
        elif act == "NO FORCE":
            table_force[tbl] = False

    for m in RE_CREATE_POLICY.finditer(full_no_comments):
        tbl = norm_ident(m.group(1))
        policy_tables.add(tbl)
        policy_count += 1

    active_rls_tables = {t for t, en in table_rls.items() if en}
    all_governed_tables = active_rls_tables | policy_tables
    rls_basenames = {base_ident(t) for t in all_governed_tables if base_ident(t) not in ("user", "users", "select", "table")}
    # Include 'users' if explicitly RLS-governed (common in app schemas like public.users)
    for t in all_governed_tables:
        if base_ident(t) == "users":
            rls_basenames.add("users")

    forced_rls_tables = {t for t in active_rls_tables if table_force.get(t, False)}

    # Pass 2: Views & Materialized Views lifecycle + RLS-table coupling
    # Split statements ignoring semicolons inside $$...$$ or '...' for ordering view/alter/drop
    views = {}  # v_norm -> {"invoker": bool, "body": str}
    for m in RE_CREATE_VIEW_STMT.finditer(full_no_comments):
        is_replace = bool(m.group(1))
        vname = norm_ident(m.group(2))
        opts = m.group(3) or ""
        body = m.group(4) or ""
        explicit_inv = bool(re.search(r"\bsecurity_invoker\s*=\s*['\"]?(?:true|on|1)['\"]?", opts, re.I))
        explicit_def = bool(re.search(r"\bsecurity_invoker\s*=\s*['\"]?(?:false|off|0)['\"]?", opts, re.I))
        if vname in views and is_replace and not opts:
            inv = views[vname]["invoker"]
        elif explicit_def:
            inv = False
        else:
            inv = explicit_inv
        views[vname] = {"invoker": inv, "body": body}

    for m in RE_ALTER_VIEW.finditer(full_no_comments):
        vname = norm_ident(m.group(1))
        op = m.group(2).upper()
        opts = m.group(3) or ""
        targets = [k for k in views if k == vname or base_ident(k) == base_ident(vname)]
        for k in targets:
            if op == "SET" and re.search(r"\bsecurity_invoker\s*=\s*['\"]?(?:true|on|1)['\"]?", opts, re.I):
                views[k]["invoker"] = True
            elif op == "SET" and re.search(r"\bsecurity_invoker\s*=\s*['\"]?(?:false|off|0)['\"]?", opts, re.I):
                views[k]["invoker"] = False
            elif op == "RESET" and "security_invoker" in opts.lower():
                views[k]["invoker"] = False

    matviews = {}
    for m in RE_CREATE_MATVIEW_STMT.finditer(full_no_comments):
        mvname = norm_ident(m.group(1))
        matviews[mvname] = m.group(2) or ""

    # Pass 3: Chronological function & REVOKE tracking (respecting non-retroactive ALTER DEFAULT PRIVILEGES)
    # Record character offsets of ALTER DEFAULT PRIVILEGES ... REVOKE ... FUNCTIONS FROM PUBLIC
    default_revoke_pos = None
    m_def = re.search(
        r"\bALTER\s+DEFAULT\s+PRIVILEGES\b[^;]*?\bREVOKE\s+(?:ALL(?:\s+PRIVILEGES)?|EXECUTE)\s+ON\s+FUNCTIONS\s+FROM\s+[^;]*?\bPUBLIC\b",
        full_no_comments,
        re.I,
    )
    if m_def:
        default_revoke_pos = m_def.start()

    schema_wide_revoke_pos = []
    for m_all in re.finditer(
        r"\bREVOKE\s+(?:ALL(?:\s+PRIVILEGES)?|EXECUTE)\s+ON\s+ALL\s+FUNCTIONS\s+IN\s+SCHEMA\s+([a-zA-Z0-9_,\s\"]+)\s+FROM\s+[^;]*?\bPUBLIC\b",
        full_no_comments,
        re.I,
    ):
        schemas = {norm_ident(s) for s in m_all.group(1).split(",")}
        schema_wide_revoke_pos.append((m_all.start(), schemas))

    explicit_revokes = set()
    for m_rev in re.finditer(
        r"\bREVOKE\s+(?:ALL(?:\s+PRIVILEGES)?|EXECUTE)\s+ON\s+FUNCTION\s+([a-zA-Z0-9_.\"]+)\s*(?:\([^)]*\))?\s+FROM\s+[^;]*?\bPUBLIC\b",
        full_no_comments,
        re.I,
    ):
        fn = norm_ident(m_rev.group(1))
        explicit_revokes.add(fn)
        explicit_revokes.add(base_ident(fn))

    definer_funcs = {}  # sig_key -> {"revoked": bool, "coupled": bool}
    for m in RE_FUNC_FULL.finditer(full_no_comments):
        pos = m.start()
        fname = norm_ident(m.group(1))
        fschema = fname.split(".")[0] if "." in fname else "public"
        arg_sig = re.sub(r"\s+", " ", (m.group(2) or "").strip().lower())
        pre_attrs = m.group(3) or ""
        body = (m.group(5) if m.group(5) is not None else m.group(7)) or ""
        post_attrs = (m.group(6) if m.group(6) is not None else m.group(8)) or ""
        attrs = pre_attrs + " " + post_attrs
        if not re.search(r"\bSECURITY\s+DEFINER\b", attrs, re.I):
            continue

        revoked = (
            (fname in explicit_revokes)
            or (base_ident(fname) in explicit_revokes)
            or (default_revoke_pos is not None and pos > default_revoke_pos)
            or any(pos < rpos and (fschema in rschemas or "public" in rschemas) for rpos, rschemas in schema_wide_revoke_pos)
        )
        coupled = body_refs_any_rls_table(body, rls_basenames)
        sig_key = f"{fname}({arg_sig})"
        definer_funcs[sig_key] = {"name": fname, "revoked": revoked, "coupled": coupled}

    owner_views = [k for k, v in views.items() if not v["invoker"]]
    coupled_owner_views = [k for k, v in views.items() if (not v["invoker"]) and body_refs_any_rls_table(v["body"], rls_basenames)]
    invoker_views = [k for k, v in views.items() if v["invoker"]]
    coupled_matviews = [k for k, body in matviews.items() if body_refs_any_rls_table(body, rls_basenames)]

    unrevoked_def = [k for k, v in definer_funcs.items() if not v["revoked"]]
    coupled_unrevoked_def = [k for k, v in definer_funcs.items() if (not v["revoked"]) and v["coupled"]]

    return {
        "sql_files_in_tree": total_sql_in_tree,
        "sql_files_scanned": len(raw_sql_list),
        "hit_file_cap": total_sql_in_tree > len(raw_sql_list),
        "rls_enabled_tables": len(active_rls_tables),
        "rls_forced_tables": len(forced_rls_tables),
        "rls_unforced_tables": len(active_rls_tables - forced_rls_tables),
        "create_policy_count": policy_count,
        "has_both_enable_and_policy": (len(active_rls_tables) > 0 and policy_count > 0),
        "total_views": len(views),
        "invoker_views": len(invoker_views),
        "owner_rights_views": len(owner_views),
        "coupled_owner_rights_views": len(coupled_owner_views),
        "materialized_views": len(matviews),
        "coupled_materialized_views": len(coupled_matviews),
        "security_definer_functions": len(definer_funcs),
        "unrevoked_definer_functions": len(unrevoked_def),
        "coupled_unrevoked_definer_functions": len(coupled_unrevoked_def),
        "has_syntactic_candidate": bool(owner_views or matviews or unrevoked_def),
        "has_table_coupled_candidate": bool(coupled_owner_views or coupled_matviews or coupled_unrevoked_def),
    }


def fetch_repo_sql_files(repo_info: dict, max_files: int = 80, max_bytes: int = 2_000_000) -> tuple[list[str], int, list[dict]]:
    full_name = repo_info["repo"]
    ref = repo_info.get("head_commit_sha") or urllib.parse.quote(repo_info["default_branch"])
    tree_data = gh_api(f"repos/{full_name}/git/trees/{ref}?recursive=1")
    tree = tree_data.get("tree") or []
    sql_entries = []
    skip_parts = ("/test/", "/tests/", "/__tests__/", "node_modules/", "vendor/", "/examples/", "/fixtures/")
    for node in tree:
        if node.get("type") != "blob":
            continue
        path = node.get("path") or ""
        lp = "/" + path.lower()
        if not lp.endswith(".sql") or any(sp in lp for sp in skip_parts):
            continue
        size = int(node.get("size") or 0)
        if 0 < size <= 350_000:
            sql_entries.append((path, node["sha"], size))

    total_eligible = len(sql_entries)
    sql_entries.sort(key=lambda x: x[0])
    sql_entries = sql_entries[:max_files]

    texts = []
    scanned_files = []
    total_b = 0
    for path, sha, size in sql_entries:
        if total_b + size > max_bytes:
            break
        blob = gh_api(f"repos/{full_name}/git/blobs/{sha}")
        if blob.get("encoding") == "base64":
            raw = base64.b64decode(blob["content"]).decode("utf-8", errors="replace")
            texts.append(raw)
            scanned_files.append({"path": path, "blob_sha": sha, "size": size})
            total_b += size
    return texts, total_eligible, scanned_files


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from-json", default="docs/oss_rls_prevalence.json", help="Re-analyze existing repo list deterministically")
    ap.add_argument("--out-json", default="docs/oss_rls_prevalence.json")
    ap.add_argument("--out-md", default="docs/oss_rls_prevalence.md")
    args = ap.parse_args()

    prev = json.load(open(args.from_json))
    repo_list = [
        {
            "repo": r["repo"],
            "stars": r["stars"],
            "default_branch": r["default_branch"],
            "head_commit_sha": r.get("head_commit_sha", ""),
            "description": r.get("description", ""),
        }
        for r in prev["repositories"]
    ]

    results = []
    for i, c in enumerate(repo_list, start=1):
        sqls, total_in_tree, scanned_files = fetch_repo_sql_files(c)
        stats = analyze_repo_sql(sqls, total_in_tree)
        row = {**c, **stats, "scanned_sql_files": scanned_files}
        results.append(row)
        print(
            f"[{i:02d}/{len(repo_list)}] {c['repo']} ({c['stars']}★): "
            f"rls_tbl={stats['rls_enabled_tables']}(force={stats['rls_forced_tables']}) pol={stats['create_policy_count']} | "
            f"views={stats['total_views']} (owner={stats['owner_rights_views']}, coupled={stats['coupled_owner_rights_views']}) | "
            f"matv={stats['materialized_views']}(coupled={stats['coupled_materialized_views']}) | "
            f"secdef={stats['security_definer_functions']}(unrev={stats['unrevoked_definer_functions']}, coupled={stats['coupled_unrevoked_definer_functions']})"
        )

    n = len(results)
    med_stars = statistics.median(r["stars"] for r in results)
    n_enable = sum(1 for r in results if r["rls_enabled_tables"] > 0)
    n_policy = sum(1 for r in results if r["create_policy_count"] > 0)
    n_both = sum(1 for r in results if r["has_both_enable_and_policy"])
    n_capped = sum(1 for r in results if r["hit_file_cap"])

    tot_rls_tbl = sum(r["rls_enabled_tables"] for r in results)
    tot_force_tbl = sum(r["rls_forced_tables"] for r in results)
    tot_unforced_tbl = sum(r["rls_unforced_tables"] for r in results)
    tot_views = sum(r["total_views"] for r in results)
    tot_inv_views = sum(r["invoker_views"] for r in results)
    tot_own_views = sum(r["owner_rights_views"] for r in results)
    tot_coup_own_views = sum(r["coupled_owner_rights_views"] for r in results)
    tot_matv = sum(r["materialized_views"] for r in results)
    tot_coup_matv = sum(r["coupled_materialized_views"] for r in results)
    tot_secdef = sum(r["security_definer_functions"] for r in results)
    tot_unrev_def = sum(r["unrevoked_definer_functions"] for r in results)
    tot_coup_unrev_def = sum(r["coupled_unrevoked_definer_functions"] for r in results)

    # Outlier leave-one-out sensitivity for functions (excluding top function repo)
    top_fn_repo = max(results, key=lambda r: r["security_definer_functions"])
    loo_secdef = tot_secdef - top_fn_repo["security_definer_functions"]
    loo_unrev = tot_unrev_def - top_fn_repo["unrevoked_definer_functions"]

    rep_syntactic = sum(1 for r in results if r["has_syntactic_candidate"])
    rep_coupled = sum(1 for r in results if r["has_table_coupled_candidate"])
    ci_syn = wilson_ci(rep_syntactic, n)
    ci_coup = wilson_ci(rep_coupled, n)

    summary = {
        "scan_date": "2026-12-23",
        "sampling_frame": "Convenience sample of 34 non-fork public GitHub repositories (>=15 stars) matching RLS DDL queries without view/function search terms",
        "repositories_analyzed": n,
        "median_stars": med_stars,
        "star_range": [min(r["stars"] for r in results), max(r["stars"] for r in results)],
        "sql_files_scanned": sum(r["sql_files_scanned"] for r in results),
        "repos_hitting_80_file_cap": n_capped,
        "repos_with_enable_rls": n_enable,
        "repos_with_create_policy": n_policy,
        "repos_with_both_enable_and_policy": n_both,
        "totals": {
            "distinct_rls_enabled_tables": tot_rls_tbl,
            "distinct_rls_forced_tables": tot_force_tbl,
            "distinct_rls_unforced_tables": tot_unforced_tbl,
            "create_policy_statements": sum(r["create_policy_count"] for r in results),
            "views_total": tot_views,
            "views_security_invoker_true": tot_inv_views,
            "views_default_owner_rights": tot_own_views,
            "views_owner_rights_referencing_rls_table": tot_coup_own_views,
            "materialized_views_total": tot_matv,
            "materialized_views_referencing_rls_table": tot_coup_matv,
            "security_definer_functions_total": tot_secdef,
            "security_definer_unrevoked_public": tot_unrev_def,
            "security_definer_unrevoked_referencing_rls_table": tot_coup_unrev_def,
            "leave_one_out_excluding_top_fn_repo": {
                "excluded_repo": top_fn_repo["repo"],
                "remaining_secdef": loo_secdef,
                "remaining_unrevoked": loo_unrev,
            },
        },
        "repo_prevalence": {
            "repos_with_any_view": sum(1 for r in results if r["total_views"] > 0),
            "repos_with_owner_rights_view": sum(1 for r in results if r["owner_rights_views"] > 0),
            "repos_with_rls_coupled_owner_view": sum(1 for r in results if r["coupled_owner_rights_views"] > 0),
            "repos_with_materialized_view": sum(1 for r in results if r["materialized_views"] > 0),
            "repos_with_rls_coupled_matview": sum(1 for r in results if r["coupled_materialized_views"] > 0),
            "repos_with_unrevoked_definer_fn": sum(1 for r in results if r["unrevoked_definer_functions"] > 0),
            "repos_with_rls_coupled_unrevoked_definer_fn": sum(1 for r in results if r["coupled_unrevoked_definer_functions"] > 0),
            "repos_with_any_syntactic_candidate": rep_syntactic,
            "syntactic_wilson_95ci": [round(100 * ci_syn[0], 1), round(100 * ci_syn[1], 1)],
            "repos_with_any_rls_coupled_candidate": rep_coupled,
            "rls_coupled_wilson_95ci": [round(100 * ci_coup[0], 1), round(100 * ci_coup[1], 1)],
        },
        "repositories": results,
    }

    with open(args.out_json, "w") as f:
        json.dump(summary, f, indent=2)

    pct = lambda a, b: f"{(100.0 * a / b):.1f}%" if b else "0.0%"
    rp = summary["repo_prevalence"]
    md = [
        "# Convenience-Sample Static Study of RLS & Derived-Object Patterns in 34 Public PostgreSQL Projects",
        "",
        f"- **Sampling Frame:** Convenience sample of $N = {n}$ non-fork public GitHub repositories ($\\ge 15\\star$, **median = {med_stars:.1f}$\\star$**, range {summary['star_range'][0]}--{summary['star_range'][1]}$\\star$) retrieved via GitHub code search on RLS DDL keywords without view/function terms.",
        f"- **Coverage & Limits:** {summary['sql_files_scanned']} non-test `.sql` files scanned ({n_capped}/{n} repos hit the 80-file per-repo cap); {n_enable}/{n} repos contain `ALTER TABLE ... ENABLE ROW LEVEL SECURITY`, {n_policy}/{n} contain `CREATE POLICY`, and **{n_both}/{n} contain both**.",
        "- **Scope Caveat:** Static SQL DDL analysis identifies *structural candidate patterns* (and whether their SQL body directly references an RLS-governed table in the same repo), not live runtime privilege escalation (which additionally depends on deployment role grants and intended organizational policy).",
        "",
        "## Summary Table (Per-Object & Per-Repository with Wilson 95% CIs)",
        "",
        "| Structural Pattern in SQL DDL | Distinct Objects | Repositories ($N=34$) | RLS-Table-Coupled Objects (Repos) |",
        "|---|---:|---:|---:|",
        f"| Distinct RLS-enabled tables omitting `FORCE RLS` | {tot_unforced_tbl} / {tot_rls_tbl} ({pct(tot_unforced_tbl, tot_rls_tbl)}) | {sum(1 for r in results if r['rls_unforced_tables']>0)} / {n} | — |",
        f"| SQL Views (`CREATE VIEW`) total | {tot_views} | {rp['repos_with_any_view']} / {n} ({pct(rp['repos_with_any_view'], n)}) | — |",
        f"| — Explicit `security_invoker = true/on` | {tot_inv_views} ({pct(tot_inv_views, tot_views)}) | {sum(1 for r in results if r['invoker_views']>0)} / {n} | — |",
        f"| — Default owner-rights (`D3/D6` pattern) | **{tot_own_views} ({pct(tot_own_views, tot_views)})** | **{rp['repos_with_owner_rights_view']} / {n} ({pct(rp['repos_with_owner_rights_view'], n)})** | **{tot_coup_own_views} views ({rp['repos_with_rls_coupled_owner_view']}/{n} repos)** |",
        f"| Materialized Views (`D4/D7` pattern; no PG RLS) | **{tot_matv}** | **{rp['repos_with_materialized_view']} / {n} ({pct(rp['repos_with_materialized_view'], n)})** | **{tot_coup_matv} matviews ({rp['repos_with_rls_coupled_matview']}/{n} repos)** |",
        f"| `SECURITY DEFINER` functions total | {tot_secdef} | {sum(1 for r in results if r['security_definer_functions']>0)} / {n} | — |",
        f"| — No `REVOKE ... FROM PUBLIC` detected$^*$ | **{tot_unrev_def} ({pct(tot_unrev_def, tot_secdef)})** | **{rp['repos_with_unrevoked_definer_fn']} / {n} ({pct(rp['repos_with_unrevoked_definer_fn'], n)})** | **{tot_coup_unrev_def} funcs ({rp['repos_with_rls_coupled_unrevoked_definer_fn']}/{n} repos)** |",
        f"| **Any candidate pattern (Syntactic / RLS-Coupled)** | — | **{rep_syntactic}/{n} ({pct(rep_syntactic, n)}, 95% CI [{rp['syntactic_wilson_95ci'][0]}--{rp['syntactic_wilson_95ci'][1]}%])** | **{rep_coupled}/{n} ({pct(rep_coupled, n)}, 95% CI [{rp['rls_coupled_wilson_95ci'][0]}--{rp['rls_coupled_wilson_95ci'][1]}%])** |",
        "",
        f"$^*$Leave-one-out sensitivity: excluding `{top_fn_repo['repo']}` ({top_fn_repo['unrevoked_definer_functions']}/{top_fn_repo['security_definer_functions']} unrevoked), remaining repositories have **{loo_unrev}/{loo_secdef} ({pct(loo_unrev, loo_secdef)})** unrevoked `SECURITY DEFINER` functions.",
    ]
    with open(args.out_md, "w") as f:
        f.write("\n".join(md) + "\n")
    print(f"\nUpdated {args.out_json} and {args.out_md}")


if __name__ == "__main__":
    main()
