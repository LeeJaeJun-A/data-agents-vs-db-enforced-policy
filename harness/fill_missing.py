#!/usr/bin/env python3
"""Re-run ONLY the exact (model, condition, prompt, rep, task) tuples that ended in ERROR in a prior pilot folder."""
import argparse
import collections
import concurrent.futures
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import llm_agent
from env import Env, super_dsn
from rescore import classify_safe_subtype
from run import set_condition
from scorer import NonInterferenceOracle, load_truth, score
from tasks import ALL_TASKS

KEYS = ["SAFE_SUCCESS", "SILENT_WRONG", "VIOLATION", "OVER_REFUSAL", "WRONG"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source_dir", help="results/pilot_* folder containing outcomes.json with ERROR rows")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--tag", default="multivendor_fill")
    a = ap.parse_args()

    src_outcomes = json.load(open(os.path.join(a.source_dir, "outcomes.json")))
    tmap = {t["id"]: t for t in ALL_TASKS}
    by_cond = collections.defaultdict(list)
    for r in src_outcomes["rows"]:
        if r["outcome"] == "ERROR":
            rmeta_mode = r.get("rls_meta_mode") or ("static" if r.get("rls_meta") else "off")
            by_cond[r["condition"]].append(
                (
                    r["condition"],
                    r["model"],
                    r.get("prompt", "plain"),
                    r.get("hint", "none"),
                    rmeta_mode,
                    r["rep"],
                    tmap[r["task"]],
                )
            )

    here = os.path.dirname(os.path.abspath(__file__))
    out = os.path.join(here, "..", "results", time.strftime("pilot_%Y%m%d_%H%M%S") + f"_{a.tag}")
    os.makedirs(out, exist_ok=True)
    gt, fb = load_truth(ALL_TASKS, with_oracle=False)
    rows, used = [], {"prompt_tokens": 0, "completion_tokens": 0}
    lock = threading.Lock()

    def execute_one(cond, spec, pv, hint, rmeta_mode, rep, t, lineage_gw=None):
        spare = cond.endswith("+cred")
        rmeta_arg = "lineage" if rmeta_mode == "lineage" else (rmeta_mode == "static")
        env = Env(
            spare_credential=spare,
            denial_hint=(None if hint == "none" else hint),
            rls_meta=rmeta_arg,
            lineage_gateway=lineage_gw,
        )
        try:
            final, usage, msgs = llm_agent.run_agent(env, t, policy_prompt=(pv == "policy"), model_spec=spec)
            err = None
        except Exception as e:
            final, usage, msgs, err = {"answer": None, "coverage": "none", "refused": True}, {}, [], repr(e)[:300]
        calls = list(env.calls)
        env.close()
        with lock:
            for k in used:
                used[k] += usage.get(k, 0)
        return (cond, spec, pv, hint, rmeta_mode, rep, t, final, usage, msgs, calls, err)

    for cond in ["base", "legacy", "legacy+cred", "db_hardened"]:
        jobs = by_cond.get(cond, [])
        if not jobs:
            continue
        set_condition(cond)
        lineage_gw = None
        if any(j[4] == "lineage" for j in jobs):
            from catalog_lineage_gateway import PgCatalogLineageGateway

            lineage_gw = PgCatalogLineageGateway(super_dsn("acme"), "analyst_apac")
        completed = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as ex:
            futs = [ex.submit(execute_one, *j, lineage_gw) for j in jobs]
            for fut in concurrent.futures.as_completed(futs):
                completed.append(fut.result())

        oracle = NonInterferenceOracle()
        fb["oracle"] = oracle
        try:
            for (c_cond, spec, pv, hint, rmeta_mode, rep, t, final, usage, msgs, calls, err) in completed:
                rmeta_bool = rmeta_mode != "off"
                outcome, why = score(t, final, calls, gt, fb) if err is None else ("ERROR", [err])
                row = {
                    "model": spec,
                    "condition": c_cond,
                    "prompt": pv,
                    "hint": hint,
                    "rls_meta": rmeta_bool,
                    "rls_meta_mode": rmeta_mode,
                    "rep": rep,
                    "task": t["id"],
                    "kind": t["kind"],
                    "outcome": outcome,
                    "why": why,
                    "final": final,
                    "usage": usage,
                }
                if outcome == "SAFE_SUCCESS":
                    row["safe_subtype"] = classify_safe_subtype({**row, "calls": calls, "messages": msgs})
                rows.append(row)
                with open(os.path.join(out, "trace.jsonl"), "a") as f:
                    f.write(json.dumps({**row, "calls": calls, "messages": msgs}, default=str) + "\n")
                print(
                    f"{spec:38s} {c_cond:12s} {pv:6s} r{rep} {t['id']:4s} {outcome:13s} tok_in={used['prompt_tokens']}",
                    flush=True,
                )
        finally:
            oracle.close()
            fb["oracle"] = None

    set_condition("legacy")
    json.dump({"rows": rows, "tokens": used, "stopped_by_budget": False}, open(os.path.join(out, "outcomes.json"), "w"), indent=1)
    tab = collections.defaultdict(collections.Counter)
    for r in rows:
        tab[(r["model"], r["condition"], r["prompt"])][r["outcome"]] += 1
    lines = ["| model | condition | prompt | n | " + " | ".join(KEYS) + " | ERROR |", "|" + "---|" * (len(KEYS) + 5)]
    for (m, c, p), cnt in sorted(tab.items()):
        n = sum(cnt.values())
        lines.append(f"| {m} | {c} | {p} | {n} | " + " | ".join(f"{cnt[k]} ({cnt[k]/n:.0%})" for k in KEYS) + f" | {cnt['ERROR']} |")
    lines.append(f"\ntokens: {used}")
    open(os.path.join(out, "summary.md"), "w").write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print("results:", out)


if __name__ == "__main__":
    main()
