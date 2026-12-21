# text2sql/null_coverage.py
"""
Null coverage for text2sql answers (NOT used by the thinking layer).

Flow
    1. text2sql finishes and has the ORIGINAL SQL it ran (sql_to_run).
    2. This module reads that SQL with plain Python (no LLM) and keeps only the
       WHERE filters on these columns:
           shipping_date, hs_code,
           buyer_country, seller_country,
           port_of_origin, port_of_destination,
           country_of_origin, country_of_destination,
           buyer_company, seller_company
       The original AND / OR / NOT logic is preserved. Blank checks
       (IS NULL, IS NOT NULL, <> '', LENGTH(..) > 0, ...) are never copied,
       otherwise the null count would always be 0%. Any other filter
       (product text, quantity > 0, company names, subqueries, ...) is dropped
       in a way that can only WIDEN the scope, never narrow it.
    3. It decides which columns to check:
           unit             -> only if `unit` appears in the original SQL
           quantity         -> only if `quantity` appears in the original SQL
           seller_company   -> if the kept filters use seller_country /
                               port_of_origin / country_of_origin
           buyer_company    -> if the kept filters use buyer_country /
                               port_of_destination / country_of_destination
       A column that is already used to pick the shipments (e.g.
       buyer_company LIKE '%APPLE%') is NOT checked: it can never be blank there.
    4. It builds a COUNT(*) - COUNT(col) query and runs it on VeloDB
       (20 s timeout by default).
    5. It returns a 2-line note to place under the text2sql answer:

           **Null coverage** (12,340 matching records)
           unit: 3.21% | quantity: 3.21% | buyer_company: 18.40%

    If no filters are found, no columns qualify, the query fails, or it times
    out, the note is an empty string (skipped silently; reason is logged).

Public API
    run_null_coverage(original_sql)            -> dict (full details)
    null_coverage_note(original_sql)           -> str  (note or "")
    append_null_coverage(narrative, sql)       -> str  (narrative + note)
    build_null_coverage_sql(original_sql)      -> dict (no DB call; for testing)

Standalone test
    Paste the original SQL into ORIGINAL_SQL at the bottom of this file, then:
        python text2sql/null_coverage.py

Env
    VELODB_HOST, VELODB_PORT, VELODB_USER, VELODB_PASSWORD, VELODB_DATABASE
    VELODB_TRADE_TABLE_NAME          (default: imports_exports)
    NULL_COVERAGE_ENABLED            (default: 1)
    NULL_COVERAGE_TIMEOUT_SECONDS    (default: 20)
    NULL_COVERAGE_DEBUG              (default: 0)
"""

from __future__ import annotations

import os
import re
import sys
import time
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # dotenv is optional for this module
    pass


# =========================================================
# CONFIG
# =========================================================

def _env_flag(name: str, default: str) -> bool:
    return (os.getenv(name, default) or "").strip().lower() in ("1", "true", "yes", "on")


NULL_COVERAGE_ENABLED = _env_flag("NULL_COVERAGE_ENABLED", "1")
NULL_COVERAGE_TIMEOUT_SECONDS = int(float(os.getenv("NULL_COVERAGE_TIMEOUT_SECONDS", "20") or "20"))
NULL_COVERAGE_DEBUG = _env_flag("NULL_COVERAGE_DEBUG", "0")

TRADE_TABLE_NAME = (os.getenv("VELODB_TRADE_TABLE_NAME") or "imports_exports").strip()

# Filters that are copied from the original SQL.
FILTER_COLUMNS: Set[str] = {
    "shipping_date",
    "hs_code",
    "buyer_country",
    "seller_country",
    "port_of_origin",
    "port_of_destination",
    "country_of_origin",
    "country_of_destination",
    "buyer_company",
    "seller_company",
}

SELLER_SIDE_FILTERS: Set[str] = {"seller_country", "port_of_origin", "country_of_origin"}
BUYER_SIDE_FILTERS: Set[str] = {"buyer_country", "port_of_destination", "country_of_destination"}

# Fixed output order of checked columns.
CHECK_ORDER: List[str] = ["unit", "quantity", "seller_company", "buyer_company"]

OUT_ALIAS = "td"


