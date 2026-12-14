# text2sql/country_coverage.py
"""
Country coverage for text2sql answers (NOT used by the thinking layer).

Runs after null coverage. It finds the countries present in the question and
in the answer, looks them up in public.country_coverage (Postgres, COUNTRY_DB_URL)
and returns a 2-line note that is appended after the null coverage note:

    **Country coverage**
    INDIA: Primary (updated 2026-10-15) | UNITED STATES: Mirror (updated 2026-09-30)

Where countries come from (in this order, duplicates removed):
    1. Query side (all of them):
         - string literals in the original SQL (e.g. buyer_country = 'MEXICO')
         - the question text sent to text2sql
    2. Answer side (first 5 rows only):
         - values of columns whose name contains "country" in the first 5 result rows
         - if the rows have no country column, the first 5 countries named in the
           narrative answer

Countries are matched against country_norm in the table itself, so only names in
that table count. A country that is not in the table is skipped. If no country is
found, the note is an empty string (skipped). Any DB error or timeout also skips
silently; the reason is logged.

Table: public.country_coverage (country_norm, last_updated, coverage_type)
    coverage_type is PRIMARY or MIRROR. The table is cached in memory and
    re-read every COUNTRY_COVERAGE_CACHE_SECONDS (default 600).

Public API
    run_country_coverage(sql, question, rows, cols, narrative) -> dict
    country_coverage_note(...)                                 -> str

Standalone test
    Fill the TEST_* values at the bottom of this file, then:
        python text2sql/country_coverage.py

Env
    COUNTRY_DB_URL                    postgresql://user:pass@host:5432/country_db
    COUNTRY_COVERAGE_ENABLED          (default: 1)
    COUNTRY_COVERAGE_TIMEOUT_SECONDS  (default: 5)
    COUNTRY_COVERAGE_CACHE_SECONDS    (default: 600)
    COUNTRY_COVERAGE_ANSWER_LIMIT     (default: 5)
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from dotenv import load_dotenv

    load_dotenv()
except Exception:
    pass


# =========================================================
# CONFIG
# =========================================================

def _env_flag(name: str, default: str) -> bool:
    return (os.getenv(name, default) or "").strip().lower() in ("1", "true", "yes", "on")


COUNTRY_COVERAGE_ENABLED = _env_flag("COUNTRY_COVERAGE_ENABLED", "1")
COUNTRY_COVERAGE_TIMEOUT_SECONDS = int(float(os.getenv("COUNTRY_COVERAGE_TIMEOUT_SECONDS", "5") or "5"))
COUNTRY_COVERAGE_CACHE_SECONDS = int(float(os.getenv("COUNTRY_COVERAGE_CACHE_SECONDS", "600") or "600"))
COUNTRY_COVERAGE_ANSWER_LIMIT = int(os.getenv("COUNTRY_COVERAGE_ANSWER_LIMIT", "5") or "5")

TABLE_QUERY = """
    SELECT country_norm, last_updated, coverage_type
    FROM public.country_coverage
