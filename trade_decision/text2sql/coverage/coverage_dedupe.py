# text2sql/coverage/coverage_dedupe.py
"""
Month-wise country coverage for text2sql: one copy per shipment + a coverage note.

Why
    A shipment between two reporting countries is stored twice: once in the
    importer's own customs data (source = importer) and once in the exporter's
    (source = exporter). Summing both doubles values and counts.

Rule (importer first, decided per row and per month)
    keep the row if
        the buyer's country reported IMPORTS in the shipment's month
            -> only when source is the buyer's own import source, e.g.
               USA_IMPORT_2026 for UNITED STATES          (importer's copy)
        the buyer's country did NOT report imports that month
            -> always (the exporter's record is the only copy)
    and always drop rows whose source starts with an excluded prefix
    (GLOBAL, SILKWAY, CENTRAL_AMERICA, MANIFEST_DATA).

    Countries not in the JSON (e.g. INDIA, CHINA) never report, so their
    shipments always come from partner records (mirror data).

How it is applied
    dedupe_sql(sql) swaps every reference to the trade table in Prompt A's SQL
    for a cleaned subquery of the same table:

        FROM trade_table AS td
    ->  FROM (SELECT * FROM trade_table WHERE <rule>) AS td

    Only the SQL sent to VeloDB is changed. The original SQL stays as written
    for the UI, Prompt B repairs and Prompt C narration (same pattern as
    velodb_sql_optimizer). Every engine (trend, share, concentration, ...)
    reads the cleaned table automatically.

Coverage note
    country_coverage_note(sql) reads the countries filtered in the SQL
    (buyer_country / seller_country) and the shipping_date range, and returns:

        **Country coverage:** Mexico imports: own customs data Dec 2025 - Sep 2026;
        Oct 2026 - Nov 2026 from partner-country records. India exports: from
        buying countries' import records only.

    Seller-side countries are described importer-first, e.g.
        "Vietnam exports: Nov 2026 not loaded from Vietnam; covered only where
        the buying country reports."
    or "<Country> imports: fully loaded (Dec 2025 - Nov 2026)." Empty string
    when the SQL names no country.

Data file
    country_monthly_coverage.json (next to this file), updated by hand monthly:
        "updated_through": "2026-11",
        "excluded_sources": ["GLOBAL", "SILKWAY", "CENTRAL_AMERICA", "MANIFEST_DATA"],
        "countries": {"MEXICO": {"BOTH": ["2024-01..2026-09"]},
                      "KENYA":  {"IMPORT": ["2024-01..2026-10"]}, ...}
    BOTH = imports and exports. A gap is two ranges. The file is re-read
    automatically when it changes (no restart needed).

Source matching
    source values look like <PREFIX>_<IMPORT|EXPORT>_<YEAR>, e.g. USA_IMPORT_2026,
    COSTA_RICA_IMPORT_2026. A country's importer copy is source LIKE '<PREFIX>_IMPORT%'.
    PREFIX is the country's optional "source" field in the JSON, otherwise its name
    with spaces replaced by "_" (COSTA RICA -> COSTA_RICA). It can be a list when a
    country has more than one feed of its own. Examples:
        "UNITED STATES": {"source": "USA", "EXPORT": [...], "IMPORT": [...]}
        "MEXICO": {"source": ["MEXICO", "MEXICO_1"], "BOTH": [...]}
    Excluded sources are prefixes too: "GLOBAL" drops GLOBAL_IMPORT_2026 and
    GLOBAL_EXPORT_2026.

Public API
    dedupe_sql(sql)                 -> str   (SQL to execute; original on any error)
    dedupe_where()                  -> str   (the rule as a WHERE body)
    country_coverage_note(sql)      -> str   (note or "")
    run_country_coverage(sql)       -> dict  (note + details, for traces)

Standalone test (from the project root)
    python -m trade_decision.text2sql.coverage.coverage_dedupe

Env
    VELODB_TRADE_TABLE_NAME          trade table name (optionally db-qualified)
    COVERAGE_DEDUPE_ENABLED          (default: 1)  0 = run SQL unchanged
    COVERAGE_JSON_PATH               (default: country_monthly_coverage.json here)
    COVERAGE_DEFAULT_MONTHS          (default: 12) period for the note when the
                                     SQL has no literal shipping_date range
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

# =========================================================
# CONFIG
# =========================================================

def _env_flag(name: str, default: str = "1") -> bool:
    return (os.getenv(name, default) or "").strip().lower() not in {"0", "false", "no", "off"}


COVERAGE_DEDUPE_ENABLED = _env_flag("COVERAGE_DEDUPE_ENABLED", "1")
COVERAGE_JSON_PATH = Path(
    os.getenv("COVERAGE_JSON_PATH")
    or (Path(__file__).resolve().parent / "country_monthly_coverage.json")
)
COVERAGE_DEFAULT_MONTHS = int(os.getenv("COVERAGE_DEFAULT_MONTHS", "12") or "12")

_MARKER = "/* coverage_dedupe */"

# Words that can follow a table name but are not an alias.
_NOT_ALIAS = {
    "WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "JOIN", "INNER", "LEFT", "RIGHT",
    "FULL", "CROSS", "OUTER", "ON", "USING", "UNION", "EXCEPT", "INTERSECT", "WINDOW",
    "LATERAL", "TABLESAMPLE", "PARTITION", "QUALIFY", "SEMI", "ANTI", "AS",
}

_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _trade_table_name() -> str:
    return (os.getenv("VELODB_TRADE_TABLE_NAME") or "imports_exports").strip()


# =========================================================
# LOAD JSON (cached, reloaded when the file changes)
# =========================================================

_LOCK = threading.Lock()
_CACHE: Dict[str, Any] = {"mtime": None, "data": None}


def _ym_to_int(ym: str) -> int:
    y, m = ym.strip().split("-")
    return int(y) * 12 + int(m) - 1


def _int_to_ym(i: int) -> str:
    return f"{i // 12:04d}-{i % 12 + 1:02d}"


def _int_to_date(i: int) -> str:
    return f"{i // 12:04d}-{i % 12 + 1:02d}-01"


def _parse_ranges(ranges: List[str]) -> List[Tuple[int, int]]:
    out = []
    for r in ranges or []:
        a, _, b = str(r).partition("..")
        a, b = a.strip(), (b or a).strip()
        lo, hi = _ym_to_int(a), _ym_to_int(b)
        if hi < lo:
            raise ValueError(f"range end before start: {r}")
        out.append((lo, hi))
    return sorted(out)


def load_coverage(force: bool = False) -> Dict[str, Any]:
    """Return {"updated_through": int, "excluded": [..], "imports": {C: [(lo,hi)]},
    "exports": {C: [(lo,hi)]}, "countries": set}."""
    with _LOCK:
        mtime = COVERAGE_JSON_PATH.stat().st_mtime
        if not force and _CACHE["data"] is not None and _CACHE["mtime"] == mtime:
            return _CACHE["data"]
        raw = json.loads(COVERAGE_JSON_PATH.read_text(encoding="utf-8"))
        imports: Dict[str, List[Tuple[int, int]]] = {}
        exports: Dict[str, List[Tuple[int, int]]] = {}
        prefixes: Dict[str, List[str]] = {}
        for country, flows in (raw.get("countries") or {}).items():
            c = country.strip().upper()
            # Source prefix(es): "USA" for USA_IMPORT_2026, or a list such as
            # ["MEXICO", "MEXICO_1"]. Default: name with spaces -> "_".
            src = (flows or {}).get("source") or c.replace(" ", "_")
            src = src if isinstance(src, list) else [src]
            prefixes[c] = [str(x).strip().upper() for x in src if str(x).strip()]
            for flow, ranges in (flows or {}).items():
                f = flow.strip().upper()
                if f == "SOURCE":
                    continue
                rs = _parse_ranges(ranges)
                if f in ("BOTH", "IMPORT"):
                    imports.setdefault(c, []).extend(rs)
                if f in ("BOTH", "EXPORT"):
                    exports.setdefault(c, []).extend(rs)
                if f not in ("BOTH", "IMPORT", "EXPORT"):
                    raise ValueError(f"unknown flow '{flow}' for {country}")
        data = {
            "updated_through": _ym_to_int(raw["updated_through"]),
            "excluded": [s.strip().upper() for s in raw.get("excluded_sources") or []],
            "imports": {c: sorted(v) for c, v in imports.items()},
            "exports": {c: sorted(v) for c, v in exports.items()},
            "prefixes": prefixes,
            "countries": {c.strip().upper() for c in (raw.get("countries") or {})},
        }
        _CACHE.update(mtime=mtime, data=data)
        return data


# =========================================================
# DEDUPE RULE
# =========================================================

def _lit(s: str) -> str:
    return "'" + s.replace("\\", "\\\\").replace("'", "''") + "'"


def dedupe_where(cov: Optional[Dict[str, Any]] = None) -> str:
    """The keep-rule as a WHERE body over unqualified trade-table columns."""
    cov = cov or load_coverage()
    excl = " AND ".join(f"COALESCE(source, '') NOT LIKE {_lit(s + '%')}" for s in cov["excluded"])

    # One WHEN per reporting country: if the buyer's country reported imports in the
    # row's month, keep only that country's own import source (e.g. USA_IMPORT_2026).
    whens = []
    for c, ranges in sorted(cov["imports"].items()):
        if not ranges:
            continue
        spans = " OR ".join(
            f"(shipping_date >= {_lit(_int_to_date(lo))} AND shipping_date < {_lit(_int_to_date(hi + 1))})"
            for lo, hi in ranges
        )
        own = " OR ".join(
            f"source LIKE {_lit(px + '_IMPORT%')}"
            for px in (cov["prefixes"].get(c) or [c.replace(" ", "_")])
        )
        whens.append(
            f"WHEN buyer_country = {_lit(c)} AND ({spans})\n"
            f"            THEN (CASE WHEN {own} THEN 1 ELSE 0 END)"
        )
    if not whens:
        return excl or "1 = 1"
    rule = "CASE\n          " + "\n          ".join(whens) + "\n          ELSE 1\n        END = 1"
    return f"{excl}\n      AND {rule}" if excl else rule


def _table_ref_regex() -> re.Pattern:
    name = _trade_table_name()
    parts = [p.strip("` ") for p in name.split(".") if p.strip("` ")]
    base = re.escape(parts[-1])
    qual = r"(?:`?[A-Za-z0-9_]+`?\s*\.\s*)?"
    return re.compile(
        r"(?P<kw>\b(?:FROM|JOIN)\s+)"
        r"(?P<table>" + qual + r"`?" + base + r"`?)(?![A-Za-z0-9_`.])"
        r"(?P<alias>\s+(?:AS\s+)?(?P<name>`?[A-Za-z_][A-Za-z0-9_]*`?))?",
        re.IGNORECASE,
    )


def dedupe_sql(sql: str) -> str:
    """SQL to execute with every trade-table reference replaced by the cleaned
    subquery. Returns the input unchanged when disabled, already applied, or on error."""
    if not COVERAGE_DEDUPE_ENABLED or not (sql or "").strip() or _MARKER in sql:
        return sql
    try:
        where = dedupe_where()
        rx = _table_ref_regex()

        def repl(m: re.Match) -> str:
            alias = m.group("name")
            if alias and alias.strip("`").upper() in _NOT_ALIAS:
                alias = None
            table = m.group("table")
            if alias:
                tail = " AS " + alias
                rest = ""
            else:
                # Keep unqualified references like imports_exports.col working.
                tail = " AS " + table.split(".")[-1].strip().strip("`")
                rest = m.group("alias") or ""
            sub = (
                f"(\n    SELECT * FROM {table} {_MARKER}\n"
                f"    WHERE {where}\n  )"
            )
            return f"{m.group('kw')}{sub}{tail}{rest}"

        out, n = rx.subn(repl, sql)
        return out if n else sql
    except Exception as exc:  # never block a query because of coverage
        print(f"[COVERAGE DEDUPE] skipped: {type(exc).__name__}: {exc}")
        return sql


# =========================================================
# COVERAGE NOTE
# =========================================================

_STR = r"'((?:[^']|'')*)'"
_COL = r"(?:`?[A-Za-z_][A-Za-z0-9_]*`?\s*\.\s*)?`?(buyer_country|seller_country)`?"
_EQ_RE = re.compile(_COL + r"\s*(?:=|LIKE)\s*" + _STR, re.IGNORECASE)
_IN_RE = re.compile(_COL + r"\s+IN\s*\(([^()]*)\)", re.IGNORECASE)
_DATE_RE = re.compile(
    r"shipping_date`?\s*(>=|>|<=|<|=)\s*(?:DATE\s*|TIMESTAMP\s*)?'(\d{4})-(\d{2})-(\d{2})",
    re.IGNORECASE,
)
_BETWEEN_RE = re.compile(
    r"shipping_date`?\s+BETWEEN\s+(?:DATE\s*)?'(\d{4})-(\d{2})-(\d{2})[^']*'\s+AND\s+(?:DATE\s*)?'(\d{4})-(\d{2})-(\d{2})",
    re.IGNORECASE,
)


def _countries_in_sql(sql: str) -> Dict[str, Set[str]]:
    """{"buyer": {..}, "seller": {..}} from literal country filters in the SQL."""
    found: Dict[str, Set[str]] = {"buyer": set(), "seller": set()}
    for col, val in _EQ_RE.findall(sql or ""):
        v = val.replace("''", "'").strip().strip("%").strip().upper()
        if v:
            found[col.lower().split("_")[0]].add(v)
    for col, body in _IN_RE.findall(sql or ""):
        for val in re.findall(_STR, body):
            v = val.replace("''", "'").strip().upper()
            if v:
                found[col.lower().split("_")[0]].add(v)
    return found


def _period_in_sql(sql: str, cov: Dict[str, Any]) -> Tuple[int, int, bool]:
    """(first_month, last_month, from_sql) of the shipping_date range."""
    lows, highs = [], []
    for y1, m1, d1, y2, m2, d2 in _BETWEEN_RE.findall(sql or ""):
        lows.append(int(y1) * 12 + int(m1) - 1)
        highs.append(int(y2) * 12 + int(m2) - 1)
    for op, y, m, d in _DATE_RE.findall(sql or ""):
        i = int(y) * 12 + int(m) - 1
        if op in (">=", ">", "="):
            lows.append(i)
        if op in ("<=", "=") or (op == "<" and d != "01"):
            highs.append(i)
        elif op == "<":
            highs.append(i - 1)  # < 'YYYY-MM-01' ends the month before
    last_data = cov["updated_through"]
    if lows or highs:
        hi = min(max(highs), last_data) if highs else last_data
        lo = min(lows) if lows else hi - COVERAGE_DEFAULT_MONTHS + 1
        return lo, max(lo, hi), True
    return last_data - COVERAGE_DEFAULT_MONTHS + 1, last_data, False


def _fmt_month(i: int) -> str:
    return f"{_MONTHS[i % 12]} {i // 12}"


def _fmt_span(lo: int, hi: int) -> str:
    return _fmt_month(lo) if lo == hi else f"{_fmt_month(lo)} - {_fmt_month(hi)}"


def _spans(months: List[int]) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    for m in sorted(months):
        if out and m == out[-1][1] + 1:
            out[-1] = (out[-1][0], m)
        else:
            out.append((m, m))
    return out


def run_country_coverage(sql: str) -> Dict[str, Any]:
    """Never raises. Keys: note, countries, period, details, skipped_reason, error."""
    out: Dict[str, Any] = {"note": "", "countries": {}, "period": "", "details": [],
                           "skipped_reason": "", "error": None}
    try:
        cov = load_coverage()
        found = _countries_in_sql(sql)
        out["countries"] = {k: sorted(v) for k, v in found.items()}
        if not found["buyer"] and not found["seller"]:
            out["skipped_reason"] = "no country filter in SQL"
            return out
        lo, hi, _ = _period_in_sql(sql, cov)
        out["period"] = f"{_int_to_ym(lo)}..{_int_to_ym(hi)}"
        period = list(range(lo, hi + 1))

        parts: List[str] = []
        for role, flow_key in (("buyer", "imports"), ("seller", "exports")):
            for c in sorted(found[role]):
                name = c.title()
                ranges = cov[flow_key].get(c) or []
                own = [m for m in period if any(a <= m <= b for a, b in ranges)]
                gaps = [m for m in period if m not in own]
                if role == "buyer":
                    # Buyer side: the importer's own record is used whenever it reports.
                    if not own:
                        text = f"{name} imports: from partner-country records only"
                        status = "mirror"
                    elif not gaps:
                        text = f"{name} imports: fully loaded ({_fmt_span(lo, hi)})"
                        status = "full"
                    else:
                        own_txt = ", ".join(_fmt_span(a, b) for a, b in _spans(own))
                        gap_txt = ", ".join(_fmt_span(a, b) for a, b in _spans(gaps))
                        text = (f"{name} imports: own customs data {own_txt}; "
                                f"{gap_txt} from partner-country records")
                        status = "partial"
                else:
                    # Seller side: importer first, so the exporter's own record only
                    # fills in where the buying country does not report.
                    if not own:
                        text = f"{name} exports: from buying countries' import records only"
                        status = "mirror"
                    elif not gaps:
                        text = f"{name} exports: fully loaded ({_fmt_span(lo, hi)})"
                        status = "full"
                    else:
                        gap_txt = ", ".join(_fmt_span(a, b) for a, b in _spans(gaps))
                        text = (f"{name} exports: {gap_txt} not loaded from {name}; "
                                f"covered only where the buying country reports")
                        status = "partial"
                parts.append(text)
                out["details"].append({"country": c, "role": role, "status": status,
                                       "gaps": [_int_to_ym(m) for m in gaps]})
        if parts:
            out["note"] = "**Country coverage:** " + ". ".join(parts) + "."
        return out
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        out["skipped_reason"] = "coverage note failed"
        print(f"[COUNTRY COVERAGE] skipped: {out['error']}")
        return out


def country_coverage_note(sql: str) -> str:
    return run_country_coverage(sql).get("note") or ""


# =========================================================
# MIRROR-DATA LINE
# =========================================================
# A country is mirror-only for a flow when it has no own customs data for that
# flow at all: it is missing from the JSON (e.g. INDIA, CHINA) or listed with []
# (e.g. "BURUNDI": {"BOTH": []}). Countries are taken from the SQL filters AND
# from the result rows (columns whose name contains "country").

MIRROR_ROW_LIMIT = int(os.getenv("MIRROR_ROW_LIMIT", "20") or "20")
_NOT_A_COUNTRY = {"", "UNKNOWN", "OTHERS", "OTHER", "NA", "N/A", "NULL", "NONE", "NOT AVAILABLE",
                  "NOT SPECIFIED", "UNSPECIFIED", "-", "WORLD", "ALL", "TOTAL"}


def _row_country_roles(col: str) -> Tuple[str, ...]:
    c = (col or "").lower()
    if any(k in c for k in ("buyer", "import", "destination", "dest_")):
        return ("imports",)
    if any(k in c for k in ("seller", "export", "origin", "supplier")):
        return ("exports",)
    return ("imports", "exports")     # generic "country" / "market_country": both flows


def _canonical_country(value: Any, cov: Dict[str, Any]) -> str:
    v = re.sub(r"\s+", " ", str(value or "")).strip().upper()
    if not v or v in _NOT_A_COUNTRY or not re.search(r"[A-Z]", v) or re.search(r"\d", v):
        return ""
    # JSON source prefix spelled as the country (e.g. USA -> UNITED STATES)
    for name, prefixes in (cov.get("prefixes") or {}).items():
        if v in prefixes or v.replace(" ", "_") in prefixes:
            return name
    return v


def run_mirror_data_note(sql: str, rows: Optional[List[Dict[str, Any]]] = None,
                         cols: Optional[List[str]] = None) -> Dict[str, Any]:
    """Never raises. Keys: note, countries (mirror-only ones), checked, error."""
    out: Dict[str, Any] = {"note": "", "countries": [], "checked": [], "error": None}
    try:
        cov = load_coverage()
        involved: List[Tuple[str, Tuple[str, ...]]] = []
        found = _countries_in_sql(sql)
        for c in sorted(found["buyer"]):
            involved.append((_canonical_country(c, cov), ("imports",)))
        for c in sorted(found["seller"]):
            involved.append((_canonical_country(c, cov), ("exports",)))
        country_cols = [c for c in (cols or []) if "country" in str(c).lower()]
        for row in (rows or [])[:MIRROR_ROW_LIMIT]:
            if not isinstance(row, dict):
                continue
            for col in country_cols:
                involved.append((_canonical_country(row.get(col), cov), _row_country_roles(col)))

        mirror: List[str] = []
        checked: List[str] = []
        for country, flows in involved:
            if not country:
                continue
            if country not in checked:
                checked.append(country)
            # mirror-only = no own data for every flow this country appears in
            if all(not cov[f].get(country) for f in flows) and country not in mirror:
                mirror.append(country)
        out["checked"], out["countries"] = checked, mirror
        if mirror:
            names = [c.title() for c in mirror]
            joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
            if len(names) == 1:
                out["note"] = (f"**Mirror data:** {joined} does not report its own customs data, "
                               f"so its figures here come only from partner countries' records.")
            else:
                out["note"] = (f"**Mirror data:** {joined} do not report their own customs data, "
                               f"so their figures here come only from partner countries' records.")
        return out
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        print(f"[MIRROR DATA] skipped: {out['error']}")
        return out


# =========================================================
# STANDALONE TEST
# =========================================================

TEST_SQL = """
SELECT td.buyer_company, SUM(td.shipment_value) AS total_value_usd
FROM imports_exports AS td
WHERE td.buyer_country = 'MEXICO'
  AND td.seller_country IN ('INDIA', 'VIETNAM')
  AND td.shipping_date >= '2025-12-01' AND td.shipping_date < '2026-12-01'
GROUP BY td.buyer_company
ORDER BY total_value_usd DESC
LIMIT 10
"""

if __name__ == "__main__":
    cov = load_coverage()
    print(f"Coverage file: {COVERAGE_JSON_PATH}")
    print(f"Reporting countries: {len(cov['countries'])} | updated through {_int_to_ym(cov['updated_through'])}")
    print("\n=== ORIGINAL SQL ===" + TEST_SQL)
    print("=== EXECUTED SQL ===")
    print(dedupe_sql(TEST_SQL))
    print("\n=== NOTE ===")
    print(country_coverage_note(TEST_SQL) or "(none)")