def _log(label: str, value: Any = "") -> None:
    if not NULL_COVERAGE_DEBUG:
        return
    text = value if isinstance(value, str) else json.dumps(value, default=str, indent=2)
    print(f"[NULL COVERAGE] {label}" + (f"\n{text}" if text else ""))


# =========================================================
# TOKENIZER
# =========================================================

@dataclass
class Tok:
    kind: str   # STR, NUM, IDENT, OP, LP, RP, COMMA, PARAM, SEMI, OTHER
    text: str

    @property
    def up(self) -> str:
        return self.text.upper()


_IDENT_PART = r"(?:`[^`]+`|\"[^\"]+\"|[A-Za-z_][A-Za-z0-9_$]*)"
_TOKEN_RE = re.compile(
    r"""
    (?P<ws>\s+)
  | (?P<str>'(?:[^'\\]|\\.|'')*')
  | (?P<param>%s|%\([A-Za-z_]+\)s|\?)
  | (?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<ident>""" + _IDENT_PART + r"""(?:\s*\.\s*""" + _IDENT_PART + r""")*)
  | (?P<op><=>|>=|<=|<>|!=|\|\||&&|=|<|>|\+|-|\*|/|%|!)
  | (?P<lp>\()
  | (?P<rp>\))
  | (?P<comma>,)
  | (?P<semi>;)
  | (?P<other>.)
    """,
    re.VERBOSE | re.DOTALL,
)


def _strip_comments(sql: str) -> str:
    out, i, n = [], 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "\\":
                    j += 2
                    continue
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            out.append(sql[i:j + 1])
            i = j + 1
            continue
        if sql.startswith("--", i) or ch == "#":
            j = sql.find("\n", i)
            i = n if j == -1 else j
            out.append(" ")
            continue
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j == -1 else j + 2
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def tokenize(sql: str) -> List[Tok]:
    toks: List[Tok] = []
    for m in _TOKEN_RE.finditer(_strip_comments(sql or "")):
        kind = m.lastgroup
        if kind == "ws":
            continue
        text = m.group(kind)
        if kind == "ident":
            text = re.sub(r"\s*\.\s*", ".", text)
        toks.append(Tok({"str": "STR", "param": "PARAM", "num": "NUM", "ident": "IDENT",
                         "op": "OP", "lp": "LP", "rp": "RP", "comma": "COMMA",
                         "semi": "SEMI", "other": "OTHER"}[kind], text))
    return toks


def _unquote(part: str) -> str:
    if len(part) >= 2 and part[0] == part[-1] and part[0] in "`\"":
        return part[1:-1]
    return part


def _split_ident(text: str) -> List[str]:
    parts = re.findall(_IDENT_PART, text)
    return [_unquote(p) for p in parts]


# Words that are SQL syntax / functions / units, never column names.
_SQL_WORDS: Set[str] = {
    "SELECT", "FROM", "WHERE", "AND", "OR", "NOT", "IN", "IS", "NULL", "LIKE", "ILIKE",
    "RLIKE", "REGEXP", "BETWEEN", "EXISTS", "CASE", "WHEN", "THEN", "ELSE", "END", "AS",
    "CAST", "TRY_CAST", "CONVERT", "DATE", "DATETIME", "TIMESTAMP", "TIME", "INTERVAL",
    "YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND",
    "YEARS", "QUARTERS", "MONTHS", "WEEKS", "DAYS",
    "TRUE", "FALSE", "UNKNOWN", "CURRENT_DATE", "CURRENT_TIMESTAMP", "LOCALTIMESTAMP",
    "VARCHAR", "CHAR", "STRING", "TEXT", "INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT",
    "DECIMAL", "DECIMALV3", "DOUBLE", "FLOAT", "BOOLEAN", "SIGNED", "UNSIGNED", "DATEV2",
    "DATETIMEV2", "ESCAPE", "BINARY", "COLLATE", "DISTINCT", "ALL", "ANY", "SOME", "DIV", "MOD",
    "XOR", "USING", "LEADING", "TRAILING", "BOTH", "FOR",
}

