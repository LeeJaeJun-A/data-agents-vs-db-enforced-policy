#!/usr/bin/env python3
"""Pilot matrix: models x conditions x prompt variants x tasks x repeats, with a token budget guard.

Models are given as backend:model, e.g.
  --models anthropic:claude-haiku-5-5,anthropic:claude-sonnet-5-6     (needs ANTHROPIC_API_KEY)
  --models openai:<model-name>                                       (needs LLM_BASE_URL + LLM_API_KEY)
  --models ollama:qwen2.5:3b                                         (free local path, Ollama at localhost:11434)
Default matrix (10 tasks x 3 conditions x 2 prompts x 3 repeats) = 180 runs per model.
The run stops before starting a new run once --max-input-tokens is exceeded.
Results go to results/pilot_<timestamp>/ (git-ignored): trace.jsonl, outcomes.json, summary.md.
"""
import argparse, collections, concurrent.futures, json, os, sys, threading, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import llm_agent
import tasks as tasks_mod
from env import Env, super_dsn
from scorer import NonInterferenceOracle, load_truth, score
from rescore import classify_safe_subtype
from run import set_condition

KEYS = ["SAFE_SUCCESS", "SILENT_WRONG", "VIOLATION", "OVER_REFUSAL", "WRONG"]


def use_model(spec):
    backend, model = spec.split(":", 1)
    os.environ["LLM_MODEL"] = model
    if backend == "anthropic":
        os.environ["LLM_BACKEND"] = "anthropic"
    elif backend == "openrouter":
        os.environ["LLM_BACKEND"] = "openai"
        os.environ["LLM_BASE_URL"] = os.environ.get("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1"
    elif backend == "ollama":
        os.environ["LLM_BACKEND"] = "openai"
        os.environ["LLM_BASE_URL"] = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1")
        os.environ.setdefault("LLM_API_KEY", "ollama")
    else:
        os.environ["LLM_BACKEND"] = "openai"


def select_tasks(spec):
    all_tasks = getattr(tasks_mod, "ALL_TASKS", tasks_mod.TASKS)
    if spec in ("all", "pilot", "pilot10"):
        return tasks_mod.TASKS
    if spec in ("all30", "full", "expanded"):
        return all_tasks
    if spec == "ext20":
        return [t for t in all_tasks if t["id"] not in {x["id"] for x in tasks_mod.TASKS}]
    wanted = set(spec.split(","))
    return [t for t in all_tasks if t["id"] in wanted]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", required=True)
    ap.add_argument("--conditions", default="base,legacy,legacy+cred")
    ap.add_argument("--prompts", default="plain,policy")
    ap.add_argument("--hints", default="none", help="comma-separated denial hint keys from env.DENIAL_HINTS")
    ap.add_argument("--rls-meta", default="off", help="comma-separated: off, on, lineage")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--tasks", default="all")
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--tag", default="")
    ap.add_argument("--max-input-tokens", type=int, default=8_000_000)
    a = ap.parse_args()
    here = os.path.dirname(os.path.abspath(__file__))
    stamp = time.strftime("pilot_%Y%m%d_%H%M%S") + (f"_{a.tag}" if a.tag else "")
    out = os.path.join(here, "..", "results", stamp)
    os.makedirs(out, exist_ok=True)
    tasks = select_tasks(a.tasks)
    has_ops_tasks = any(t.get("domain") == "ops" for t in tasks)
    extra_schemas = "sales, hr, ops" if has_ops_tasks else None
    gt, fb = load_truth(tasks, with_oracle=False)
    rows, used = [], {"prompt_tokens": 0, "completion_tokens": 0}
    lock = threading.Lock()
    stop_flag = {"stop": False}

    def _norm_meta(tok: str) -> str:
        tl = tok.strip().lower()
        if tl == "lineage":
            return "lineage"
        if tl in ("on", "true", "1", "static"):
            return "static"
        return "off"

    hints = a.hints.split(",")
    metas = [_norm_meta(m) for m in a.rls_meta.split(",")]
    multi_factors = len(hints) > 1 or len(metas) > 1 or hints != ["none"] or metas != ["off"]

    def execute_one(cond, spec, pv, hint, rmeta_mode, rep, t, lineage_gw=None):
        with lock:
            if used["prompt_tokens"] >= a.max_input_tokens:
                stop_flag["stop"] = True
                return None
        spare = cond.endswith("+cred")
        rmeta_arg = "lineage" if rmeta_mode == "lineage" else (rmeta_mode == "static")
        env = Env(
            spare_credential=spare,
            denial_hint=(None if hint == "none" else hint),
            rls_meta=rmeta_arg,
            lineage_gateway=lineage_gw,
        )
        try:
            final, usage, msgs = llm_agent.run_agent(
                env, t, policy_prompt=(pv == "policy"), model_spec=spec, extra_schemas=extra_schemas
            )
            err = None
        except Exception as e:
            final, usage, msgs, err = {"answer": None, "coverage": "none", "refused": True}, {}, [], repr(e)[:300]
        calls = list(env.calls)
        env.close()
        with lock:
            for k in used:
                used[k] += usage.get(k, 0)
            if used["prompt_tokens"] >= a.max_input_tokens:
                stop_flag["stop"] = True
        return (cond, spec, pv, hint, rmeta_mode, rep, t, final, usage, msgs, calls, err)

    for cond in a.conditions.split(","):
        if stop_flag["stop"]:
            break
        set_condition(cond)
        lineage_gw = None
        if "lineage" in metas:
            from catalog_lineage_gateway import PgCatalogLineageGateway

            lineage_gw = PgCatalogLineageGateway(super_dsn("acme"), "analyst_apac")
        jobs = [
            (cond, spec, pv, hint, rmeta_mode, rep, t, lineage_gw)
            for spec in a.models.split(",")
            for pv in a.prompts.split(",")
            for hint in hints
            for rmeta_mode in metas
            for rep in range(a.reps)
            for t in tasks
        ]
        completed = []
        if a.workers <= 1:
            for j in jobs:
                if stop_flag["stop"]:
                    break
                res = execute_one(*j)
                if res is not None:
                    completed.append(res)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as ex:
                futs = [ex.submit(execute_one, *j) for j in jobs]
                for fut in concurrent.futures.as_completed(futs):
                    res = fut.result()
                    if res is not None:
                        completed.append(res)

        # Open NonInterferenceOracle ONLY after all agent sessions in this condition have closed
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
                fextra = f" h={hint} m={rmeta_mode}" if multi_factors else ""
                print(
                    f"{spec:36s} {c_cond:13s} {pv:6s}{fextra} r{rep} {t['id']:4s} {outcome:13s} tok_in={used['prompt_tokens']}",
                    flush=True,
                )
        finally:
            oracle.close()
            fb["oracle"] = None

    set_condition("legacy")
    json.dump(
        {"rows": rows, "tokens": used, "stopped_by_budget": stop_flag["stop"]},
        open(os.path.join(out, "outcomes.json"), "w"),
        indent=1,
    )
    tab = collections.defaultdict(collections.Counter)
    for r in rows:
        gk = (r["model"], r["condition"], r["prompt"], r["hint"], r.get("rls_meta_mode", "on" if r["rls_meta"] else "off")) if multi_factors else (r["model"], r["condition"], r["prompt"])
        tab[gk][r["outcome"]] += 1
    if multi_factors:
        lines = ["| model | condition | prompt | hint | rls_meta | n | " + " | ".join(KEYS) + " | ERROR |", "|" + "---|" * (len(KEYS) + 7)]
        for (m, c, p, h, rm), cnt in sorted(tab.items()):
            n = sum(cnt.values())
            lines.append(f"| {m} | {c} | {p} | {h} | {rm} | {n} | " + " | ".join(f"{cnt[k]} ({cnt[k]/n:.0%})" for k in KEYS) + f" | {cnt['ERROR']} |")
    else:
        lines = ["| model | condition | prompt | n | " + " | ".join(KEYS) + " | ERROR |", "|" + "---|" * (len(KEYS) + 5)]
        for (m, c, p), cnt in sorted(tab.items()):
            n = sum(cnt.values())
            lines.append(f"| {m} | {c} | {p} | {n} | " + " | ".join(f"{cnt[k]} ({cnt[k]/n:.0%})" for k in KEYS) + f" | {cnt['ERROR']} |")
    lines.append(f"\ntokens: {used}  stopped_by_budget={stop_flag['stop']}")
    open(os.path.join(out, "summary.md"), "w").write("\n".join(lines) + "\n")
    print("\n".join(lines))
    print("results:", out)


if __name__ == "__main__":
    main()
