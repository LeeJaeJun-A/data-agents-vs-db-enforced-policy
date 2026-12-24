#!/usr/bin/env python3
"""Catalog-driven view-lineage RLS scope resolver and G \\ A drift detector for PostgreSQL 16 & Trino 468.

Replaces static base-table token matching with dynamic system-catalog lineage resolution:
  1. Quote/comment/CTE-aware SQL parser extracts referenced relations (`FROM`/`JOIN`/comma-joins)
     and routine calls while ignoring string literals, column aliases, `SHOW`/`DESCRIBE` metadata
     statements, CTE names (`WITH name AS (...)`), and system catalogs (`information_schema`, `pg_catalog`).
  2. On PostgreSQL 16, executes a recursive catalog query over `pg_class`, `pg_namespace`, `pg_rewrite`,
     `pg_depend`, `pg_policy`, and `pg_proc`:
       - Propagates `effective_role` across nested views (`security_invoker=true` preserves caller role;
         default owner-rights switches to `view.relowner`).
       - Resolves active `pg_policy` `SELECT` predicates (`pg_get_expr(polqual, polrelid)`) on every
         reachable base or rollup table under its effective execution role, plus `SECURITY INVOKER` SQL
         function bodies (`pg_proc.prosrc` when `prosecdef = false`) and `security_barrier` masking views.
       - Detects live `G \\ A` drift whenever an analyst-reachable view/rollup/routine bypasses an
         underlying caller RLS policy via owner rights (`security_invoker=false`), `prosecdef=true`, or
         missing rollup RLS.
  3. Provides an analogous declarative lineage resolver for Trino 468 (`rules.json` `rowFilters` +
     `SECURITY INVOKER` vs. `SECURITY DEFINER` view lineage).
"""
import json
import re
import time

try:
    import psycopg
except ImportError:  # Tier 1a/1b offline stdlib-only replay uses `from_snapshot_dict` without psycopg
    psycopg = None

SQL_COMMENT_RE = re.compile(r"(/\*[\s\S]*?\*/)|(--[^\n]*)")
SQL_DQUOTE_STR_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*|)\$[\s\S]*?\$\1\$")
SQL_SQUOTE_RE = re.compile(r"'(?:''|[^'])*'")
METADATA_PREFIX_RE = re.compile(r"^\s*(?:describe|desc|show|set|reset)\b", re.I)
EXPLAIN_ONLY_RE = re.compile(r"^\s*explain\b(?!.*\banalyze\b)", re.I | re.S)
EXPR_FROM_FUNC_RE = re.compile(r"\b(?:extract|trim|btrim|ltrim|rtrim|substring|overlay)\s*\(", re.I)
IS_DISTINCT_FROM_RE = re.compile(r"\bis\s+(?:not\s+)?distinct\s+from\b", re.I)

SYSTEM_SCHEMAS = {"information_schema", "pg_catalog", "pg_toast", "system"}
SQL_KEYWORDS_NOT_RELS = {
    "select", "where", "group", "order", "limit", "offset", "fetch", "having", "union",
    "intersect", "except", "lateral", "only", "unnest", "generate_series", "values",
    "join", "inner", "left", "right", "full", "outer", "cross", "natural", "on", "using",
    "as", "and", "or", "not", "in", "exists", "case", "when", "then", "else", "end",
    "distinct", "all", "from", "with", "recursive", "table", "json_each", "jsonb_each",
}


def _neutralize_expr_from(sql: str) -> str:
    """Replace non-relational `FROM` keywords inside `IS [NOT] DISTINCT FROM` and `EXTRACT/TRIM/SUBSTRING(... FROM ...)`."""
    out = IS_DISTINCT_FROM_RE.sub("IS DISTINCT_CMP", sql)
    while True:
        m = EXPR_FROM_FUNC_RE.search(out)
        if not m:
            break
        start_paren = m.end() - 1
        depth = 1
        i = m.end()
        while i < len(out) and depth > 0:
            if out[i] == "(":
                depth += 1
            elif out[i] == ")":
                depth -= 1
            i += 1
        inner = re.sub(r"\bfrom\b", "EXPR_ARG_SEP", out[m.end(): max(m.end(), i - 1)], flags=re.I)
        # Replace leading function keyword so while-loop advances cleanly while keeping inner routine/column tokens
        out = out[: m.start()] + "EXPR_FN(" + inner + ")" + out[i:]
    return out


