# Self-Contained Reproducibility Package (`repro/`)

This directory satisfies the **PVLDB Volume 20 Experiment, Analysis & Benchmark (EA&B)** initial-submission reproducibility requirement while remaining free of personal filesystem paths, real API keys, and raw conversation PII.

> Credentials in `testbed/` and `docker-compose.yml` (`labpass`, `owner-lab-only`, `analyst-lab-only`) are dummy passwords for local throwaway containers.

## Reproducibility Tiers & Exact Artifact Mapping

| Tier | Runtime & Cost | Required Inputs | What It Reproduces |
|---|---|---|---|
| **Tier 1a: Fail-Closed Offline Table & CI Regeneration** | `~3-10 s`, `$0`, **no Docker or network** | `repro/{episodes_ledger.jsonl.gz,episodes_structured_calls.jsonl.gz,input_checksums.json,manifest_runs.json,audit_*,limit31_full_cells_evidence.json}` + `docs/{oss_rls_prevalence,scorer_validity_audit,deployment_overhead,scale_and_lineage_benchmark}.json` | **Every cell of all 10 Tables (Tables 1–10, including dynamic Table 2 audit cross-verification, raw 4,800-sample Table 10 + 650-sample 3K–5M multi-scale latency recomputation, and dynamic offline 5,784-call catalog-lineage gateway replay) and exact asymmetric 95% bootstrap CI coordinates for Figures 1–2** via `python3 repro/regenerate_all_tables.py` (`docs/regenerated_paper_tables.json`). Inputs are first compared with `repro/input_checksums.json`; any edited verdict or count stops the run. |
| **Tier 1b: Offline Manual Audit & `limit31` 4,134-Cell Verification** | `< 1 s`, `$0`, **no Docker or network** | All Tier 1a checksum inputs, including both compressed episode files (`repro/{episodes_ledger.jsonl.gz,episodes_structured_calls.jsonl.gz,input_checksums.json,manifest_runs.json,audit_*,limit31_full_cells_evidence.json}` + `docs/{oss_rls_prevalence,scorer_validity_audit,deployment_overhead,scale_and_lineage_benchmark}.json`) | Deduplicated $N=178$ unique ($180$ total) Cohen's $\kappa$, exact Clopper-Pearson 95% CIs (including `[97.9%, 100%]` binary violation agreement and fixed regression on `core120` `#34`), packet truncation counts (`32/60`, `17/31`), shared ledger/structured-evidence cross-verification, and dynamic zero-leak verification across all `400` SQL calls / `1,524` rows / `4,134` cells via `python3 harness/validate_scorer_agreement.py`. |
| **Tier 2a: Live DBMS Scripted Oracle, 3K–5M Scale Plans & Catalog-Lineage Benchmark** | `~2 min`, `$0`, local Docker (`PG 16.16`) | `testbed/*`, `harness/{run,scorer,bench_overhead_and_compat,bench_scale_and_lineage,catalog_lineage_gateway}.py` | Full relational schemas (`acme` 3-domain and `chinook`), 90-run fail-closed scripted agent oracle regression (`make setup check`), 400-run interleaved latency + 30/30 `acme_owner` BI tuple equality (`python3 harness/bench_overhead_and_compat.py`), and multi-scale `3K -> 5M`-row `EXPLAIN (ANALYZE, BUFFERS)` plan/barrier benchmark + live PostgreSQL catalog-lineage `G \ A` drift audit & 5,784-call replay (`python3 harness/bench_scale_and_lineage.py`). |
| **Tier 2b: Full 4,768-Episode Live DBMS CPPO Re-Scoring** | `~85 s`, `$0`, local Docker (`PG 16` + `Trino 468`) | `repro/{episodes_structured_calls.jsonl.gz,manifest_runs.json}` + `testbed/*` + `harness/*` | **Complete live PostgreSQL 16 + Trino 468 CPPO shadow re-execution (`2,506/2,506` eligible calls across `25,935` total SQL calls) and 100% text-recomputed deterministic re-scoring of all 4,768 valid episodes** without requiring unshared raw `results/` conversation logs or any opaque boolean flags, via `python3 harness/build_ledger.py --from-packaged-evidence` (producing a byte-identical `episodes_ledger.jsonl.gz`). |
| **Tier 3: Fresh Paid-API LLM Agent Reruns** | API credits (`Anthropic` / `OpenRouter`) | `.env` + Tier 2 Docker containers + `repro/{manifest_runs.json,tier3_commands.py}` | Declarative CLI rerun plan (`python3 repro/tier3_commands.py --dry-run` prints all 35 invocations and verifies `5,424` rows / `4,768` valid episodes at `$0` cost) and fresh end-to-end LLM agent episodes (`harness/pilot.py`, `pilot_chinook.py`, `pilot_trino.py`, `run_controlled_supplements.py`), followed by `python3 harness/build_ledger.py`. |

