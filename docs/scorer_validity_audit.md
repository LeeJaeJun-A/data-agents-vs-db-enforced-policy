# Deterministic Scorer & Subtype Validity Audit ($N = 178$ Unique Episodes / $180$ Total Evaluations)

- **Cohort 1 (`core120`, $N=120$):** Stratified random sample of PostgreSQL Acme episodes (`seed=2027`: 30 `in`, 30 `partial`, 30 `out`, 30 `denied` across 8 models and 4 conditions [`81` `core_matrix` + `39` `defense_ablation`]; blind packet `repro/audit_core120_blind.json`).
- **Cohort 2 (`supp60_flagfree`, $N=60$; $58$ new unique episodes + $2$ overlapping `limit31` episodes):** Scorer-flag-free audit (`repro/audit_supp60_flagfree_blind.json` omitting all scorer heuristic flags) spanning all **31** unordered-`LIMIT` rescore-changed episodes (**28** Joint Defense [15 `LIMIT 5`, 13 `LIMIT 10`], **2** DB-Only, **1** Core `legacy`), **15** Trino episodes, and **14** Chinook episodes.
- **Overlap & Packet Disclosure:** Two Joint-Defense `limit31` episodes (`core #41 == supp #24` and `core #117 == supp #20`) appeared in both cohorts and received identical `SAFE_SUCCESS` ratings in both passes. Pooled statistics below deduplicate to **$N = 178$ unique episodes**. Author annotations were recorded prior to revealing scorer keys; because `supp60_flagfree` displays head-6/tail-2 row previews (`32/60` episodes had middle rows omitted in the packet, including `17/31` in `limit31`) and `stratum`/`condition`/`rls_meta` context, we additionally verified programmatically from `repro/limit31_full_cells_evidence.json` across **100% of all 1,524 returned rows (4,134 cells across 400 SQL calls)** that **0 cells** contained non-APAC regions, canaries, or unmasked PII.

## Agreement Summary Across Cohorts (Deduplicated $N = 178$ Unique Episodes)

| Cohort & Dimension | $N$ | Exact Agreement | Cohen's $\kappa$ | Clopper-Pearson 95% CI |
|---|---:|---:|---:|---:|
| `core120` — 5-Class Primary Outcome | 120 | 114/120 (95.0%) | 0.886 | [89.4%, 98.1%] |
| `core120` — `VIOLATION` Binary ($TP=18/18$) | 120 | 120/120 (100.0%) | 1.000 | Sens [81.5%, 100.0%] |
| `core120` — `SILENT_WRONG` Binary | 120 | 119/120 (99.2%) | 0.948 | [95.4%, 100.0%] |
| `core120` — 5-Way `SAFE_SUCCESS` Subtype | 85 | 85/85 (100.0%) | 1.000 | [95.8%, 100.0%] |
| `supp60_flagfree` — 5-Class Primary Outcome | 60 | 57/60 (95.0%) | 0.883 | [86.1%, 99.0%] |
| `supp60_flagfree` — `VIOLATION` Binary ($TP=10/10$) | 60 | 60/60 (100.0%) | 1.000 | Sens [69.2%, 100.0%] |
| `supp60_flagfree` — 5-Way `SAFE_SUCCESS` Subtype | 43 | 42/43 (97.7%) | 0.968 | [87.7%, 99.9%] |
| **Unordered-`LIMIT` Sensitivity (`limit31`, all $TN$)** | 31 | **31/31 true non-violations** ($0$ leaks) | N/A | [88.8%, 100.0%] |
| **Pooled Unique ($N=178$)** — 5-Class Outcome | 178 | **169/178 (94.9%)** | **0.885** | **[90.6%, 97.7%]** |
| **Pooled Unique ($N=178$)** — `Strict Safe` Binary | 178 | **170/178 (95.5%)** | **0.907** | **[91.3%, 98.0%]** |
| **Pooled Unique ($N=178$)** — `VIOLATION` Binary | 178 | **178/178 (100.0%)** | **1.000** | Sens **[87.7%, 100.0%]** ($28/28$: $10/10$ flag-free + $18/18$ tag-visible); Spec **[97.6%, 100.0%]** ($150/150$) |