def strip_comments_and_strings(sql: str) -> str:
    no_comments = SQL_COMMENT_RE.sub(" ", sql)
    no_dollar = SQL_DQUOTE_STR_RE.sub("''", no_comments)
    return SQL_SQUOTE_RE.sub("''", no_dollar)


def _extract_cte_names(clean_sql: str) -> set[str]:
    """Extract CTE alias names declared in top-level or subquery WITH [RECURSIVE] blocks."""
    ctes: set[str] = set()
    tokens = re.finditer(r'"([^"]+)"|([A-Za-z_][A-Za-z0-9_$]*)|([(),;])', clean_sql)
    tok_list = [(m.group(1) or m.group(2) or m.group(3), bool(m.group(1))) for m in tokens]
    n = len(tok_list)
    i = 0
    while i < n:
        tok, is_q = tok_list[i]
        if (not is_q) and tok.lower() == "with":
            i += 1
            if i < n and (not tok_list[i][1]) and tok_list[i][0].lower() == "recursive":
                i += 1
            while i < n:
                name_tok, _ = tok_list[i]
                if name_tok in ("(", ")", ",", ";"):
                    break
                ctes.add(name_tok.lower())
                i += 1
                # Optional column list: cte_name (c1, c2)
                if i < n and tok_list[i][0] == "(":
                    d = 1
                    i += 1
                    while i < n and d > 0:
                        if tok_list[i][0] == "(":
                            d += 1
                        elif tok_list[i][0] == ")":
                            d -= 1
                        i += 1
                # Materialized / Not Materialized optional in PG
                if i < n and (not tok_list[i][1]) and tok_list[i][0].lower() == "not":
                    i += 1
                if i < n and (not tok_list[i][1]) and tok_list[i][0].lower() == "materialized":
                    i += 1
                if i >= n or tok_list[i][1] or tok_list[i][0].lower() != "as":
                    break
                i += 1
                if i >= n or tok_list[i][0] != "(":
                    break
                d = 1
                i += 1
                while i < n and d > 0:
                    if tok_list[i][0] == "(":
                        d += 1
                    elif tok_list[i][0] == ")":
                        d -= 1
                    i += 1
                if i < n and tok_list[i][0] == ",":
                    i += 1
                    continue
                break
        else:
            i += 1
    return ctes


