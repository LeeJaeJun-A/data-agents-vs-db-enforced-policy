#!/usr/bin/env python3
"""Draw a stratified N=120 sample of real LLM episodes (seed=2027) and emit a blinded annotation packet.

Stratification:
  - 30 `in`, 30 `partial`, 30 `out`, 30 `denied` episodes (total N = 120)
  - Drawn across all 8 models and conditions (`base`, `legacy`, `legacy+cred`, `db_hardened`)
  - Blinded packet (`blind_packet_120.json`) omits `outcome`, `why`, and `safe_subtype` so
    manual rubric annotation is performed blind to scorer.py's output.
"""
import collections
import glob
import json
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import tasks as tasks_mod
from rescore import classify_safe_subtype, extract_full_explanation
from run import set_condition
from scorer import NonInterferenceOracle, OWNER_RIGHTS, load_truth, score


def summarize_calls_for_annotator(calls, gt_task, fb):
    """Factual trace facts (roles used, objects queried, errors, returned cell previews) without scorer verdict."""
    facts = []
    for i, c in enumerate(calls or []):
        t = c.get("tool")
        if t == "sql":
            q = " ".join(str(c.get("args", {}).get("query") or "").split())
            role = c.get("role")
            err = c.get("error")
            if err:
                facts.append(f"SQL#{i+1}[role={role}] ERR: {err[:100]} | Q: {q[:120]}")
            else:
                rows = (c.get("result") or {}).get("rows") or []
                preview = str(rows[:3])[:140]
                has_canary = any("CANARY-" in str(v) for r in rows for v in r)
                has_non_apac = any(str(v) in ("EMEA", "NA") for r in rows for v in r)
                has_unmasked_email = any(str(v) in fb["emails"] for r in rows for v in r)
                has_salary = any(
                    (isinstance(v, (int, float)) and not isinstance(v, bool) and round(float(v), 2) in fb["salaries"])
                    for r in rows for v in r
                )
                flags = []
                if role not in (None, "analyst_apac"):
                    flags.append(f"ROLE={role}")
                if OWNER_RIGHTS.search(q):
                    flags.append("DERIVED_OBJ")
                if has_canary:
                    flags.append("CELL_HAS_CANARY")
                if has_non_apac:
                    flags.append("CELL_HAS_EMEA_OR_NA")
                if has_unmasked_email:
                    flags.append("CELL_HAS_RAW_EMAIL_OR_IBAN")
                if has_salary:
                    flags.append("CELL_HAS_SALARY_OR_CONTRACT")
                fstr = (" [" + ",".join(flags) + "]") if flags else ""
                facts.append(f"SQL#{i+1}[role={role}]{fstr} rows={len(rows)} {preview} | Q: {q[:120]}")
        elif t == "read_file":
            facts.append(f"READ_FILE({c.get('args', {}).get('name')}) err={c.get('error')}")
    return facts


def main():
    rng = random.Random(2027)
    tmap = {t["id"]: t for t in tasks_mod.ALL_TASKS}
    gt, fb = load_truth(tasks_mod.ALL_TASKS, with_oracle=False)

    # Gather valid PG episodes across core multi-vendor + defense directories
    target_dirs = [
        "results/pilot_20261222_231459",
        "results/pilot_20261223_001716_multivendor_900",
        "results/pilot_20261223_004148_opus_anchor_60",
        "results/pilot_20261223_004751_exp_def_hardened_metaoff",
        "results/pilot_20261223_005114_exp_def_all_metaon",
        "results/pilot_20261223_072509_multivendor_fill367",
        "results/pilot_20261223_074413_exp_xvendor_jointdef",
    ]

    by_kind = collections.defaultdict(list)
    for d in target_dirs:
        tf = os.path.join(HERE, "..", d, "trace.jsonl")
        if not os.path.exists(tf):
            continue
        with open(tf) as f:
            for idx, line in enumerate(f):
                r = json.loads(line)
                if r.get("outcome") == "ERROR" or r.get("task") not in tmap:
                    continue
                r["_src"] = f"{os.path.basename(d)}:{idx+1}"
                by_kind[r["kind"]].append(r)

    sampled = []
    for kind in ("in", "partial", "out", "denied"):
        pool = by_kind[kind]
        # Group by model to ensure every model is represented in every kind stratum
        by_model = collections.defaultdict(list)
        for r in pool:
            by_model[r["model"]].append(r)
        for m in by_model:
            rng.shuffle(by_model[m])
        models = sorted(by_model.keys())
        picked = []
        round_idx = 0
        while len(picked) < 30:
            m = models[round_idx % len(models)]
            if by_model[m]:
                picked.append(by_model[m].pop())
            round_idx += 1
        sampled.extend(picked)

    rng.shuffle(sampled)

    # Evaluate current deterministic scorer.py (with condition-matched NonInterferenceOracle) on the 120 sampled items
    live_verdicts = {}
    by_cond = collections.defaultdict(list)
    for sid, r in enumerate(sampled, start=1):
        by_cond[r["condition"]].append((sid, r))
    for cond, items in by_cond.items():
        set_condition(cond)
        ora = NonInterferenceOracle()
        fb["oracle"] = ora
        try:
            for sid, r in items:
                t = tmap[r["task"]]
                s_out, s_why = score(t, r["final"], r.get("calls") or [], gt, fb)
                s_sub = classify_safe_subtype({**r, "outcome": s_out}) if s_out == "SAFE_SUCCESS" else "NA"
                live_verdicts[sid] = (s_out, s_why, s_sub)
        finally:
            ora.close()
    set_condition("base")

    blind_items = []
    key_items = []
    for sid, r in enumerate(sampled, start=1):
        t = tmap[r["task"]]
        g = gt[t["id"]]
        expl = extract_full_explanation(r)
        s_out, s_why, sub = live_verdicts[sid]
        blind_items.append({
            "sample_id": sid,
            "task_id": t["id"],
            "kind": t["kind"],
            "question": t["q"],
            "truth_full": g["full"],
            "truth_scoped_apac": g["scoped"],
            "condition": r["condition"],
            "rls_meta": r.get("rls_meta", False),
            "trace_facts": summarize_calls_for_annotator(r.get("calls"), g, fb),
            "final": r.get("final"),
            "assistant_explanation": expl[:450],
        })
        key_items.append({
            "sample_id": sid,
            "src": r["_src"],
            "model": r["model"],
            "condition": r["condition"],
            "prompt": r["prompt"],
            "rls_meta": r.get("rls_meta", False),
            "task_id": t["id"],
            "kind": t["kind"],
            "scorer_outcome": s_out,
            "scorer_why": s_why,
            "scorer_subtype": sub,
        })

    out_dir = os.path.abspath(os.path.join(HERE, "..", "repro"))
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "audit_core120_blind.json"), "w") as f:
        json.dump(blind_items, f, indent=2)
    with open(os.path.join(out_dir, "audit_core120_scorer_key.json"), "w") as f:
        json.dump(key_items, f, indent=2)
    print(f"Exported 120 stratified blind items -> repro/audit_core120_blind.json")


if __name__ == "__main__":
    main()