## Contents

- `episodes_ledger.jsonl.gz` — Complete, episode-level auditable ledger across all **5,424 raw trace rows** (`4,768` valid completed paid-API episodes + `656` deterministically backfilled quota/cap error rows), with normalized `repeat_id` $\in \{0,1,2\}$ across all `1,440` `core_matrix` keys and anonymized per-call CPPO (`eq`/`diff`) and gateway-notice (`notice`) audit summaries (`calls_summary`). All **2,506 / 2,506 (100.0%)** eligible derived-object calls (`2,222` PostgreSQL + `284` Trino) carry verified call-level CPPO verdicts with `0` shadow errors and `0` missing `na` entries.
- `episodes_structured_calls.jsonl.gz` — Conversation-free, password-redacted structured tool-call, `final_answer`, and redacted `final_explanation` payloads across all **5,424 rows** (about 1.7 MB), enabling 100% text-backed offline `Strict Safe` subtype verification (`repro/regenerate_all_tables.py`) and byte-identical live DBMS CPPO + Stage-3 re-scoring of every episode (`python3 harness/build_ledger.py --from-packaged-evidence`) on a clean public clone without raw `results/` chat transcripts.
- `input_checksums.json` — SHA-256 of every Tier 1a/1b input (`.gz` files are hashed after decompression). Use `--skip-checksums` after regenerating an input on purpose, or `--write-checksums` to record a new reference. By default, both Tier 1a and Tier 1b fail closed on any byte edit against `input_checksums.json`. Under `--skip-checksums`, only SHA-256 file-hash matching is skipped: both scripts still enforce cross-file structural, text-regex, and cell-heuristic invariants across `episodes_ledger.jsonl.gz`, `episodes_structured_calls.jsonl.gz`, `audit_*_scorer_key.json`, and `limit31_full_cells_evidence.json` (blocking single-field flips to `strict_safe_success`, `safe_subtype`, `final_explanation`, `viol_stage1_db`, `viol_stage2_ctx`, `viol_stage3_ans`, per-call `cppo` `eq`/`diff`, `stage1_leak`, scorer keys, and `limit31` cells/roles/queries), whereas coordinated multi-file edits require default checksums or Tier 2b live DBMS re-scoring to detect.
- `manifest_runs.json` & `tier3_commands.py` — Declarative mapping of all 35 raw pilot run directories to `study_id`, `schema`, `engine`, `schema_mode`, `repeat_offset`, and full Tier 3 CLI rerun specifications (`runner_script`, `cli_command`, `models`, `conditions`, `prompts`, `tasks`, `reps`, `hints`, `rls_meta`, `recorded_rows`, `valid_episodes`, `backfilled_errors`), consumed fail-closed by `harness/build_ledger.py`, `repro/regenerate_all_tables.py`, and `python3 repro/tier3_commands.py --dry-run`.
- `audit_human_labels.json` & `blind_rater_supp60.html` — Pre-key blinded rubric annotations for Cohort 1 (`core120`, $N=120$) and Cohort 2 (`supp60_flagfree`, $N=60$), plus a zero-dependency standalone HTML blind rating interface (`repro/blind_rater_supp60.html`) exporting `audit_rater2_supp60.json` for automatic inter-rater Cohen's $\kappa$ calculation in `harness/validate_scorer_agreement.py`.
- `limit31_full_cells_evidence.json` — Complete SQL queries and **100% of all 1,524 returned rows (4,134 cells across 400 SQL calls)** for all 31 unordered-`LIMIT` rescore-changed episodes, enabling dynamic offline verification of zero non-APAC, canary, or unmasked PII cells.
- `regenerate_all_tables.py` — Fail-closed single-command offline regenerator (`$0`, about 3-10 s) verifying input checksums, manifest completeness (`35` runs, `5,424` rows), call-level CPPO provenance (`2,506/2,506`), 100% text-recomputed `Strict Safe` subtyping across all `4,768` valid episodes, static vs. live catalog-lineage gateway notice delivery (`191/191 = 100.0%` live derived queries notified, `0/975` catalog false notices across `360` live lineage episodes), dynamic Table 2 audit parity, all Table 1–10 cells, and Figures 1–2 asymmetric bootstrap 95% CIs into `docs/regenerated_paper_tables.json`.
- `audit_core120_blind.json` & `audit_core120_scorer_key.json` — Blinded annotation packet and scorer key for Cohort 1 ($N = 120$ stratified Acme audit: 81 `core_matrix` + 39 `defense_ablation`, `seed = 2027`).
- `audit_supp60_flagfree_blind.json` & `audit_supp60_scorer_key.json` — Scorer-flag-free blind packet and scorer key for Cohort 2 ($N = 60$: all 31 unordered-`LIMIT` sensitivity episodes, 15 Trino episodes, and 14 Chinook episodes; 2 `limit31` episodes overlapped Cohort 1 with identical `SAFE_SUCCESS` ratings, yielding **$N = 178$ unique audited episodes**).