"""


# =========================================================
# TABLE CACHE
# =========================================================

_CACHE: Dict[str, Any] = {"loaded_at": 0.0, "by_country": {}, "pattern": None}
_LOCK = threading.Lock()


def _load_table(timeout: int) -> Dict[str, Dict[str, Any]]:
    import psycopg
    from psycopg.rows import dict_row

    url = (os.getenv("COUNTRY_DB_URL") or "").strip()
    if not url:
        raise RuntimeError("COUNTRY_DB_URL is not set")

    with psycopg.connect(
        url,
        connect_timeout=timeout,
        options=f"-c statement_timeout={timeout * 1000}",
        row_factory=dict_row,
    ) as conn:
        with conn.cursor() as cur:
            cur.execute(TABLE_QUERY)
            rows = cur.fetchall()

    by_country: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        name = str(r.get("country_norm") or "").strip().upper()
        if not name:
            continue
        by_country[name] = {
            "country": name,
            "coverage_type": str(r.get("coverage_type") or "").strip().upper(),
            "last_updated": str(r.get("last_updated") or "").strip(),
        }
    return by_country


def _build_pattern(names: Sequence[str]) -> Optional[re.Pattern]:
    if not names:
        return None
    # Longest first so "PAPUA NEW GUINEA" wins over "GUINEA", "NIGERIA" over "NIGER".
    alts = sorted(names, key=len, reverse=True)
    body = "|".join(re.escape(n).replace(r"\ ", r"\s+") for n in alts)
    return re.compile(rf"(?<![A-Z0-9])({body})(?![A-Z0-9])")


def get_country_table(timeout: Optional[int] = None, force: bool = False) -> Tuple[Dict[str, Dict[str, Any]], Optional[re.Pattern]]:
    timeout = int(timeout or COUNTRY_COVERAGE_TIMEOUT_SECONDS)
    with _LOCK:
        fresh = (time.time() - _CACHE["loaded_at"]) < COUNTRY_COVERAGE_CACHE_SECONDS
        if force or not fresh or not _CACHE["by_country"]:
            by_country = _load_table(timeout)
            _CACHE["by_country"] = by_country
            _CACHE["pattern"] = _build_pattern(list(by_country))
            _CACHE["loaded_at"] = time.time()
        return _CACHE["by_country"], _CACHE["pattern"]


# =========================================================
# FIND COUNTRIES
# =========================================================

_SQL_LITERAL_RE = re.compile(r"'((?:[^'\\]|\\.|'')*)'")


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("%", " ").strip().upper()).strip()


def _countries_in_text(text: str, pattern: Optional[re.Pattern]) -> List[str]:
    if not text or pattern is None:
        return []
    return [re.sub(r"\s+", " ", m.group(1)) for m in pattern.finditer(str(text).upper())]


def _countries_in_sql(sql: str, by_country: Dict[str, Any], pattern: Optional[re.Pattern]) -> List[str]:
    found: List[str] = []
    for m in _SQL_LITERAL_RE.finditer(sql or ""):
        lit = _norm(m.group(1).replace("''", "'"))
        if not lit:
            continue
        if lit in by_country:
            found.append(lit)
        else:
            # e.g. LIKE '%UNITED STATES%' or 'UNITED STATES OF AMERICA'
            found.extend(_countries_in_text(lit, pattern))
    return found


def _country_columns(cols: Sequence[str], rows: Sequence[Dict[str, Any]]) -> List[str]:
    names = list(cols or [])
    if not names and rows:
        names = list(rows[0].keys())
    return [c for c in names if "country" in str(c).lower()]


def _countries_in_rows(rows: Sequence[Dict[str, Any]], cols: Sequence[str],
                       by_country: Dict[str, Any], limit: int) -> List[str]:
    found: List[str] = []
    country_cols = _country_columns(cols, rows)
    for row in list(rows or [])[:limit]:
        if not isinstance(row, dict):
            continue
        for c in country_cols:
            v = _norm(row.get(c))
            if v in by_country:
                found.append(v)
    return found


def _dedupe(items: Sequence[str]) -> List[str]:
    seen, out = set(), []
    for x in items:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def find_countries(sql: str, question: str, rows: Sequence[Dict[str, Any]], cols: Sequence[str],
                   narrative: str, by_country: Dict[str, Any], pattern: Optional[re.Pattern],
                   answer_limit: int = COUNTRY_COVERAGE_ANSWER_LIMIT) -> Dict[str, List[str]]:
    query_side = _dedupe(
        _countries_in_sql(sql, by_country, pattern) + _countries_in_text(question, pattern)
    )
    if _country_columns(cols, rows):
        answer_side = _dedupe(_countries_in_rows(rows, cols, by_country, answer_limit))
    else:
        answer_side = _dedupe(_countries_in_text(narrative, pattern))[:answer_limit]
    answer_side = [c for c in answer_side if c not in query_side]
    return {"query": query_side, "answer": answer_side, "all": query_side + answer_side}


# =========================================================
# NOTE
# =========================================================

def format_note(entries: Sequence[Dict[str, Any]]) -> str:
    parts = []
    for e in entries:
        kind = (e.get("coverage_type") or "").title() or "Unknown"
        updated = e.get("last_updated") or ""
        parts.append(f"{e['country']}: {kind}" + (f" (updated {updated})" if updated else ""))
    return "**Country coverage**\n" + " | ".join(parts)


def run_country_coverage(sql: str, question: str = "", rows: Optional[Sequence[Dict[str, Any]]] = None,
                         cols: Optional[Sequence[str]] = None, narrative: str = "",
                         timeout: Optional[int] = None) -> Dict[str, Any]:
    """Never raises. Keys: ok, note, countries_query, countries_answer, entries,
    skipped_countries, seconds, skipped_reason, error"""
    started = time.perf_counter()
    out: Dict[str, Any] = {
        "ok": False, "note": "", "countries_query": [], "countries_answer": [],
        "entries": [], "seconds": 0.0, "skipped_reason": "", "error": None,
    }
    try:
        if not COUNTRY_COVERAGE_ENABLED:
            out["skipped_reason"] = "disabled (COUNTRY_COVERAGE_ENABLED=0)"
            return out

        by_country, pattern = get_country_table(timeout)
        if not by_country:
            out["skipped_reason"] = "country_coverage table is empty"
            return out

        found = find_countries(sql, question, rows or [], cols or [], narrative, by_country, pattern)
        out["countries_query"] = found["query"]
        out["countries_answer"] = found["answer"]
        if not found["all"]:
            out["skipped_reason"] = "no country in query or answer"
            return out

        entries = [by_country[c] for c in found["all"] if c in by_country]
        out["entries"] = entries
        out["note"] = format_note(entries)
        out["ok"] = True
        return out
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        out["skipped_reason"] = "lookup failed or timed out"
        print(f"[COUNTRY COVERAGE] skipped: {out['error']}")
        return out
    finally:
        out["seconds"] = round(time.perf_counter() - started, 2)


def country_coverage_note(*args, **kwargs) -> str:
    return run_country_coverage(*args, **kwargs).get("note") or ""


# =========================================================
# MAIN (standalone test)
# =========================================================
# Fill these and run:  python text2sql/country_coverage.py

TEST_QUESTION = "Top 10 buyers of HS 83021099 in Mexico in the last 3 years"

TEST_SQL = """
SELECT td.buyer_company, td.buyer_country, SUM(td.shipment_value) AS total_value
FROM imports_exports td
WHERE td.shipping_date BETWEEN '2023-11-30' AND '2026-11-30'
  AND td.hs_code = '83021099'
  AND (td.buyer_country = 'MEXICO' OR td.seller_country = 'MEXICO')