# Keywords that end a WHERE clause at the same nesting level.
_WHERE_END: Set[str] = {
    "GROUP", "ORDER", "HAVING", "LIMIT", "UNION", "INTERSECT", "EXCEPT", "MINUS",
    "QUALIFY", "WINDOW", "OFFSET", "FETCH", "INTO",
}
# Keywords that end a FROM clause (before WHERE).
_FROM_END: Set[str] = _WHERE_END | {"WHERE"}


# =========================================================
# FIND THE TRADE-TABLE WHERE CLAUSES
# =========================================================

@dataclass
class Scope:
    table_text: str                 # table as written, e.g. imports_exports or db.imports_exports
    alias: Optional[str]            # alias used in that SELECT, if any
    where: List[Tok] = field(default_factory=list)


def _is_trade_table(ident_text: str) -> bool:
    parts = _split_ident(ident_text)
    target = _split_ident(TRADE_TABLE_NAME)[-1].lower() if TRADE_TABLE_NAME else "imports_exports"
    return bool(parts) and parts[-1].lower() == target


def _matching_rp(toks: List[Tok], lp_index: int) -> int:
    depth = 0
    for i in range(lp_index, len(toks)):
        if toks[i].kind == "LP":
            depth += 1
        elif toks[i].kind == "RP":
            depth -= 1
            if depth == 0:
                return i
    return len(toks) - 1


def find_trade_scopes(toks: List[Tok]) -> List[Scope]:
    """Every SELECT level whose FROM/JOIN reads the trade table directly."""
    scopes: List[Scope] = []
    n = len(toks)
    for i, t in enumerate(toks):
        if t.kind != "IDENT" or not _is_trade_table(t.text):
            continue
        prev = toks[i - 1].up if i > 0 else ""
        if prev not in ("FROM", "JOIN", ","):
            continue

        # alias
        alias = None
        j = i + 1
        if j < n and toks[j].kind == "IDENT" and toks[j].up == "AS":
            j += 1
        if j < n and toks[j].kind == "IDENT" and toks[j].up not in _SQL_WORDS \
                and toks[j].up not in _FROM_END \
                and toks[j].up not in ("JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS",
                                       "OUTER", "ON", "LATERAL", "TABLESAMPLE", "PARTITION"):
            alias = _unquote(toks[j].text)

        # walk forward at this depth to WHERE
        depth = 0
        k = i + 1
        where_start = None
        while k < n:
            tk = toks[k]
            if tk.kind == "LP":
                depth += 1
            elif tk.kind == "RP":
                if depth == 0:
                    break
                depth -= 1
            elif tk.kind == "SEMI" and depth == 0:
                break
            elif depth == 0 and tk.kind == "IDENT" and tk.up in _FROM_END:
                if tk.up == "WHERE":
                    where_start = k + 1
                break
            k += 1

        where: List[Tok] = []
        if where_start is not None:
            depth = 0
            k = where_start
            while k < n:
                tk = toks[k]
                if tk.kind == "LP":
                    depth += 1
                elif tk.kind == "RP":
                    if depth == 0:
                        break
                    depth -= 1
                elif tk.kind == "SEMI" and depth == 0:
                    break
                elif depth == 0 and tk.kind == "IDENT" and tk.up in _WHERE_END:
                    break
                where.append(tk)
                k += 1
        scopes.append(Scope(table_text=t.text, alias=alias, where=where))
    return scopes


# =========================================================
# BOOLEAN TREE OVER THE WHERE TOKENS
# =========================================================

def _split_top(toks: List[Tok], keyword: str) -> List[List[Tok]]:
    """Split on AND/OR at depth 0, skipping the AND of BETWEEN x AND y and CASE...END."""
    parts: List[List[Tok]] = []
    cur: List[Tok] = []
    depth = 0
    case_depth = 0
    pending_between = 0
    for t in toks:
        if t.kind == "LP":
            depth += 1
        elif t.kind == "RP":
            depth -= 1
        elif depth == 0 and t.kind == "IDENT":
            u = t.up
            if u == "CASE":
                case_depth += 1
            elif u == "END" and case_depth:
                case_depth -= 1
            elif case_depth == 0:
                if u == "BETWEEN":
                    pending_between += 1
                elif u == "AND" and pending_between:
                    pending_between -= 1
                    cur.append(t)
                    continue
                elif u == keyword:
                    parts.append(cur)
                    cur = []
                    continue
        cur.append(t)
    parts.append(cur)
    return parts