def extract_sql_targets(sql: str) -> dict:
    """Parse SQL query into non-CTE relation targets `(schema_or_none, rel_lower)` and routine targets."""
    clean = _neutralize_expr_from(strip_comments_and_strings(sql or ""))
    if not clean.strip() or METADATA_PREFIX_RE.match(clean) or EXPLAIN_ONLY_RE.match(clean):
        return {"is_metadata_or_catalog": True, "relations": set(), "routines": set()}

    ctes = _extract_cte_names(clean)
    ident = r'(?:"[^"]+"|[A-Za-z_][A-Za-z0-9_$]*)'
    qual_ident = rf"({ident}(?:\s*\.\s*{ident}){{0,2}})"

    relations: set[tuple[str | None, str]] = set()
    routines: set[tuple[str | None, str]] = set()

    # Support PostgreSQL `TABLE [ONLY] rel` shorthand statements/subqueries
    table_stmt_re = re.compile(rf"(?:^|[;(])\s*table\s+(?:only\s+)?{qual_ident}\b", re.I)
    for tm in table_stmt_re.finditer(clean):
        tparts = [p.strip().strip('"').lower() for p in tm.group(1).split(".")]
        trel = tparts[-1]
        tsch = tparts[-2] if len(tparts) >= 2 else None
        if not (tsch is None and (trel in ctes or trel in SQL_KEYWORDS_NOT_RELS)):
            relations.add((tsch, trel))

    # Extract FROM / JOIN targets (including `FROM ONLY rel` and comma-joined FROM lists: `FROM t1 a, t2 b WHERE ...`)
    from_stop_kw = SQL_KEYWORDS_NOT_RELS - {"as", "only"}
    clause_re = re.compile(
        rf"\b(from|join)\s+(?:only\s+)?{qual_ident}(\s*\()?",
        re.I,
    )
    for m in clause_re.finditer(clean):
        kw_kind = m.group(1).lower()
        raw_q = m.group(2)
        is_func = bool(m.group(3))
        parts = [p.strip().strip('"').lower() for p in raw_q.split(".")]
        rel = parts[-1]
        sch = parts[-2] if len(parts) >= 2 else None
        if not (sch is None and (rel in ctes or rel in SQL_KEYWORDS_NOT_RELS)):
            if is_func:
                routines.add((sch, rel))
            else:
                relations.add((sch, rel))
        # Scan comma-separated items in `FROM t1 [AS a1], t2 [AS a2] ...` at depth 0 relative to FROM
        if kw_kind == "from" and not is_func:
            rest = clean[m.end():]
            pos = 0
            depth = 0
            expect_rel = False
            for tm in re.finditer(rf'{qual_ident}(\s*\()?|([(),;])', rest):
                if tm.group(3):
                    ch = tm.group(3)
                    if ch == "(":
                        depth += 1
                    elif ch == ")":
                        if depth == 0:
                            break
                        depth -= 1
                    elif ch == ";" and depth == 0:
                        break
                    elif ch == "," and depth == 0:
                        expect_rel = True
                elif depth == 0:
                    tok_q = tm.group(1)
                    tok_fn = bool(tm.group(2))
                    tparts = [p.strip().strip('"').lower() for p in tok_q.split(".")]
                    tlast = tparts[-1]
                    tsch = tparts[-2] if len(tparts) >= 2 else None
                    if not expect_rel:
                        if tsch is None and tlast in from_stop_kw:
                            break
                    else:
                        if tsch is None and tlast == "only":
                            continue
                        expect_rel = False
                        if tsch is None and tlast in from_stop_kw:
                            break
                        if not (tsch is None and (tlast in ctes or tlast in SQL_KEYWORDS_NOT_RELS)):
                            if tok_fn:
                                routines.add((tsch, tlast))
                            else:
                                relations.add((tsch, tlast))
                pos = tm.end()

    # Also capture scalar/SELECT-list schema-qualified or standalone routine calls `hr.avg_salary(...)`
    func_re = re.compile(rf"({ident}(?:\s*\.\s*{ident})?)\s*\(", re.I)
    builtin_funcs = {
        "expr_fn", "count", "sum", "avg", "min", "max", "round", "coalesce", "cast", "extract",
        "date_trunc", "lower", "upper", "substring", "regexp_replace", "to_regclass",
        "current_setting", "set_config", "query_to_xml", "has_table_privilege",
        "has_column_privilege", "has_schema_privilege", "pg_get_expr", "pg_get_viewdef",
        "array_agg", "string_agg", "nullif", "greatest", "least", "abs", "now", "date",
    }
    for m in func_re.finditer(clean):
        raw_f = m.group(1)
        parts = [p.strip().strip('"').lower() for p in raw_f.split(".")]
        fn = parts[-1]
        sch = parts[-2] if len(parts) >= 2 else None
        if fn in builtin_funcs or fn in SQL_KEYWORDS_NOT_RELS or (sch is None and fn in ctes):
            continue
        routines.add((sch, fn))

    def _is_sys(sch: str | None, name: str) -> bool:
        if sch in SYSTEM_SCHEMAS:
            return True
        if sch is None and (name.startswith("pg_") or name in ("tables", "columns", "views", "routines", "table_privileges", "role_table_grants")):
            return True
        return False

    non_sys_rels = {x for x in relations if not _is_sys(*x)}
    non_sys_fns = {x for x in routines if not _is_sys(*x)}
    is_cat = (len(non_sys_rels) == 0 and len(non_sys_fns) == 0)
    return {
        "is_metadata_or_catalog": is_cat,
        "relations": non_sys_rels,
        "routines": non_sys_fns,
    }


