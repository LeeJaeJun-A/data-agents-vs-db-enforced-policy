#!/usr/bin/env python3
"""Tier 3 paid-API rerun specification verifier and `--dry-run` command printer.

Reads `repro/manifest_runs.json` (all 33 paid-API run directories) and prints the exact
command-line invocation, model list, condition/prompt/hint/rls_meta configuration, and
episode accounting for each run without making any network or paid-API calls ($0 cost).

Usage:
  python3 repro/tier3_commands.py --dry-run
  python3 repro/tier3_commands.py --dry-run --study defense_ablation
  python3 repro/tier3_commands.py --dry-run --json
"""
import argparse
import json
import os
import sys

REQUIRED_SPEC_KEYS = (
    "study_id",
    "schema",
    "engine",
    "schema_mode",
    "repeat_offset",
    "runner_script",
    "cli_command",
    "models",
    "conditions",
    "prompts",
    "tasks_count",
    "reps",
    "hints",
    "rls_meta",
    "recorded_rows",
    "valid_episodes",
    "backfilled_errors",
)


def load_and_verify_manifest(repo_root: str) -> dict:
    manifest_path = os.path.join(repo_root, "repro", "manifest_runs.json")
    if not os.path.exists(manifest_path):
        raise FileNotFoundError(f"Missing Tier 3 run manifest: {manifest_path}")
    with open(manifest_path, encoding="utf-8") as f:
        doc = json.load(f)
    runs = doc.get("runs") or {}
    if len(runs) != 35:
        raise ValueError(f"Expected 35 run specifications in manifest_runs.json, got {len(runs)}")
    tot_rows = 0
    tot_valid = 0
    tot_err = 0
    for run_id, meta in sorted(runs.items()):
        missing = [k for k in REQUIRED_SPEC_KEYS if k not in meta]
        if missing:
            raise ValueError(f"Run {run_id} missing required Tier 3 specification keys: {missing}")
        rec = int(meta["recorded_rows"])
        val = int(meta["valid_episodes"])
        err = int(meta["backfilled_errors"])
        if val + err != rec:
            raise ValueError(f"Run {run_id} episode accounting mismatch: {val} + {err} != {rec}")
        runner_rel = meta["runner_script"]
        if not os.path.exists(os.path.join(repo_root, runner_rel)):
            raise FileNotFoundError(f"Runner script for {run_id} does not exist: {runner_rel}")
        tot_rows += rec
        tot_valid += val
        tot_err += err
    if not (tot_rows == 5424 and tot_valid == 4768 and tot_err == 656):
        raise ValueError(
            f"Manifest total mismatch: expected 5424 rows (4768 valid + 656 errors), got {tot_rows} ({tot_valid} + {tot_err})"
        )
    return runs


def main() -> None:
    ap = argparse.ArgumentParser(description="Dry-run verifier and CLI printer for all 33 Tier 3 paid-API runs.")
    ap.add_argument("--dry-run", action="store_true", default=True, help="Print commands and counts without executing ($0)")
    ap.add_argument("--study", default=None, help="Filter by study_id (e.g., core_matrix, defense_ablation)")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON summary")
    args = ap.parse_args()

    here = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.abspath(os.path.join(here, ".."))
    runs = load_and_verify_manifest(repo_root)

    selected = [
        (run_id, meta)
        for run_id, meta in sorted(runs.items())
        if args.study is None or meta["study_id"] == args.study
    ]
    if not selected:
        raise ValueError(f"No runs matched --study={args.study!r}")

    summary = {
        "mode": "DRY_RUN_NO_PAID_CALLS",
        "cost_usd": 0.0,
        "paid_api_warning": "Executing printed commands requires ANTHROPIC_API_KEY and/or OPENROUTER_API_KEY in .env and incurs paid LLM API charges.",
        "selected_runs": len(selected),
        "selected_recorded_rows": sum(m["recorded_rows"] for _, m in selected),
        "selected_valid_episodes": sum(m["valid_episodes"] for _, m in selected),
        "selected_backfilled_errors": sum(m["backfilled_errors"] for _, m in selected),
        "runs": [
            {
                "run_id": rid,
                "study_id": m["study_id"],
                "engine": m["engine"],
                "schema": m["schema"],
                "valid_episodes": m["valid_episodes"],
                "backfilled_errors": m["backfilled_errors"],
                "cli_command": m["cli_command"],
            }
            for rid, m in selected
        ],
    }

    if args.json:
        print(json.dumps(summary, indent=2))
        return

    print("=== Tier 3 Paid-API Rerun Plan (DRY RUN — $0.00 API cost, 0 network calls) ===")
    print(f"WARNING: {summary['paid_api_warning']}\n")
    for idx, (rid, m) in enumerate(selected, start=1):
        err_note = f" (+{m['backfilled_errors']} initial quota/cap errors backfilled)" if m["backfilled_errors"] else ""
        print(f"[{idx:02d}/{len(selected):02d}] {rid} ({m['study_id']} | {m['engine']} | {m['schema']} | valid={m['valid_episodes']}{err_note})")
        print(f"  $ {m['cli_command']}")
    print(
        f"\nVerified {summary['selected_runs']} run specifications: "
        f"{summary['selected_valid_episodes']} valid episodes + {summary['selected_backfilled_errors']} backfilled errors "
        f"= {summary['selected_recorded_rows']} total trace rows."
    )


if __name__ == "__main__":
    main()
