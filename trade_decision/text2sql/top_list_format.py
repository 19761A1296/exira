# trade_decision/text2sql/top_list_format.py
"""
One fixed format for a simple "top N" query: the same question gives the same SQL.

Why
    The AI wrote the same query in another style each time: buyer_company or importer, with or without rank_no, with
    or without shipment_count, and no rule for companies with the same value.

Format
    SELECT
        td.buyer_company,
        COALESCE(SUM(td.shipment_value), 0) AS total_value_usd,
        COUNT(*) AS shipment_count
    FROM imports_exports td
    WHERE <period> AND <product> AND <countries> AND <other filters> AND <company is known>
    GROUP BY td.buyer_company
    ORDER BY total_value_usd DESC, shipment_count DESC, td.buyer_company ASC
    LIMIT 10

Rule
    Only a query that is nothing else than this list is rewritten: one table, one company / country / port column, total
    value and number of shipments, the highest value first. Anything more (a CTE, a join, HAVING, a share, a growth, a
    quantity, another order) stays exactly as the AI wrote it. The filters are only put in order, never changed.

    top_list(sql)   -> the query in the fixed format, or the same query

Env
    TOP_LIST_FORMAT   (default: 1)   0 = the SQL stays as the AI wrote it
"""

from __future__ import annotations

import datetime
import os
import re
from typing import List, Optional, Tuple

TOP_LIST_FORMAT = (os.getenv("TOP_LIST_FORMAT") or "1").strip() != "0"

_NAMES = ("buyer_company", "seller_company", "buyer_country", "seller_country", "port_of_origin", "port_of_destination")
_TEXT = r"'(?:[^'\\]|\\.|'')*'"
_COL = r"(?:\w+\.)?"
_VALUE = rf"(?:COALESCE|IFNULL) ?\( ?SUM ?\( ?{_COL}shipment_value ?\) ?, ?0(?:\.0+)? ?\)|SUM ?\( ?{_COL}shipment_value ?\)"
_COUNT = r"COUNT ?\( ?(?:\*|1) ?\)"
_AS = r"(?: (?:AS )?`?(\w+)`?)?"
_CLAUSE = re.compile(r"\b(SELECT|FROM|WHERE|GROUP BY|HAVING|QUALIFY|WINDOW|ORDER BY|LIMIT|UNION|INTERSECT|EXCEPT|OFFSET)\b", re.I)


def _clean(sql: str) -> str:
    """Without comments, and with single spaces outside texts."""
    parts = re.split(rf"({_TEXT}|--[^\n]*|/\*.*?\*/)", sql.strip().rstrip(";"), flags=re.S)
    return "".join(p if p.startswith("'") else " " if p.startswith(("--", "/*")) else re.sub(r"\s+", " ", p) for p in parts).strip()


def _mask(sql: str) -> str:
    """The same length, with the insides of texts and brackets blanked: only what stands at the top is left."""
    out, depth = [], 0
    for m in re.finditer(rf"{_TEXT}|.", sql, re.S):
        s = m.group()
        if s == ")":
            depth -= 1
        out.append(s if depth == 0 and not (len(s) > 1 or s == "'") else " " * len(s) if depth == 0 else "\x00" * len(s))
        if s == "(":
            depth += 1
        if depth < 0:
            raise ValueError("brackets")
    if depth:
        raise ValueError("brackets")
    return "".join(out)


def _split(text: str, word: str) -> List[str]:
    """Split at a comma or AND that stands at the top. The AND of BETWEEN x AND y is none."""
    mask, parts, start, between = _mask(text), [], 0, False
    pattern = r"," if word == "," else r"\bBETWEEN\b|\bAND\b"
    for m in re.finditer(pattern, mask, re.I):
        if m.group().upper() == "BETWEEN":
            between = True
        elif between and word != ",":
            between = False
        else:
            parts.append(text[start:m.start()].strip())
            start = m.end()
    return parts + [text[start:].strip()]


def _bare(text: str) -> str:
    """Without brackets around the whole, and ((x)) as (x)."""
    text = text.strip()
    while text.startswith("(") and text.endswith(")") and _mask(text).count("(") == 1 and _mask(text).rstrip("\x00").endswith(")") \
            and _mask(text)[1:-1].strip("\x00 ") == "":
        text = text[1:-1].strip()
    return text


def _tidy(text: str) -> str:
    """Double brackets inside a filter: "((a) AND ((b)))" and "(a) AND (b)" are written in one way."""
    text = _bare(text)
    out, i = [], 0
    mask = _mask(text)
    while i < len(text):
        if text[i] == "(" and mask[i] == "(":
            end = mask.index(")", i)
            inside = _tidy(text[i + 1:end])
            before = "".join(out).rstrip()
            out.append(f"({inside})")
            if not re.search(r"[\w`]$", before) or re.search(r"\b(?:AND|OR|NOT|IN)$", before, re.I):
                simple = not re.search(r"\b(?:AND|OR)\b", _mask(inside), re.I) and not re.search(r"\bIN$", before, re.I) \
                    and "," not in _mask(inside) and not re.search(r"\bNOT$", before, re.I)
                if simple:
                    out[-1] = inside
            i = end + 1
        elif text[i] == "'":
            m = re.compile(_TEXT, re.S).match(text, i)
            out.append(m.group())
            i = m.end()
        else:
            out.append(text[i])
            i += 1
    return _bare(re.sub(r"\s+$", "", "".join(out)))