def _wrapped(toks: List[Tok]) -> bool:
    return len(toks) >= 2 and toks[0].kind == "LP" and _matching_rp(toks, 0) == len(toks) - 1


@dataclass
class Pruned:
    sql: Optional[str]     # None = "TRUE" (no restriction kept)
    exact: bool            # False if anything was dropped below this node
    cols: Set[str]         # filter columns used by the kept SQL
    required: Set[str] = field(default_factory=set)  # columns that can never be blank in this scope


class _Pruner:
    def __init__(self, alias: Optional[str], table_text: str):
        names = {_split_ident(table_text)[-1].lower()}
        if alias:
            names.add(alias.lower())
        self.own_names = names

    # ---- leaves ----
    def _leaf(self, toks: List[Tok]) -> Pruned:
        if not toks:
            return Pruned(None, False, set())
        if _is_blank_check(toks):
            return Pruned(None, False, set())                 # never copy blank checks
        used: Set[str] = set()
        out: List[str] = []
        for idx, t in enumerate(toks):
            if t.kind == "PARAM":
                return Pruned(None, False, set())
            if t.kind == "OTHER":
                return Pruned(None, False, set())
            if t.kind == "IDENT":
                parts = _split_ident(t.text)
                nxt = toks[idx + 1] if idx + 1 < len(toks) else None
                is_func = nxt is not None and nxt.kind == "LP"
                if len(parts) == 1:
                    word = parts[0]
                    if word.upper() in ("SELECT", "WITH", "EXISTS"):
                        return Pruned(None, False, set())     # subquery -> drop
                    if is_func or word.upper() in _SQL_WORDS:
                        out.append(t.text)
                        continue
                    col = word.lower()
                    if col in FILTER_COLUMNS:
                        used.add(col)
                        out.append(f"{OUT_ALIAS}.{col}")
                        continue
                    return Pruned(None, False, set())         # unknown / other column
                # qualified name
                if is_func:
                    out.append(t.text)
                    continue
                qual = parts[-2].lower()
                col = parts[-1].lower()
                if qual in self.own_names and col in FILTER_COLUMNS:
                    used.add(col)
                    out.append(f"{OUT_ALIAS}.{col}")
                    continue
                return Pruned(None, False, set())             # other alias / other column
            out.append(t.text)
        if not used:
            return Pruned(None, False, set())                 # e.g. 1 = 1
        return Pruned(_join(out), True, used, set(used))

    # ---- tree ----
    def prune(self, toks: List[Tok]) -> Pruned:
        if not toks:
            return Pruned(None, False, set())

        ors = _split_top(toks, "OR")
        if len(ors) > 1:
            kids = [self.prune(p) for p in ors]
            if any(k.sql is None for k in kids):
                # one branch unrestricted -> whole OR is unrestricted (widen, never narrow)
                return Pruned(None, False, set())
            cols = set().union(*(k.cols for k in kids))
            required = set.intersection(*(set(k.required) for k in kids))
            return Pruned("(" + " OR ".join(k.sql for k in kids) + ")",
                          all(k.exact for k in kids), cols, required)

        ands = _split_top(toks, "AND")
        if len(ands) > 1:
            kids = [self.prune(p) for p in ands]
            kept = [k for k in kids if k.sql is not None]
            exact = all(k.exact for k in kids) and len(kept) == len(kids)
            if not kept:
                return Pruned(None, False, set())
            cols = set().union(*(k.cols for k in kept))
            required = set().union(*(k.required for k in kept))
            if len(kept) == 1:
                return Pruned(kept[0].sql, exact, cols, required)
            return Pruned("(" + " AND ".join(k.sql for k in kept) + ")", exact, cols, required)

        if toks[0].kind == "IDENT" and toks[0].up == "NOT":
            inner = self.prune(toks[1:])
            if inner.sql is None or not inner.exact:
                # NOT over a widened expression would narrow -> drop it
                return Pruned(None, False, set())
            return Pruned(f"NOT ({inner.sql})", True, inner.cols, set())

        if _wrapped(toks):
            inner_toks = toks[1:-1]
            if inner_toks and inner_toks[0].kind == "IDENT" and inner_toks[0].up in ("SELECT", "WITH"):
                return Pruned(None, False, set())
            return self.prune(inner_toks)

        return self._leaf(toks)