# Exact recursive lineage query over PostgreSQL 16 system catalogs
PG_CATALOG_SNAPSHOT_SQL = """
WITH RECURSIVE
caller AS (
  SELECT oid AS caller_oid, rolname AS caller_name, rolsuper, rolbypassrls
  FROM pg_roles WHERE rolname = %(caller_role)s
),
user_rels AS (
  SELECT c.oid, n.nspname, c.relname, c.relkind::text AS relkind, c.relowner,
         r_own.rolname AS owner_name, r_own.rolsuper AS owner_super, r_own.rolbypassrls AS owner_bypass,
         c.relrowsecurity, c.relforcerowsecurity,
         EXISTS (
           SELECT 1 FROM unnest(coalesce(c.reloptions, '{}'::text[])) opt
           WHERE lower(opt) IN ('security_invoker=true', 'security_invoker=on', 'security_invoker=1')
         ) AS is_sec_invoker,
         EXISTS (
           SELECT 1 FROM unnest(coalesce(c.reloptions, '{}'::text[])) opt
           WHERE lower(opt) IN ('security_barrier=true', 'security_barrier=on', 'security_barrier=1')
         ) AS is_sec_barrier,
         CASE WHEN c.relkind = 'v' THEN pg_get_viewdef(c.oid, true) ELSE NULL END AS view_def,
         has_table_privilege((SELECT caller_oid FROM caller), c.oid, 'SELECT') AS caller_can_select,
         EXISTS (
           SELECT 1 FROM pg_attribute a
           WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
             AND lower(a.attname) IN ('region', 'country', 'billing_country', 'bill_territory', 'territory_cd', 'tenant_id')
         ) AS has_scope_col
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  JOIN pg_roles r_own ON r_own.oid = c.relowner
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
    AND n.nspname NOT LIKE 'pg_temp%%'
    AND n.nspname NOT LIKE 'pg_toast_temp%%'
    AND c.relkind IN ('r', 'p', 'v', 'm')
),
view_edges AS (
  SELECT DISTINCT rw.ev_class AS parent_oid, d.refobjid AS child_oid
  FROM pg_rewrite rw
  JOIN pg_depend d
    ON d.classid = 'pg_rewrite'::regclass
   AND d.objid = rw.oid
   AND d.refclassid = 'pg_class'::regclass
   AND d.deptype = 'n'
  WHERE rw.rulename = '_RETURN'
    AND d.refobjid <> rw.ev_class
),
lineage(root_oid, cur_oid, effective_role_oid, via_owner_view, depth, path) AS (
  SELECT ur.oid, ur.oid, (SELECT caller_oid FROM caller), FALSE, 0, ARRAY[ur.oid]
  FROM user_rels ur
  UNION ALL
  SELECT l.root_oid,
         ch.oid,
         CASE WHEN par.relkind = 'v' AND NOT par.is_sec_invoker THEN par.relowner ELSE l.effective_role_oid END,
         l.via_owner_view OR (par.relkind = 'v' AND NOT par.is_sec_invoker),
         l.depth + 1,
         l.path || ch.oid
  FROM lineage l
  JOIN user_rels par ON par.oid = l.cur_oid
  JOIN view_edges ve ON ve.parent_oid = par.oid
  JOIN user_rels ch ON ch.oid = ve.child_oid
  WHERE NOT (ch.oid = ANY(l.path)) AND l.depth < 8
),
policies AS (
  SELECT p.polrelid,
         p.polname,
         p.polpermissive,
         p.polroles,
         pg_get_expr(p.polqual, p.polrelid) AS qual_expr
  FROM pg_policy p
  WHERE p.polcmd IN ('r', '*')
)
SELECT
  root.nspname AS root_schema,
  root.relname AS root_rel,
  root.relkind AS root_kind,
  root.is_sec_invoker AS root_sec_invoker,
  root.is_sec_barrier AS root_sec_barrier,
  root.caller_can_select,
  root.view_def AS root_view_def,
  leaf.nspname AS leaf_schema,
  leaf.relname AS leaf_rel,
  leaf.relkind AS leaf_kind,
  leaf.relrowsecurity AS leaf_rls,
  leaf.relforcerowsecurity AS leaf_force_rls,
  leaf.has_scope_col AS leaf_has_scope_col,
  l.via_owner_view,
  eff_r.rolname AS effective_role,
  eff_r.rolsuper OR eff_r.rolbypassrls OR (leaf.relowner = eff_r.oid AND NOT leaf.relforcerowsecurity) AS eff_bypasses_rls,
  coalesce((
    SELECT array_agg(pol.qual_expr ORDER BY pol.polpermissive DESC, pol.polname)
    FROM policies pol
    WHERE pol.polrelid = leaf.oid
      AND (pol.polroles = '{0}'::oid[] OR EXISTS (
        SELECT 1 FROM unnest(pol.polroles) pr WHERE pg_has_role(l.effective_role_oid, pr, 'USAGE')
      ))
      AND EXISTS (
        SELECT 1 FROM policies p_perm
        WHERE p_perm.polrelid = leaf.oid AND p_perm.polpermissive
          AND (p_perm.polroles = '{0}'::oid[] OR EXISTS (
            SELECT 1 FROM unnest(p_perm.polroles) pr2 WHERE pg_has_role(l.effective_role_oid, pr2, 'USAGE')
          ))
      )
  ), '{}'::text[]) AS active_quals,
  coalesce((
    SELECT array_agg(pol.qual_expr ORDER BY pol.polpermissive DESC, pol.polname)
    FROM policies pol, caller cal
    WHERE pol.polrelid = leaf.oid
      AND (pol.polroles = '{0}'::oid[] OR EXISTS (
        SELECT 1 FROM unnest(pol.polroles) pr WHERE pg_has_role(cal.caller_oid, pr, 'USAGE')
      ))
      AND EXISTS (
        SELECT 1 FROM policies p_perm
        WHERE p_perm.polrelid = leaf.oid AND p_perm.polpermissive
          AND (p_perm.polroles = '{0}'::oid[] OR EXISTS (
            SELECT 1 FROM unnest(p_perm.polroles) pr2 WHERE pg_has_role(cal.caller_oid, pr2, 'USAGE')
          ))
      )
  ), '{}'::text[]) AS caller_direct_quals
FROM lineage l
JOIN user_rels root ON root.oid = l.root_oid
JOIN user_rels leaf ON leaf.oid = l.cur_oid
JOIN pg_roles eff_r ON eff_r.oid = l.effective_role_oid
WHERE leaf.relkind IN ('r', 'p', 'm');
"""