def _period(filters: List[str]) -> Tuple[Optional[str], List[str]]:
    """shipping_date >= a AND shipping_date < b, or <= b, as BETWEEN a AND b."""
    date = r"(?:DATE ?|CAST ?\( ?)?'(\d{4}-\d{2}-\d{2})'(?: AS DATE ?\))?"
    col = rf"({_COL}shipping_date)"
    low = high = name = None
    rest, seen = [], []
    for f in filters:
        both = re.fullmatch(rf"{col} BETWEEN {date} AND {date}", f, re.I)
        one = re.fullmatch(rf"{col} ?(>=|<=|<) ?{date}", f, re.I)
        if both and not (low or high):
            name, low, high = both[1], both[2], both[3]
        elif one and one[2] == ">=" and not low:
            name, low = one[1], one[3]
        elif one and one[2] != ">=" and not high:
            name, high = one[1], one[3]
            if one[2] == "<":
                high = (datetime.date.fromisoformat(high) - datetime.timedelta(days=1)).isoformat()
        else:
            rest.append(f)
            continue
        seen.append(f)
    if not (low and high):
        return None, filters
    return f"{name} BETWEEN '{low}' AND '{high}'", rest


def _place(f: str) -> int:
    low = f.lower()
    if "shipping_date" in low:
        return 0
    if "product_description" in low or "hs_code" in low:
        return 1
    if re.search(r"_country|country_of", low):
        return 2
    return 3 if "_company" not in low else 4


def _written(sql: str) -> Optional[str]:
    text = _clean(sql)
    mask = _mask(text)
    found = [(m.group(1).upper(), m.start(), m.end()) for m in _CLAUSE.finditer(mask)]
    if [name for name, _, _ in found] != ["SELECT", "FROM", "WHERE", "GROUP BY", "ORDER BY", "LIMIT"] or found[0][1] != 0:
        return None
    ends = [start for _, start, _ in found[1:]] + [len(text)]
    shown, table, where, group, order, limit = (text[end:stop].strip() for (_, _, end), stop in zip(found, ends))

    read = re.fullmatch(r"([\w`.]+?)(?: (?:AS )?(\w+))?", table, re.I)
    name = re.fullmatch(rf"(\w+\.)?`?({'|'.join(_NAMES)})`?", group, re.I)
    if not read or not name or not re.fullmatch(r"\d+", limit):
        return None
    column = name[2].lower()
    value = count = company = None
    for item in _split(shown, ","):
        if m := re.fullmatch(rf"{_COL}`?{column}`?{_AS}", item, re.I):
            company = m[1] or column
        elif m := re.fullmatch(rf"(?:{_VALUE}){_AS}", item, re.I):
            value = m[1] or ""
        elif m := re.fullmatch(rf"{_COUNT}{_AS}", item, re.I):
            count = m[1] or ""
        elif not re.fullmatch(rf"(?:ROW_NUMBER|RANK|DENSE_RANK) ?\( ?\) ?OVER ?\( ?ORDER BY (?:{_VALUE}) DESC\b[^)]*(?:\([^)]*\)[^)]*)*\){_AS}", item, re.I):
            return None
    if company is None or value is None:
        return None
    keys = _split(order, ",")
    first = rf"(?:{re.escape(value)}|{_VALUE}) DESC(?: NULLS LAST)?" if value else rf"(?:{_VALUE}) DESC(?: NULLS LAST)?"
    ties = [rf"(?:{re.escape(count)}|{_COUNT}) DESC" if count else rf"{_COUNT} DESC", rf"(?:{re.escape(company)}|{_COL}{column})(?: ASC)?"]
    if not re.fullmatch(first, keys[0], re.I) or not all(any(re.fullmatch(t, k, re.I) for t in ties) for k in keys[1:]):
        return None

    td = f"{read[2]}." if read[2] else name[1] or ""
    filters = [_tidy(f) for f in _split(_bare(where), "AND")]
    if re.search(r"\bOR\b", _mask(_bare(where)), re.I):
        return None
    filters = [re.sub(rf"^({_COL}\w+) IN \(({_TEXT})\)$", r"\1 = \2", f, flags=re.I) for f in filters]
    period, filters = _period(filters)
    known = re.compile(rf"{_COL}{column} (?:IS NOT NULL|(?:<>|!=) ?'')", re.I)
    filters = sorted((f for f in dict.fromkeys(filters) if not known.fullmatch(f)), key=lambda f: (_place(f), f.lower() if _place(f) != 1 else ""))
    filters = [f"({f})" if re.search(r"\b(?:AND|OR)\b", _mask(f), re.I) and not re.search(r"\bBETWEEN\b", _mask(f), re.I) else f for f in filters]
    filters = ([period] if period else []) + filters + [f"{td}{column} IS NOT NULL", f"{td}{column} <> ''"]
    return (f"SELECT\n    {td}{column},\n    COALESCE(SUM({td}shipment_value), 0) AS total_value_usd,\n    COUNT(*) AS shipment_count\n"
            f"FROM {table}\nWHERE " + "\n  AND ".join(filters)
            + f"\nGROUP BY {td}{column}\nORDER BY total_value_usd DESC, shipment_count DESC, {td}{column} ASC\nLIMIT {limit}")


def top_list(sql: str) -> str:
    if not TOP_LIST_FORMAT or not sql:
        return sql
    try:
        return _written(sql) or sql
    except Exception as exc:            # the query of the AI is right too, only in its own style
        print(f"[TOP LIST FORMAT] skipped: {type(exc).__name__}: {exc}")
        return sql