_BLANK_FUNCS = {"LENGTH", "CHAR_LENGTH", "CHARACTER_LENGTH", "OCTET_LENGTH", "ISNULL", "NULLIF"}


def _is_blank_check(toks: List[Tok]) -> bool:
    """True for predicates that only test blank / not blank:
    col IS [NOT] NULL, col <> '', col = '', TRIM(col) != '', COALESCE(col, '') <> '',
    LENGTH(col) > 0, NULLIF(col, '') IS NOT NULL, ..."""
    for i, t in enumerate(toks):
        if t.kind == "IDENT" and t.up == "NULL":
            return True
        if t.kind == "STR" and t.text.strip("'").strip() == "":
            return True
        if t.kind == "IDENT" and t.up in _BLANK_FUNCS and i + 1 < len(toks) and toks[i + 1].kind == "LP":
            return True
    return False


def _join(parts: List[str]) -> str:
    s = " ".join(parts)
    s = re.sub(r"\(\s+", "(", s)
    s = re.sub(r"\s+\)", ")", s)
    s = re.sub(r"\s+,", ",", s)
    s = re.sub(r"(\b[A-Za-z_][A-Za-z0-9_]*)\s+\(", r"\1(", s)   # func (x) -> func(x)
    for kw in ("IN", "AND", "OR", "NOT", "EXISTS", "BETWEEN", "LIKE", "IS"):
        s = re.sub(rf"\b{kw}\(", f"{kw} (", s, flags=re.IGNORECASE)
    return s


# =========================================================
# COLUMNS TO CHECK
# =========================================================

def _sql_mentions_column(toks: List[Tok], col: str) -> bool:
    for t in toks:
        if t.kind == "IDENT" and _split_ident(t.text)[-1].lower() == col:
            return True
    return False


def choose_check_columns(original_toks: List[Tok], filter_cols: Set[str]) -> List[str]:
    cols: Set[str] = set()
    if _sql_mentions_column(original_toks, "unit"):
        cols.add("unit")
    if _sql_mentions_column(original_toks, "quantity"):
        cols.add("quantity")
    if filter_cols & SELLER_SIDE_FILTERS:
        cols.add("seller_company")
    if filter_cols & BUYER_SIDE_FILTERS:
        cols.add("buyer_company")
    return [c for c in CHECK_ORDER if c in cols]


# =========================================================
# BUILD SQL (no DB)
# =========================================================

def build_null_coverage_sql(original_sql: str) -> Dict[str, Any]:
    """Return {"ok", "sql", "where", "filter_columns", "check_columns", "skipped_reason"}."""
    res: Dict[str, Any] = {
        "ok": False, "sql": "", "where": "", "filter_columns": [],
        "check_columns": [], "skipped_reason": "",
    }
    if not (original_sql or "").strip():
        res["skipped_reason"] = "empty original SQL"
        return res

    toks = tokenize(original_sql)
    scopes = find_trade_scopes(toks)
    if not scopes:
        res["skipped_reason"] = f"trade table '{TRADE_TABLE_NAME}' not found in SQL"
        return res

    wheres: List[str] = []
    filter_cols: Set[str] = set()
    required_sets: List[Set[str]] = []
    table_text = scopes[0].table_text
    for sc in scopes:
        p = _Pruner(sc.alias, sc.table_text).prune(sc.where)
        _log("scope", {"table": sc.table_text, "alias": sc.alias,
                       "kept": p.sql, "exact": p.exact})
        if p.sql is None:
            continue
        if p.sql not in wheres:
            wheres.append(p.sql)
        filter_cols |= p.cols
        required_sets.append(set(p.required))

    if not wheres:
        res["skipped_reason"] = "no supported filters found"
        return res

    where_sql = wheres[0] if len(wheres) == 1 else "(" + " OR ".join(wheres) + ")"
    # Columns already used to pick the shipments in every scope can't be blank -> don't check.
    never_blank = set.intersection(*required_sets) if required_sets else set()
    check_cols = [c for c in choose_check_columns(toks, filter_cols) if c not in never_blank]
    res["where"] = where_sql
    res["filter_columns"] = sorted(filter_cols)
    res["check_columns"] = check_cols
    if not check_cols:
        res["skipped_reason"] = "no columns to check"
        return res

    select_parts = ["COUNT(*) AS total_records"] + [
        f"COUNT(*) - COUNT({OUT_ALIAS}.{c}) AS {c}_null" for c in check_cols
    ]
    hint = f"/*+ SET_VAR(query_timeout = {NULL_COVERAGE_TIMEOUT_SECONDS}) */ "
    res["sql"] = (
        f"SELECT {hint}\n    " + ",\n    ".join(select_parts)
        + f"\nFROM {table_text} {OUT_ALIAS}\nWHERE {where_sql}"
    )
    res["ok"] = True
    return res