GROUP BY td.buyer_company, td.buyer_country
ORDER BY total_value DESC
LIMIT 10;
"""

TEST_COLS = ["buyer_company", "buyer_country", "total_value"]
TEST_ROWS = [
    {"buyer_company": "ABC SA DE CV", "buyer_country": "MEXICO", "total_value": 1200000},
    {"buyer_company": "XYZ INC", "buyer_country": "UNITED STATES", "total_value": 900000},
]

TEST_NARRATIVE = "As per our trade records, the top buyers are ABC SA DE CV (Mexico) and XYZ INC (United States)."


def main() -> None:
    line = "=" * 80
    print("\n" + line)
    print("COUNTRY COVERAGE TEST")
    print(line)

    try:
        by_country, pattern = get_country_table(force=True)
        print(f"Countries in public.country_coverage: {len(by_country)}")
    except Exception as exc:
        print("STATUS: FAILED to read country_coverage")
        print("Error:", f"{type(exc).__name__}: {exc}")
        return

    found = find_countries(TEST_SQL, TEST_QUESTION, TEST_ROWS, TEST_COLS, TEST_NARRATIVE, by_country, pattern)
    print("Query-side countries :", ", ".join(found["query"]) or "-")
    print("Answer-side countries:", ", ".join(found["answer"]) or "-")

    res = run_country_coverage(TEST_SQL, TEST_QUESTION, TEST_ROWS, TEST_COLS, TEST_NARRATIVE)
    print(f"Execution time: {res['seconds']:.2f} seconds")
    print("-" * 80)
    if res["note"]:
        print("NOTE ADDED AFTER NULL COVERAGE:")
        print(res["note"])
    else:
        print("SKIPPED:", res["skipped_reason"], res["error"] or "")
    print(line)


if __name__ == "__main__":
    main()