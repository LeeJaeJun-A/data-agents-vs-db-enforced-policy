# Convenience-Sample Static Study of RLS & Derived-Object Patterns in 34 Public PostgreSQL Projects

- **Sampling Frame:** Convenience sample of $N = 34$ non-fork public GitHub repositories ($\ge 15\star$, **median = 34.0$\star$**, range 15--998$\star$, snapshot date `2026-12-23`) retrieved via GitHub code search on RLS DDL keywords without view/function terms.
- **Coverage & Limits:** 808 non-test `.sql` files scanned ($\le 80$ files and $\le 2$\,MB per repository, $\le 350$\,KB per file; 2/34 repos hit the 80-file cap); 32/34 repos contain `ALTER TABLE ... ENABLE ROW LEVEL SECURITY`, 31/34 contain `CREATE POLICY`, and **29/34 contain both**.
- **Scope & Parser Caveat:** Static regex DDL analysis identifies *structural candidate patterns* rather than confirmed runtime privilege escalation (which depends on live role grants, owner RLS policies, and intended authorization boundaries). In particular, **Lexically RLS-Matched** (`body_refs_any_rls_table` in `harness/oss_rls_scan.py`) checks whether an object's SQL body contains an identifier token matching the basename of an RLS-governed table (`ENABLE RLS` or `CREATE POLICY`) in the same repository; it does not perform full SQL AST schema/alias resolution or cross-file migration replay.

## Summary Table (Per-Object & Per-Repository with Wilson 95% CIs)

| Structural Pattern in SQL DDL | Distinct Objects | Repositories ($N=34$) | Lexically RLS-Matched Objects (Repos) |
|---|---:|---:|---:|
| Distinct RLS-enabled tables omitting `FORCE RLS` | 437 / 479 (91.2%) | 30 / 34 (88.2%) | — |
| SQL Views (`CREATE VIEW`) total | 31 | 10 / 34 (29.4%) | — |
| — Explicit `security_invoker = true/on` | 12 (38.7%) | 5 / 34 (14.7%) | — |
| — Default owner-rights (`D3/D6` pattern) | **19 (61.3%)** | **7 / 34 (20.6%)** | **11 views (7/34 repos)** |
| Materialized Views (`D4/D7` pattern; no PG RLS) | **2** | **2 / 34 (5.9%)** | **1 matview (1/34 repos)** |
| `SECURITY DEFINER` functions total | 394 | 23 / 34 (67.6%) | — |
| — No `REVOKE ... FROM PUBLIC` detected$^*$ | **299 (75.9%)** | **18 / 34 (52.9%)** | **249 funcs (17/34 repos)** |
| **Any candidate pattern (Syntactic / Lexically Matched)** | — | **20/34 (58.8%, 95% CI [42.2--73.6%])** | **20/34 (58.8%, 95% CI [42.2--73.6%])** |

$^*$Leave-one-out sensitivity: excluding `nxctf/nxctf` (142/143 unrevoked), remaining repositories have **157/251 (62.5%)** unrevoked `SECURITY DEFINER` functions.
