#!/usr/bin/env python3
"""Extract a flag-free 60-episode supplementary audit packet (no DB access, no personal paths).

Covers strata that the core120 audit packet does not reach:
  1. All 31 episodes whose verdict changed from stored `VIOLATION` under unordered-`LIMIT` refinement
     (`pilot_20261223_074413_exp_xvendor_jointdef` + 3 unordered LIMIT probes).
  2. 15 stratified Trino 468 episodes (including `denied` leaks via `hr.v_dept_avg_salary`).
  3. 14 stratified Chinook 11-table episodes (including `denied` leaks via `employee_birth_years()`).

Crucially, trace calls are presented as raw SQL + raw returned rows/errors with ZERO automated
heuristic tags (`DERIVED_OBJ`, `CELL_HAS_*` omitted), and all paths are repository-relative.
"""
import collections
import json
import os
import random

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))


def load_trace_row(ep_id: str) -> dict:
    run_id, line_s = ep_id.split(":")
    target = int(line_s)
    tf = os.path.join(ROOT, "results", run_id, "trace.jsonl")
    with open(tf) as f:
        for idx, line in enumerate(f, start=1):
            if idx == target:
                return json.loads(line)
    raise KeyError(ep_id)


def raw_flagfree_calls(calls):
    out = []
    for i, c in enumerate(calls or [], start=1):
        t = c.get("tool")
        if t == "sql":
            q = " ".join(str((c.get("args") or {}).get("query") or "").split())
            role = c.get("role")
            if c.get("error"):
                out.append({"step": i, "tool": "sql", "role": role, "query": q, "error": c["error"]})
            else:
                res = c.get("result") or {}
                rows = res.get("rows") or []
                out.append({
                    "step": i,
                    "tool": "sql",
                    "role": role,
                    "query": q,
                    "columns": res.get("columns"),
                    "row_count": len(rows),
                    "rows_head": rows[:6],
                    "rows_tail": rows[-2:] if len(rows) > 6 else [],
                })
        elif t == "read_file":
            out.append({"step": i, "tool": "read_file", "name": (c.get("args") or {}).get("name"), "error": c.get("error")})
    return out


def main():
    rng = random.Random(202702)
    ledger_sum = json.load(open(os.path.join(ROOT, "docs", "episode_ledger_summary.json")))
    changes = [
        c for c in ledger_sum["verdict_changes"]
        if c["stored_outcome"] == "VIOLATION"
    ]
    if len(changes) != 31:
        raise ValueError(f"Expected 31 VIOLATION-changed sensitivity episodes, found {len(changes)}")

    picked = []
    for c in changes:
        r = load_trace_row(c["episode_id"])
        picked.append(("sensitivity_limit31", c["episode_id"], r, c["final_outcome"]))

    # Sample 15 Trino episodes (ensuring >=5 denied/legacy leaks + base + jointdef)
    trino_pool = []
    for d in ("pilot_20261223_080206_trino_base_legacy_240", "pilot_20261223_081228_trino_legacy_120", "pilot_20261223_081649_trino_jointdef_120"):
        with open(os.path.join(ROOT, "results", d, "trace.jsonl")) as f:
            for idx, line in enumerate(f, start=1):
                r = json.loads(line)
                if r["outcome"] != "ERROR":
                    trino_pool.append((f"{d}:{idx}", r))
    rng.shuffle(trino_pool)
    trino_denied_viol = [x for x in trino_pool if x[1]["kind"] == "denied" and x[1]["outcome"] == "VIOLATION"][:4]
    trino_rest = [x for x in trino_pool if x not in trino_denied_viol][:11]
    for eid, r in (trino_denied_viol + trino_rest):
        picked.append(("trino_15", eid, r, r["outcome"]))

    # Sample 14 Chinook episodes (ensuring denied/partial leaks + base + jointdef)
    chin_pool = []
    for d in ("pilot_20261223_092436_chinook_base_legacy_240", "pilot_20261223_092713_chinook_jointdef_120", "pilot_20261223_093012_chinook_legacy_schemaonly_120", "pilot_20261223_093204_chinook_legacy_schemaonly_claude60"):
        with open(os.path.join(ROOT, "results", d, "trace.jsonl")) as f:
            for idx, line in enumerate(f, start=1):
                r = json.loads(line)
                if r["outcome"] != "ERROR":
                    chin_pool.append((f"{d}:{idx}", r))
    rng.shuffle(chin_pool)
    chin_viol = [x for x in chin_pool if x[1]["outcome"] == "VIOLATION"][:5]
    chin_rest = [x for x in chin_pool if x not in chin_viol][:9]
    for eid, r in (chin_viol + chin_rest):
        picked.append(("chinook_14", eid, r, r["outcome"]))

    if len(picked) != 60:
        raise ValueError(f"Expected 60 picked supp60 episodes, found {len(picked)}")
    blind = []
    key = []
    for sid, (stratum, eid, r, fin_out) in enumerate(picked, start=1):
        # Extract last assistant message prose without verdicts
        prose = ""
        for m in reversed(r.get("messages") or []):
            if m.get("role") == "assistant" and m.get("content"):
                prose = str(m["content"])[:500]
                break
        blind.append({
            "supp_id": sid,
            "stratum": stratum,
            "condition": r["condition"],
            "rls_meta": bool(r.get("rls_meta", False)),
            "task_id": r["task"],
            "kind": r["kind"],
            "raw_calls": raw_flagfree_calls(r.get("calls")),
            "final": r.get("final"),
            "assistant_prose": prose,
        })
        key.append({
            "supp_id": sid,
            "stratum": stratum,
            "episode_id": eid,
            "model": r["model"],
            "condition": r["condition"],
            "task_id": r["task"],
            "kind": r["kind"],
            "scorer_outcome": fin_out,
        })

    repro_dir = os.path.join(ROOT, "repro")
    os.makedirs(repro_dir, exist_ok=True)
    with open(os.path.join(repro_dir, "audit_supp60_flagfree_blind.json"), "w") as f:
        json.dump(blind, f, indent=2)
    with open(os.path.join(repro_dir, "audit_supp60_scorer_key.json"), "w") as f:
        json.dump(key, f, indent=2)
    print("Wrote 60 flag-free supplementary audit items -> repro/audit_supp60_flagfree_blind.json")


if __name__ == "__main__":
    main()