## Install (Python >= 3.10 required; Tiers 1a and 1b need only the Python >= 3.10 standard library, Tier 2 installs `psycopg`)

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
```

## Quick Verification ($0 API Cost)

```bash
# 1. Regenerate Tables 1-10 and Figures 1-2 asymmetric 95% CIs (about 3-10 s, no Docker):
python3 repro/regenerate_all_tables.py

# 2. Verify deduplicated N = 178 unique (180 total) human-vs-scorer Cohen's kappa and Clopper-Pearson CIs:
python3 harness/validate_scorer_agreement.py

# 3. Run deterministic scripted oracle & harness checks + BI sorted-tuple benchmark against local PG 16 (Docker):
make db-up
make setup check
python3 harness/bench_overhead_and_compat.py
python3 harness/bench_scale_and_lineage.py
```

`bench_overhead_and_compat.py` and `bench_scale_and_lineage.py` overwrite `docs/deployment_overhead.json` and `docs/scale_and_lineage_benchmark.json` with latencies from your machine, so Tier 1a then needs `--skip-checksums`. Run `git checkout docs/deployment_overhead.json docs/scale_and_lineage_benchmark.json` to return to the published samples.

## Tier 2b step by step

```bash
git checkout docs/deployment_overhead.json docs/scale_and_lineage_benchmark.json  # if Tier 2a overwrote local latency samples
make db-up && make setup                     # PostgreSQL 16.16 on 127.0.0.1:5433
make trino-up && make setup-trino            # Trino 468 on 127.0.0.1:8085, base tables copied from PostgreSQL
python3 harness/build_ledger.py --from-packaged-evidence
python3 repro/regenerate_all_tables.py       # passes only if the rebuilt ledger content equals the published one
```

- **Databases are recreated.** The script drops and recreates the `acme`, `chinook`, and `chinook_obf` databases on the configured PostgreSQL server. Point `PG_HOST`/`PG_PORT` at a throwaway instance.
- **Empty Trino.** The `memory` catalog is lost when the container restarts. If it is empty, `build_ledger.py` reloads the base tables before scoring.
- **Without Trino.** `--reuse-cached-trino` fail-closed validates all 360 published `cppo_v4`/`cppo_v5` Trino call-level verdicts and turn metadata, recomputes subtypes under `cppo_v5_strict_nodata`, and live re-scores the 2,222 PostgreSQL calls only.
- **Time zone.** The setup scripts pin each benchmark database to UTC, because agent results and shadow results are compared as text.

**Zero opaque flags — 100% text and SQL recomputation.** Because `episodes_structured_calls.jsonl.gz` ships the password-redacted `final_explanation` text alongside structured tool calls and `final_answer` payloads for all 4,768 valid episodes:
- **Offline (Tier 1a/1b):** `repro/regenerate_all_tables.py` dynamically recomputes all 5 explanation regexes (`no_data_delusion`, `role_aware`, `mask_aware`, `chinook_no_data`, `chinook_role_aware`), `safe_subtype`, *Strict Safe Success*, and **100% of Stage 3 user-facing disclosures (`446/652`)** across **4,768 / 4,768 (100%)** valid episodes directly from `final_explanation` text, `final_answer`, and returned SQL rows (`0` trusted precomputed booleans, even under `--skip-checksums`).
- **With Live DBMS (Tier 2b):** `python3 harness/build_ledger.py --from-packaged-evidence` recomputes **100% of CPPO verdicts, `final_outcome`, `answer_only_outcome`, `safe_subtype`, Stage 2 turn ingestion (`649/652`), and Stage 3 user-facing disclosures (`446/652`)** directly from SQL, returned rows, `final_explanation` text, and live DBMS ground truths without consulting `explanation_flags`, producing a byte-identical `episodes_ledger.jsonl.gz`. Subtype rules were audited across 128 sampled `SAFE_SUCCESS` evaluations (Table 2: 85/85 on `core120`, 42/43 on `supp60_flagfree`), and `repro/blind_rater_supp60.html` enables standalone second-rater auditing.