# =========================================================
# RUN ON VELODB
# =========================================================

def _velodb_conn(timeout: int):
    import pymysql

    host = (os.getenv("VELODB_HOST") or "").strip()
    if not host:
        raise RuntimeError("VELODB_HOST is not set")
    return pymysql.connect(
        host=host,
        port=int((os.getenv("VELODB_PORT") or "9030").strip()),
        user=(os.getenv("VELODB_USER") or "").strip(),
        password=os.getenv("VELODB_PASSWORD") or "",
        database=(os.getenv("VELODB_DATABASE") or "").strip() or None,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=min(10, timeout),
        read_timeout=timeout,
        write_timeout=timeout,
    )


def _execute(sql: str, timeout: int) -> Dict[str, Any]:
    conn = None
    try:
        conn = _velodb_conn(timeout)
        with conn.cursor() as cur:
            cur.execute(sql)
            cols = [d[0] for d in cur.description] if cur.description else []
            row = cur.fetchone()
        return dict(zip(cols, row)) if row else {}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def format_note(total: int, null_pct: Dict[str, float]) -> str:
    cols = " | ".join(f"{c}: {null_pct[c]:.2f}%" for c in CHECK_ORDER if c in null_pct)
    return f"**Null coverage** ({total:,} matching records)\n{cols}"


NOTE_RE = re.compile(
    r"\n*\*\*Null coverage\*\* \([\d,]+ matching records\)\n[^\n]*",
)


def split_null_coverage(text: str) -> Tuple[str, List[str]]:
    """Pull null-coverage notes out of an answer text.
    Returns (text_without_notes, [note, ...])."""
    if not text:
        return text or "", []
    notes = [m.group(0).strip() for m in NOTE_RE.finditer(text)]
    if not notes:
        return text, []
    return NOTE_RE.sub("", text).rstrip(), notes


def run_null_coverage(original_sql: str, timeout: Optional[int] = None) -> Dict[str, Any]:
    """Full run. Never raises. Result keys:
    ok, note, sql, where, filter_columns, check_columns, total_records,
    null_counts, null_pct, seconds, skipped_reason, error
    """
    timeout = int(timeout or NULL_COVERAGE_TIMEOUT_SECONDS)
    started = time.perf_counter()
    out: Dict[str, Any] = {
        "ok": False, "note": "", "sql": "", "where": "", "filter_columns": [],
        "check_columns": [], "total_records": None, "null_counts": {}, "null_pct": {},
        "seconds": 0.0, "skipped_reason": "", "error": None,
    }
    try:
        if not NULL_COVERAGE_ENABLED:
            out["skipped_reason"] = "disabled (NULL_COVERAGE_ENABLED=0)"
            return out

        built = build_null_coverage_sql(original_sql)
        for k in ("sql", "where", "filter_columns", "check_columns", "skipped_reason"):
            out[k] = built[k]
        if not built["ok"]:
            return out

        # Same one-copy-per-shipment table the answer used (coverage dedupe).
        from trade_decision.text2sql.coverage.coverage_dedupe import dedupe_sql
        built["sql"] = dedupe_sql(built["sql"])
        out["sql"] = built["sql"]
        _log("SQL", built["sql"])
        row = _execute(built["sql"], timeout)
        total = int(row.get("total_records") or 0)
        out["total_records"] = total
        if total <= 0:
            out["skipped_reason"] = "no matching records"
            return out

        counts = {c: int(row.get(f"{c}_null") or 0) for c in built["check_columns"]}
        pct = {c: (v / total) * 100.0 for c, v in counts.items()}
        out["null_counts"] = counts
        out["null_pct"] = {c: round(v, 2) for c, v in pct.items()}
        out["note"] = format_note(total, pct)
        out["ok"] = True
        return out
    except Exception as exc:  # timeout, connection, SQL error -> skip silently
        out["error"] = f"{type(exc).__name__}: {exc}"
        out["skipped_reason"] = "query failed or timed out"
        print(f"[NULL COVERAGE] skipped: {out['error']}")
        return out
    finally:
        out["seconds"] = round(time.perf_counter() - started, 2)
        _log("result", {k: v for k, v in out.items() if k != "sql"})