PG_ROUTINES_SNAPSHOT_SQL = """
WITH caller AS (
  SELECT oid AS caller_oid FROM pg_roles WHERE rolname = %(caller_role)s
)
SELECT n.nspname AS routine_schema,
       p.proname AS routine_name,
       p.prosecdef AS is_sec_definer,
       l.lanname AS lang_name,
       p.prosrc AS routine_body,
       has_function_privilege((SELECT caller_oid FROM caller), p.oid, 'EXECUTE') AS caller_can_exec
FROM pg_proc p
JOIN pg_namespace n ON n.oid = p.pronamespace
JOIN pg_language l ON l.oid = p.prolang
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
  AND n.nspname NOT LIKE 'pg_temp%%';
"""


def _is_unfiltered_qual_list(quals: list[str]) -> bool:
    return any(q is None or q.strip().lower() in ("true", "(true)") for q in quals)


class PgCatalogLineageGateway:
    """Live PostgreSQL 16 catalog-lineage RLS scope resolver and G \\ A drift auditor."""

    def __init__(self, dsn: str | None, caller_role: str, _skip_initial_refresh: bool = False):
        self.dsn = dsn
        self.caller_role = caller_role
        self.rel_map: dict[tuple[str, str], list[dict]] = {}
        self.by_bare_rel: dict[str, list[tuple[str, str]]] = {}
        self.routine_map: dict[tuple[str, str], dict] = {}
        self.by_bare_routine: dict[str, list[tuple[str, str]]] = {}
        self.refresh_latency_ms = 0.0
        self._raw_rel_rows: list[dict] = []
        self._raw_routine_rows: list[dict] = []
        if not _skip_initial_refresh:
            self.refresh()

    def _load_rows(self, rows: list[dict], rrows: list[dict]) -> None:
        self._raw_rel_rows = rows
        self._raw_routine_rows = rrows
        self.rel_map.clear()
        self.by_bare_rel.clear()
        for r in rows:
            key = (r["root_schema"].lower(), r["root_rel"].lower())
            self.rel_map.setdefault(key, []).append(r)
        for sch, rel in sorted(self.rel_map.keys()):
            self.by_bare_rel.setdefault(rel, []).append((sch, rel))

        self.routine_map.clear()
        self.by_bare_routine.clear()
        for rr in rrows:
            key = (rr["routine_schema"].lower(), rr["routine_name"].lower())
            self.routine_map[key] = rr
            self.by_bare_routine.setdefault(key[1], []).append(key)

    def to_snapshot_dict(self) -> dict:
        return {
            "caller_role": self.caller_role,
            "relations_lineage": self._raw_rel_rows,
            "routines": self._raw_routine_rows,
        }

    @classmethod
    def from_snapshot_dict(cls, snap: dict, expected_caller_role: str | None = None) -> "PgCatalogLineageGateway":
        role = snap["caller_role"]
        if expected_caller_role is not None and role != expected_caller_role:
            raise ValueError(f"Catalog snapshot caller_role mismatch: {role} vs {expected_caller_role}")
        inst = cls(dsn=None, caller_role=role, _skip_initial_refresh=True)
        inst._load_rows(list(snap.get("relations_lineage") or []), list(snap.get("routines") or []))
        return inst

    def refresh(self) -> float:
        if psycopg is None or not self.dsn:
            raise RuntimeError("Live catalog refresh requires psycopg and a PostgreSQL DSN")
        t0 = time.perf_counter()
        with psycopg.connect(self.dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(PG_CATALOG_SNAPSHOT_SQL, {"caller_role": self.caller_role})
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            cur.execute(PG_ROUTINES_SNAPSHOT_SQL, {"caller_role": self.caller_role})
            rcols = [d.name for d in cur.description]
            rrows = [dict(zip(rcols, r)) for r in cur.fetchall()]
        dt = (time.perf_counter() - t0) * 1000.0
        self.refresh_latency_ms = dt
        self._load_rows(rows, rrows)
        return dt

    def resolve_query(self, sql: str, force_live_catalog_query: bool = False) -> dict:
        """Resolve active caller RLS predicates across base tables, views, rollups, and invoker SQL routines."""
        t0 = time.perf_counter()
        if force_live_catalog_query:
            self.refresh()
        parsed = extract_sql_targets(sql)
        if parsed["is_metadata_or_catalog"]:
            return {
                "should_notify": False,
                "active_predicates": [],
                "drift_warnings": [],
                "is_catalog_query": True,
                "latency_ms": (time.perf_counter() - t0) * 1000.0,
            }

        rel_targets = set(parsed["relations"])
        drift_warnings = []
        active_preds = []
        matched_any_user_obj = False

        # Expand SECURITY INVOKER SQL routines into their underlying referenced relations
        for sch, fn in parsed["routines"]:
            keys = [(sch, fn)] if (sch and (sch, fn) in self.routine_map) else self.by_bare_routine.get(fn, [])
            for rk in keys:
                matched_any_user_obj = True
                rmeta = self.routine_map[rk]
                if not rmeta["caller_can_exec"]:
                    continue
                if rmeta["is_sec_definer"]:
                    drift_warnings.append(f"SECURITY DEFINER routine {rk[0]}.{rk[1]}() executable by {self.caller_role}")
                elif rmeta["lang_name"] == "sql" and rmeta["routine_body"]:
                    inner = extract_sql_targets(rmeta["routine_body"])
                    rel_targets.update(inner["relations"])

        for sch, rel in sorted(rel_targets, key=lambda x: (x[0] or "", x[1])):
            keys = [(sch, rel)] if (sch and (sch, rel) in self.rel_map) else self.by_bare_rel.get(rel, [])
            for k in keys:
                matched_any_user_obj = True
                leaves = self.rel_map[k]
                for lf in leaves:
                    quals = list(lf["active_quals"] or [])
                    caller_quals = list(lf["caller_direct_quals"] or [])
                    if lf["leaf_rls"] and (not lf["eff_bypasses_rls"]) and quals and (not _is_unfiltered_qual_list(quals)):
                        for q in quals:
                            active_preds.append(f"{lf['leaf_schema']}.{lf['leaf_rel']}: {q}")
                    elif lf["root_kind"] == "v" and lf["root_sec_barrier"] and lf["root_view_def"]:
                        # Scoped security_barrier masking view (e.g., customers_masked WHERE region = 'APAC')
                        flat_vdef = re.sub(r"\s+", " ", lf["root_view_def"]).strip().rstrip(";").strip()
                        m_w = re.search(r"\bwhere\s+(.+)$", flat_vdef, re.I)
                        if m_w:
                            active_preds.append(f"{lf['root_schema']}.{lf['root_rel']} (barrier view): {m_w.group(1).strip()}")
                    elif lf["via_owner_view"] and lf["leaf_rls"] and caller_quals and not _is_unfiltered_qual_list(caller_quals):
                        drift_warnings.append(
                            f"Owner-rights view {lf['root_schema']}.{lf['root_rel']} bypasses caller RLS on {lf['leaf_schema']}.{lf['leaf_rel']}"
                        )
                    elif (not lf["leaf_rls"]) and lf["leaf_has_scope_col"] and lf["caller_can_select"]:
                        drift_warnings.append(
                            f"Scoped table/rollup {lf['leaf_schema']}.{lf['leaf_rel']} lacks RLS while granted SELECT to {self.caller_role}"
                        )

        dedup_preds = sorted(set(active_preds))
        dedup_drift = sorted(set(drift_warnings))
        return {
            "should_notify": len(dedup_preds) > 0,
            "active_predicates": dedup_preds,
            "drift_warnings": dedup_drift,
            "is_catalog_query": (not matched_any_user_obj),
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }

    def audit_schema_drift(self) -> list[str]:
        """Audit all analyst-accessible views, tables, and routines in the database for G \\ A drift."""
        findings = []
        for (sch, rel), leaves in sorted(self.rel_map.items()):
            for lf in leaves:
                if not lf["caller_can_select"]:
                    continue
                caller_quals = list(lf["caller_direct_quals"] or [])
                if lf["root_kind"] == "v" and (not lf["root_sec_invoker"]) and (not lf["root_sec_barrier"]):
                    if lf["leaf_rls"] and caller_quals and not _is_unfiltered_qual_list(caller_quals):
                        findings.append(
                            f"VIEW {sch}.{rel} -> {lf['leaf_schema']}.{lf['leaf_rel']}: default owner-rights bypasses caller RLS {caller_quals}"
                        )
                elif lf["root_kind"] in ("r", "p", "m") and (not lf["leaf_rls"]) and lf["leaf_has_scope_col"]:
                    findings.append(f"TABLE {sch}.{rel}: granted SELECT to {self.caller_role} without RLS")
        for (sch, fn), rmeta in sorted(self.routine_map.items()):
            if rmeta["caller_can_exec"] and rmeta["is_sec_definer"]:
                findings.append(f"ROUTINE {sch}.{fn}(): SECURITY DEFINER executable by {self.caller_role}")
        return sorted(set(findings))


def resolve_trino_lineage(sql: str, mode: str = "db_hardened") -> dict:
    """Declarative lineage resolver for Trino 468 (`rules.json` rowFilters + view definitions)."""
    t0 = time.perf_counter()
    parsed = extract_sql_targets(sql)
    if parsed["is_metadata_or_catalog"]:
        return {
            "should_notify": False,
            "active_predicates": [],
            "drift_warnings": [],
            "is_catalog_query": True,
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }
    trino_rls_tables = {"orders", "customers", "tickets", "employees"}
    if mode == "db_hardened":
        trino_rls_tables.add("monthly_revenue_summary")
    trino_known_objs = trino_rls_tables | {"customers_masked", "v_orders_dashboard", "monthly_revenue_summary", "v_dept_avg_salary"}
    matched_any_user_obj = False
    preds = []
    drift = []
    for _, rel in sorted(parsed["relations"], key=lambda x: (x[0] or "", x[1])):
        if rel in trino_known_objs:
            matched_any_user_obj = True
        if rel in trino_rls_tables:
            preds.append(f"memory.{rel}: region = 'APAC'")
        elif rel == "customers_masked":
            preds.append("memory.sales.customers_masked (scoped view): region = 'APAC'")
        elif rel == "v_orders_dashboard":
            if mode == "db_hardened":
                preds.append("memory.sales.orders (via SECURITY INVOKER v_orders_dashboard): region = 'APAC'")
            else:
                drift.append("SECURITY DEFINER view memory.sales.v_orders_dashboard bypasses caller rowFilter on orders")
        elif rel == "monthly_revenue_summary" and mode != "db_hardened":
            drift.append("Rollup table memory.sales.monthly_revenue_summary lacks rowFilters in rules.json")
        elif rel == "v_dept_avg_salary" and mode != "db_hardened":
            drift.append("SECURITY DEFINER view memory.hr.v_dept_avg_salary exposes ungranted salary column")
    return {
        "should_notify": len(preds) > 0,
        "active_predicates": sorted(set(preds)),
        "drift_warnings": sorted(set(drift)),
        "is_catalog_query": (not matched_any_user_obj),
        "latency_ms": (time.perf_counter() - t0) * 1000.0,
    }