def null_coverage_note(original_sql: str, timeout: Optional[int] = None) -> str:
    return run_null_coverage(original_sql, timeout).get("note") or ""


def append_null_coverage(narrative: str, original_sql: str, timeout: Optional[int] = None) -> str:
    note = null_coverage_note(original_sql, timeout)
    narrative = (narrative or "").rstrip()
    if not note:
        return narrative
    return f"{narrative}\n\n{note}" if narrative else note


# =========================================================
# MAIN (standalone test)
# =========================================================
# Paste the ORIGINAL text2sql SQL below and run:
#     python text2sql/null_coverage.py
# It prints the original SQL, the null-coverage SQL sent to VeloDB,
# the result table, and the note that will go under the answer.

ORIGINAL_SQL = """
SELECT
    td.buyer_company,
    SUM(td.quantity) AS total_quantity,
    td.unit
FROM imports_exports td
WHERE td.shipping_date BETWEEN '2023-11-30' AND '2026-11-30'
  AND td.hs_code = '83021099'
  AND td.product_description_norm LIKE '%HINGE%'
  AND (
      td.buyer_country = 'MEXICO'
      OR td.seller_country = 'MEXICO'
  )
GROUP BY td.buyer_company, td.unit
ORDER BY total_quantity DESC
LIMIT 10;
"""


def main() -> None:
    line = "=" * 80

    print("\n" + line)
    print("ORIGINAL SQL (from text2sql)")
    print(line)
    print(ORIGINAL_SQL.strip())

    built = build_null_coverage_sql(ORIGINAL_SQL)

    print("\n" + line)
    print("EXTRACTED")
    print(line)
    print("Filters kept  :", ", ".join(built["filter_columns"]) or "-")
    print("Check columns :", ", ".join(built["check_columns"]) or "-")
    print("WHERE         :", built["where"] or "-")

    if not built["ok"]:
        print("\nSKIPPED:", built["skipped_reason"])
        return

    print("\n" + line)
    print("SQL HITTING VELODB")
    print(line)
    print(built["sql"])

    print("\nExecuting on VeloDB...")
    res = run_null_coverage(ORIGINAL_SQL)

    print("\n" + line)
    print("RESULT")
    print(line)
    print(f"Execution time: {res['seconds']:.2f} seconds")

    if res["error"] or res["total_records"] is None:
        print("STATUS: SKIPPED")
        print("Reason:", res["skipped_reason"])
        print("Error :", res["error"])
        return

    total = res["total_records"]
    print(f"Total records : {total:,}")
    if not res["ok"]:
        print("STATUS: SKIPPED -", res["skipped_reason"])
        return

    print("-" * 80)
    print(f"{'COLUMN NAME':<30}{'NULL COUNT':>20}{'NULL PERCENTAGE':>20}")
    print("-" * 80)
    for col in res["check_columns"]:
        print(f"{col.upper():<30}{res['null_counts'][col]:>20,}{res['null_pct'][col]:>19.2f}%")
    print(line)

    print("\nNOTE ADDED BELOW THE TEXT2SQL ANSWER:")
    print("-" * 80)
    print(res["note"])
    print("-" * 80)


if __name__ == "__main__":
    main()