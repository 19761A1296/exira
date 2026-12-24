# trade_decision/comtrade/comtrade_ref.py
"""
comtrade pre-check: standard SQL + reference data, run BEFORE Prompt A.

    final query (+ HS contract from the HS layer)
        │
        ▼
    5. REFERENCE CACHE   comtrade_ref_cache.json, younger than COMTRADE_REF_REFRESH_DAYS?
                         yes → read the file (no SQL)
                         no  → S1 + S2 on VeloDB → rewrite the file
                               (VeloDB fails → keep using the old file)
    6. ENTITY EXTRACT    one small LLM call: countries in the query → exact ref_country
                         name + role (reporter / partner / both); quantity question?
                         unit asked; years
    7. COUNTRY CODES     Python, no SQL
                           reporter → codes with is_reporter = 1   (Norway 579, Switzerland 757)
                           partner  → codes with is_partner  = 1   (Norway 578+579, Switzerland 756+757)
                         a name the user already picked in this session (user_picks) is reused
    7b. UNRESOLVED       a name still not in the table gets up to 3 close cache names
                         (difflib spelling + word match, no LLM, no SQL) → trace["unresolved"].
                         The stateful route asks the user to pick one before Proceed;
                         the stateless route lists it as Unresolved in the contract and
                         Prompt A returns no rows for it (it never guesses a code)
    8. UNIT CHECK S8     quantity / unit-value questions only: units reported for
                         reporter + HS + year(s), most used first
    9. CONTRACT          SYSTEM_RESOLVED_ENTITY_CONTRACT appended to the query for Prompt A:
                         country codes + group/area codes (kind <> 'country') to exclude
   10. NAME ENRICH       after VeloDB, before Prompt C: every *reporter_code / *partner_code /
                         *country_code column gets a *_name column, every *qty_unit_code a
                         *qty_unit_label column, from this same cache (SQL never joins
                         ref_country / ref_qty_unit)

Standard SQL
    S1  SELECT country_code, name, kind, is_reporter, is_partner FROM ref_country (monthly, cached)
    S2  SELECT qty_unit_code, abbr, description FROM ref_qty_unit                 (monthly, cached)
    S8  units reported for reporter + HS + year                                   (per quantity question)

Never raises: on any failure the query goes to Prompt A without the contract, exactly
as before.

CLI (from the project root):
    python -m trade_decision.comtrade.comtrade_ref --refresh          # reload the cache file now
    python -m trade_decision.comtrade.comtrade_ref --show             # cache summary
    python -m trade_decision.comtrade.comtrade_ref -q "question"      # run the pre-check only
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# =========================================================
# CONFIG
# =========================================================
BASE_DIR = Path(__file__).resolve().parent
CACHE_PATH = Path(os.getenv("COMTRADE_REF_CACHE_PATH") or (BASE_DIR / "comtrade_ref_cache.json"))
REFRESH_DAYS = float(os.getenv("COMTRADE_REF_REFRESH_DAYS", "30"))
ENTITY_MAX_TOKENS = int(os.getenv("COMTRADE_ENTITY_MAX_TOKENS", "2500"))
UNIT_CHECK_MAX_UNITS = 5
BASE_YEAR = datetime.date.today().year
from trade_decision.evidence_quality import contract_hs_codes

ENTITY_CONTRACT_HEADER = "SYSTEM_RESOLVED_ENTITY_CONTRACT"

# Standard SQL (the comtrade connection already selects the database).
S1_COUNTRIES_SQL = "SELECT country_code, name, kind, is_reporter, is_partner FROM ref_country"
S2_UNITS_SQL = "SELECT qty_unit_code, abbr, description FROM ref_qty_unit"

_lock = threading.Lock()
_memory: Dict[str, Any] = {"data": None, "loaded_from_mtime": None}


def _entity_model() -> str:
    return (os.getenv("COMTRADE_ENTITY_MODEL") or os.getenv("COMTRADE_MODEL")
            or os.getenv("GEMINI_MODEL") or "google/gemini-2.5-flash").strip()


# =========================================================
# 5. REFERENCE CACHE (file, refreshed monthly)
# =========================================================
def _age_days(data: Dict[str, Any]) -> float:
    try:
        ts = datetime.datetime.fromisoformat(str(data.get("refreshed_at")))
        return (datetime.datetime.now() - ts).total_seconds() / 86400.0
    except Exception:
        return float("inf")


def _read_file() -> Optional[Dict[str, Any]]:
    try:
        if not CACHE_PATH.exists():
            return None
        mtime = CACHE_PATH.stat().st_mtime
        if _memory["data"] is not None and _memory["loaded_from_mtime"] == mtime:
            return _memory["data"]
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not data.get("countries"):
            return None
        _memory.update(data=data, loaded_from_mtime=mtime)
        return data
    except Exception:
        return None


def _to_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def refresh(run_sql: Callable) -> Dict[str, Any]:
    """Run S1 + S2 on VeloDB and rewrite the cache file. Raises on failure."""
    ok, rows, _, err = run_sql(S1_COUNTRIES_SQL)
    if not ok or not rows:
        raise RuntimeError(f"S1 ref_country failed: {err or 'no rows'}")
    countries = []
    for r in rows:
        code = _to_int(r.get("country_code"))
        name = str(r.get("name") or "").strip()
        if code is None or not name:
            continue
        countries.append({"code": code, "name": name, "kind": str(r.get("kind") or "").strip(),
                          "is_reporter": 1 if _to_int(r.get("is_reporter")) == 1 else 0,
                          "is_partner": 1 if _to_int(r.get("is_partner")) == 1 else 0})

    ok, urows, _, err = run_sql(S2_UNITS_SQL)
    units = []
    if ok:
        for r in urows:
            code = _to_int(r.get("qty_unit_code"))
            if code is not None:
                units.append({"code": code, "abbr": str(r.get("abbr") or "").strip(),
                              "description": str(r.get("description") or "").strip()})

    data = {
        "refreshed_at": datetime.datetime.now().replace(microsecond=0).isoformat(),
        "source": "VeloDB comtrade.ref_country + comtrade.ref_qty_unit",
        "countries": sorted(countries, key=lambda c: (c["name"].upper(), c["code"])),
        "qty_units": sorted(units, key=lambda u: u["code"]),
    }
    tmp = CACHE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, CACHE_PATH)
    _memory.update(data=data, loaded_from_mtime=CACHE_PATH.stat().st_mtime)
    return data


def _has_kind(data: Dict[str, Any]) -> bool:
    """Older cache files were written before `kind` was loaded; they are refreshed once."""
    return any("kind" in c for c in data.get("countries") or [])


def load_reference(run_sql: Callable) -> Tuple[Optional[Dict[str, Any]], str]:
    """(reference data, how it was loaded). File first; VeloDB only when the file is missing
    or older than REFRESH_DAYS; on a failed refresh the old file keeps working."""
    with _lock:
        data = _read_file()
        if data is not None and _age_days(data) < REFRESH_DAYS and _has_kind(data):
            return data, f"file, refreshed {str(data.get('refreshed_at'))[:10]}"
        try:
            fresh = refresh(run_sql)
            return fresh, "refreshed from VeloDB"
        except Exception as exc:
            if data is not None:
                return data, f"file (refresh failed, kept old copy: {str(exc)[:120]})"
            return None, f"no reference data: {str(exc)[:200]}"


# =========================================================
# COUNTRY INDEX
# =========================================================
def country_index(data: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """UPPER(name) → {"name", "reporter": [codes with is_reporter=1], "partner": [...]}.
    A name with two codes (Norway, Switzerland) collects both."""
    index: Dict[str, Dict[str, Any]] = {}
    for c in data.get("countries") or []:
        key = c["name"].upper()
        entry = index.setdefault(key, {"name": c["name"], "reporter": [], "partner": [], "all": []})
        entry["all"].append(c["code"])
        if c.get("is_reporter"):
            entry["reporter"].append(c["code"])
        if c.get("is_partner"):
            entry["partner"].append(c["code"])
    for entry in index.values():
        for k in ("reporter", "partner", "all"):
            entry[k] = sorted(set(entry[k]))
    return index


# =========================================================
# 6. ENTITY EXTRACT (one small LLM call)
# =========================================================
ENTITY_PROMPT = """You prepare a country-level trade question (UN Comtrade data) for SQL generation.

1) COUNTRIES
For every country the question names, give the EXACT name from COUNTRY NAMES below and its role:
- reporter = the country whose exports/imports are measured
             ("India's exports", "exports from India", "India imports", "top markets for India")
- partner  = the country it trades with ("exports TO Germany", "imports FROM Brazil",
             "suppliers to India" -> India is reporter, the suppliers are partners)
- both     = the same country is reporter in one part and partner in another
             (mirror questions such as "what does China report for its imports from India":
             China both, India both)
Several countries compared side by side ("compare India and Vietnam exports") are each reporter.
Map abbreviations, short names, old names and small typos to the table name
("USA" -> the table's name for the United States, "UK", "UAE", "South Korea", "Vietnam",
"Turkey", "Brazill"). Use ONLY names from the list. If a country truly is not in the list,
put it in "not_found" with the user's wording and its role. "World", "globally", "all countries" are NOT countries: set world = true.
Do not list regions or groups unless their exact name is in the list.

2) QUANTITY
quantity_question = true only when the question asks for quantity in a unit (tonnes, kg,
litres, pieces, units, items, volume) or a price/unit value per unit (per kg, per litre, per piece).
Plain trade value (USD) or growth/ranking by value -> false.
unit_asked = the unit wording the user wrote ("tonnes", "litres"), else null.

3) YEARS
Return only explicit calendar years in the question. Leave years empty for relative/latest periods; the SQL engine resolves them from runtime availability.
4) PRODUCT SCOPE
product_scope_type = SPECIFIC if the question refers to a named product, HS code, a previously discovered product, or the user's product. ALL_PRODUCTS only for explicit all merchandise or an unqualified country/flow total. DISCOVERY for rankings across product categories. Never call a named product ALL_PRODUCTS.

COUNTRY NAMES (exact table names):
{names}

QUESTION:
{question}

Return ONLY this JSON:
{{"countries": [{{"as_written": "...", "table_name": "...", "role": "reporter|partner|both"}}],
  "not_found": [{{"as_written": "...", "role": "reporter|partner|both"}}], "world": false, "quantity_question": false, "unit_asked": null,
  "years": [], "product_scope_type": "SPECIFIC|ALL_PRODUCTS|DISCOVERY"}}
"""


def _parse_json(raw: str) -> Dict[str, Any]:
    s = (raw or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.IGNORECASE).strip()
    try:
        return json.loads(s)
    except Exception:
        m = re.search(r"(?s)\{.*\}", s)
        if m:
            return json.loads(m.group(0))
    raise ValueError("entity extractor did not return JSON")


def _not_found_items(raw: Any) -> List[Dict[str, str]]:
    """not_found as [{"as_written", "role"}]; plain strings (older output) get role reporter."""
    out: List[Dict[str, str]] = []
    for item in raw or []:
        if isinstance(item, dict):
            text = str(item.get("as_written") or "").strip()
            role = str(item.get("role") or "reporter").strip().lower()
        else:
            text, role = str(item or "").strip(), "reporter"
        if text:
            out.append({"as_written": text, "role": role if role in ("reporter", "partner", "both") else "reporter"})
    return out


def extract_entities(question: str, names: List[str], call_llm: Callable) -> Dict[str, Any]:
    prompt = ENTITY_PROMPT.format(names="; ".join(names), question=question)
    raw = call_llm(prompt, max_tokens=ENTITY_MAX_TOKENS, temperature=0.0, model=_entity_model())
    data = _parse_json(raw)
    years = []
    for y in data.get("years") or []:
        y = _to_int(y)
        if y and 1900 < y <= BASE_YEAR + 5:
            years.append(y)
    return {
        "countries": [c for c in data.get("countries") or [] if isinstance(c, dict)],
        "not_found": _not_found_items(data.get("not_found")),
        "world": bool(data.get("world")),
        "quantity_question": bool(data.get("quantity_question")),
        "unit_asked": (str(data.get("unit_asked")).strip() or None) if data.get("unit_asked") else None,
        "years": sorted(set(years)),
        "product_scope_type": str(data.get("product_scope_type") or "").upper(),
    }


# =========================================================
# 7. COUNTRY CODES (Python)
# =========================================================
def norm_name(text: str) -> str:
    """Uppercase, letters/digits only, single spaces: "Côte d'Ivoire" → "CÔTE D IVOIRE"."""
    return " ".join(re.sub(r"[^\w]+", " ", str(text or "").upper()).split())


def map_countries(extracted: Dict[str, Any], index: Dict[str, Dict[str, Any]],
                  user_picks: Optional[Dict[str, str]] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, str]]]:
    """Resolved countries [{name, as_written, role, reporter_codes, partner_codes}] and
    unresolved [{as_written, role}]. user_picks: norm_name(user wording) → table name the
    user picked earlier in this session; reused before anything is left unresolved."""
    picks = {norm_name(k): v for k, v in (user_picks or {}).items()}
    resolved: Dict[str, Dict[str, Any]] = {}
    left: List[Dict[str, str]] = []

    def add(entry: Dict[str, Any], as_written: str, role: str) -> None:
        cur = resolved.setdefault(entry["name"].upper(), {
            "name": entry["name"], "as_written": as_written or entry["name"],
            "roles": set(), "reporter_codes": entry["reporter"], "partner_codes": entry["partner"],
        })
        cur["roles"] |= {"reporter", "partner"} if role == "both" else {role}

    def place(as_written: str, table_name: str, role: str) -> None:
        entry = index.get(table_name.upper()) if table_name else None
        if entry is None:
            picked = picks.get(norm_name(as_written))
            entry = index.get(picked.upper()) if picked else None
        if entry is None:
            left.append({"as_written": as_written or table_name, "role": role})
        else:
            add(entry, as_written, role)

    for c in extracted.get("countries") or []:
        role = str(c.get("role") or "reporter").strip().lower()
        if role not in ("reporter", "partner", "both"):
            role = "reporter"
        place(str(c.get("as_written") or "").strip(), str(c.get("table_name") or "").strip(), role)
    for item in extracted.get("not_found") or []:
        place(item["as_written"], "", item["role"])

    out = []
    for cur in resolved.values():
        roles = cur.pop("roles")
        cur["role"] = "both" if roles == {"reporter", "partner"} else next(iter(roles))
        out.append(cur)
    seen, unresolved = set(), []
    for item in left:
        key = norm_name(item["as_written"])
        if key and key not in seen:
            seen.add(key)
            unresolved.append(item)
    return out, unresolved


# =========================================================
# 7b. UNRESOLVED NAMES → CLOSE CACHE NAMES (Python, no LLM, no SQL)
# =========================================================
SUGGEST_LIMIT = 3
SUGGEST_CUTOFF = 0.75       # difflib spelling similarity for "did you mean"
WORD_CUTOFF = 0.9           # a user word this close to a word of a name counts as that word
PICK_AUTO_CUTOFF = 0.85     # a typed reply this close to one name is taken as that name
_STOP_WORDS = {"THE", "OF", "AND", "REP", "REPUBLIC", "DEM", "ISLANDS", "IS", "ST", "SAINT", "NES", "OTHER"}


def suggest_countries(text: str, index: Dict[str, Dict[str, Any]], limit: int = SUGGEST_LIMIT) -> List[str]:
    """Up to `limit` cache names closest to the user's wording, best first.
    Names sharing a word with the wording win ("Korea" → North Korea, South Korea); only
    when no name shares a word, close spellings are offered ("Brazill" → Brazil)."""
    target = norm_name(text)
    if not target:
        return []
    words = [w for w in target.split() if len(w) >= 3 and w not in _STOP_WORDS]
    word_hits: List[Tuple[float, str]] = []
    spelling: List[Tuple[float, str]] = []
    for entry in index.values():
        cand = norm_name(entry["name"])
        ratio = difflib.SequenceMatcher(None, target, cand).ratio()
        cand_words = cand.split()
        if words and all(w in cand_words or difflib.get_close_matches(w, cand_words, n=1, cutoff=WORD_CUTOFF)
                         for w in words):
            word_hits.append((ratio, entry["name"]))
        elif ratio >= SUGGEST_CUTOFF:
            spelling.append((ratio, entry["name"]))
    scored = word_hits or spelling
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [name for _, name in scored[:limit]]


def resolve_pick(reply: str, candidates: List[str], index: Dict[str, Dict[str, Any]]) -> Optional[str]:
    """Table name the user's reply points to, or None.
    Accepts an option number ("1"), a candidate or any table name (any case), or a reply
    that is clearly one name (spelling ratio >= PICK_AUTO_CUTOFF, single best)."""
    reply_n = norm_name(reply)
    if not reply_n:
        return None
    if reply_n.isdigit() and 1 <= int(reply_n) <= len(candidates):
        return candidates[int(reply_n) - 1]
    names = {norm_name(e["name"]): e["name"] for e in index.values()}
    if reply_n in names:
        return names[reply_n]
    for cand in candidates:
        if norm_name(cand) in reply_n:      # "yes, Rep. of Korea" / "I meant Rep. of Korea"
            return cand
    scored = sorted(((difflib.SequenceMatcher(None, reply_n, n).ratio(), name) for n, name in names.items()),
                    reverse=True)
    if scored and scored[0][0] >= PICK_AUTO_CUTOFF and (len(scored) == 1 or scored[1][0] < scored[0][0]):
        return scored[0][1]
    return None


def country_question(item: Dict[str, Any]) -> str:
    """The clarification shown for one unresolved country."""
    name = item.get("as_written") or "that country"
    cands = item.get("candidates") or []
    if cands:
        return f"I couldn't find \"{name}\" in our trade data. Did you mean: " + "; ".join(cands) + "?"
    return (f"I couldn't find \"{name}\" in our trade data. Please type the country name again "
            "(for example its full official name).")


# =========================================================
# 8. UNIT CHECK S8 (quantity / unit-value questions only)
# =========================================================
_HS_IN_TEXT = re.compile(r"(?i)\bHS\s*(?:codes?)?\s*[:#]?\s*((?:\d{2,6})(?:\s*(?:,|/|and|&)\s*\d{2,6})*)")


def hs_codes_in(text: str) -> List[str]:
    return contract_hs_codes(text)


def build_unit_sql(reporter_codes: List[int], hs_codes: List[str], years: List[int]) -> str:
    reporter_filter = (f"\n  AND td.reporter_code IN ({', '.join(str(c) for c in reporter_codes)})"
                       if reporter_codes else "")
    hs_list = ", ".join(f"'{c}'" for c in hs_codes)
    year_list = ", ".join(str(y) for y in years)
    return f"""
SELECT td.qty_unit_code AS qty_unit_code, COUNT(*) AS row_count
FROM comtrade_yearly td
WHERE td.ref_year IN ({year_list})
  AND td.ref_month = 52{reporter_filter}
  AND td.cmd_code IN ({hs_list})
  AND td.customs_code = 'C00'
  AND td.partner2_code = 0
  AND td.mot_code = 0
  AND td.qty > 0
  AND td.qty_unit_code IS NOT NULL
GROUP BY td.qty_unit_code
ORDER BY row_count DESC
""".strip()


_UNIT_WORDS = [
    (("tonne", "ton", "kg", "kilo", "weight", "mt"), ("kg", "weight", "kilogram")),
    (("litre", "liter", "ltr"), ("l", "litre", "liter", "volume")),
    (("piece", "pcs", "item", "unit", "number", "nos", "count"), ("u", "number", "item", "unit")),
    (("pair",), ("2u", "pair")),
    (("square", "m2", "sqm"), ("m²", "m2", "square")),
    (("cubic", "m3"), ("m³", "m3", "cubic")),
    (("carat",), ("carat",)),
]


def _unit_matches(unit_asked: Optional[str], unit: Dict[str, Any]) -> bool:
    if not unit_asked:
        return False
    asked = unit_asked.lower()
    label = f"{unit.get('abbr', '')} {unit.get('description', '')}".lower()
    for asked_words, label_words in _UNIT_WORDS:
        if any(w in asked for w in asked_words):
            return any(re.search(rf"(^|\W){re.escape(w)}($|\W)", label) for w in label_words)
    return asked in label


def unit_check(run_sql: Callable, data: Dict[str, Any], reporter_codes: List[int], hs_codes: List[str],
               years: List[int], unit_asked: Optional[str]) -> Dict[str, Any]:
    sql = build_unit_sql(reporter_codes, hs_codes, years)
    ok, rows, _, err = run_sql(sql)
    out: Dict[str, Any] = {"sql": sql, "ok": ok, "error": err or None, "units": []}
    if not ok:
        return out
    labels = {u["code"]: u for u in data.get("qty_units") or []}
    for r in rows[:UNIT_CHECK_MAX_UNITS]:
        code = _to_int(r.get("qty_unit_code"))
        if code is None:
            continue
        info = labels.get(code, {})
        unit = {"code": code, "abbr": info.get("abbr") or "", "description": info.get("description") or "",
                "rows": _to_int(r.get("row_count")) or 0}
        unit["requested"] = _unit_matches(unit_asked, unit)
        out["units"].append(unit)
    if out["units"] and not any(u["requested"] for u in out["units"]):
        out["units"][0]["most_used"] = True
    return out


# =========================================================
# 9. CONTRACT
# =========================================================
def _filter(column: str, codes: List[int]) -> str:
    if len(codes) == 1:
        return f"{column} = {codes[0]}"
    return f"{column} IN ({', '.join(str(c) for c in codes)})"


def group_codes(data: Optional[Dict[str, Any]]) -> List[int]:
    """Codes that are groups/areas, not individual countries (kind <> 'country'), World (0)
    excluded. Empty when the cache has no kind (then no exclusion is sent)."""
    codes = set()
    for c in (data or {}).get("countries") or []:
        kind = str(c.get("kind") or "").strip().lower()
        if kind and kind != "country" and c.get("code") not in (None, 0):
            codes.add(c["code"])
    return sorted(codes)


def build_contract(countries: List[Dict[str, Any]], world: bool, units: Optional[Dict[str, Any]],
                   unit_asked: Optional[str], hs_codes: List[str], years: List[int],
                   unresolved: Optional[List[Dict[str, Any]]] = None,
                   groups: Optional[List[int]] = None) -> str:
    lines: List[str] = []
    for c in countries:
        if c["role"] in ("reporter", "both"):
            if c["reporter_codes"]:
                lines.append(f"  {c['name']} as reporter → {_filter('reporter_code', c['reporter_codes'])}")
            else:
                lines.append(f"  {c['name']} as reporter → not a reporting country in this data (no reporter rows)")
        if c["role"] in ("partner", "both") and c["partner_codes"]:
            extra = ("   (one country, two codes: filter with IN, treat as one entity)"
                     if len(c["partner_codes"]) > 1 else "")
            lines.append(f"  {c['name']} as partner → {_filter('partner_code', c['partner_codes'])}{extra}")
    if world:
        lines.append("  World (all partners combined) → partner_code = 0")
    for u in unresolved or []:
        lines.append(f"  Unresolved: \"{u['as_written']}\" as {u['role']} → not in reference data; "
                     "do not guess a code (use -1, returns no rows)")
    unit_lines: List[str] = []
    if units and units.get("units"):
        scope = f"HS {', '.join(hs_codes)}, {', '.join(str(y) for y in years)}"
        unit_lines.append(f"Units reported ({scope}), most used first:")
        for u in units["units"]:
            label = u["abbr"] or u["description"] or "unit"
            mark = ""
            if u.get("requested"):
                mark = f"   ← requested by the user (\"{unit_asked}\")"
            elif u.get("most_used"):
                mark = "   ← most used (no unit requested or no match)"
            unit_lines.append(f"  {label} (qty_unit_code {u['code']}): {u['rows']} rows{mark}")
    if not lines and not unit_lines and not groups:
        return ""
    out = [f"{ENTITY_CONTRACT_HEADER} (AUTHORITATIVE; INTERNAL)"]
    if lines:
        out.append("Countries (use these integer codes directly; never look up a country code):")
        out.extend(lines)
    out.extend(unit_lines)
    if groups:
        named = {code for c in countries for code in (c["reporter_codes"] + c["partner_codes"])}
        excl = [g for g in groups if g not in named]
        if excl:
            out.append("Group/area codes (not individual countries): when ranking, counting or summing "
                       "reporters or partners, exclude them with reporter_code / partner_code NOT IN ("
                       + ", ".join(str(g) for g in excl) + ")")
    return "\n".join(out)


# =========================================================
# 10. NAME ENRICH (after VeloDB, before Prompt C; Python, same cache)
# =========================================================
_COUNTRY_CODE_COL = re.compile(r"(?:^|_)(?:reporter|partner|country)_code$", re.IGNORECASE)
_UNIT_CODE_COL = re.compile(r"(?:^|_)qty_unit_code$", re.IGNORECASE)


def _name_maps(data: Optional[Dict[str, Any]]) -> Tuple[Dict[int, str], Dict[int, str]]:
    countries: Dict[int, str] = {}
    for c in (data or {}).get("countries") or []:
        countries.setdefault(c["code"], c["name"])        # 756 and 757 both → Switzerland
    units = {u["code"]: (u.get("abbr") or u.get("description") or "") for u in (data or {}).get("qty_units") or []}
    return countries, units


def enrich_rows(rows: List[Dict[str, Any]], cols: List[str],
                run_sql: Callable) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Add a readable column next to every code column, from the reference cache:
         partner_code → partner_name, top_partner_code → top_partner_name,
         market_country_code → market_country_name, qty_unit_code → qty_unit_label.
       0 → "World". A code missing from the cache triggers one cache refresh; still missing →
       "Unknown (code N)". A name column the SQL already returned is left as it is.
       Never raises: on any failure the rows come back unchanged."""
    try:
        cols = list(cols or [])
        country_cols = [c for c in cols if _COUNTRY_CODE_COL.search(c)]
        unit_cols = [c for c in cols if _UNIT_CODE_COL.search(c)]
        if not rows or not (country_cols or unit_cols):
            return rows, cols
        data, _ = load_reference(run_sql)
        countries, units = _name_maps(data)

        wanted = {_to_int(r.get(c)) for r in rows for c in country_cols} - {None, 0}
        if wanted - set(countries):
            try:
                with _lock:
                    data = refresh(run_sql)
                countries, units = _name_maps(data)
            except Exception:
                pass

        def country_name(v: Any) -> Optional[str]:
            code = _to_int(v)
            if code is None:
                return None
            return "World" if code == 0 else countries.get(code, f"Unknown (code {code})")

        def unit_label(v: Any) -> Optional[str]:
            code = _to_int(v)
            if code is None:
                return None
            return units.get(code) or f"Unit {code}"

        added: Dict[str, Tuple[str, Callable]] = {}
        for c in country_cols:
            added[c] = (c[: -len("_code")] + "_name", country_name)
        for c in unit_cols:
            added[c] = (c[: -len("_code")] + "_label", unit_label)
        added = {c: v for c, v in added.items() if v[0] not in cols}
        if not added:
            return rows, cols

        new_cols: List[str] = []
        for c in cols:
            new_cols.append(c)
            if c in added:
                new_cols.append(added[c][0])
        new_rows = []
        for r in rows:
            out = {}
            for c in new_cols:
                if c in r:
                    out[c] = r[c]
                else:
                    src = next(k for k, v in added.items() if v[0] == c)
                    out[c] = added[src][1](r.get(src))
            for k, v in r.items():          # keep any key not listed in cols
                out.setdefault(k, v)
            new_rows.append(out)
        return new_rows, new_cols
    except Exception:
        return rows, cols


# =========================================================
# PUBLIC: run the whole pre-check
# =========================================================
def precheck(query: str, run_sql: Callable, call_llm: Callable,
             user_picks: Optional[Dict[str, str]] = None) -> Tuple[str, Dict[str, Any]]:
    """(contract text, trace). Contract is "" when nothing could be resolved. Never raises.
    trace["unresolved"] = [{"as_written", "role", "candidates"}] for names not in the table
    (after user_picks); the caller decides whether to ask the user before Prompt A."""
    started = time.time()
    trace: Dict[str, Any] = {"cache": None, "countries": [], "unresolved": [], "left_to_prompt_a": [],
                             "unit_check": None}
    try:
        data, how = load_reference(run_sql)
        trace["cache"] = how
        if not data:
            return "", trace

        index = country_index(data)
        names = sorted({e["name"] for e in index.values()})
        ext = extract_entities(query, names, call_llm)
        trace["extracted"] = ext

        countries, unresolved = map_countries(ext, index, user_picks)
        for item in unresolved:
            item["candidates"] = suggest_countries(item["as_written"], index)
        left = [u["as_written"] for u in unresolved]
        trace["countries"] = [{"name": c["name"], "role": c["role"],
                               "reporter_codes": c["reporter_codes"] if c["role"] != "partner" else [],
                               "partner_codes": c["partner_codes"] if c["role"] != "reporter" else []}
                              for c in countries]
        trace["unresolved"] = unresolved
        trace["left_to_prompt_a"] = left

        units = None
        hs_codes = hs_codes_in(query)
        if ext["quantity_question"] and hs_codes and ext["years"]:
            reporter_codes = sorted({code for c in countries if c["role"] in ("reporter", "both")
                                     for code in c["reporter_codes"]})
            units = unit_check(run_sql, data, reporter_codes, hs_codes, ext["years"], ext["unit_asked"])
            trace["unit_check"] = {k: units.get(k) for k in ("ok", "error", "units", "sql")}
        elif ext["quantity_question"]:
            trace["unit_check"] = {"skipped": "unit scope requires resolved HS and explicit year; resolve exact period and unit in SQL"}

        contract = build_contract(countries, ext["world"], units, ext["unit_asked"], hs_codes, ext["years"],
                                  unresolved, group_codes(data))
        trace["contract"] = contract
        return contract, trace
    except Exception as exc:
        trace["error"] = f"{type(exc).__name__}: {exc}"
        return "", trace
    finally:
        trace["elapsed_ms"] = int((time.time() - started) * 1000)


# =========================================================
# CLI
# =========================================================
def main() -> None:
    from trade_decision.comtrade import comtrade_tool as ct

    ap = argparse.ArgumentParser(description="comtrade reference cache / pre-check")
    ap.add_argument("--refresh", action="store_true", help="reload the cache file from VeloDB now")
    ap.add_argument("--show", action="store_true", help="print a summary of the cache file")
    ap.add_argument("-q", "--question", help="run the pre-check for this question")
    args = ap.parse_args()

    if args.refresh:
        data = refresh(ct.run_sql)
        print(f"Refreshed {CACHE_PATH}: {len(data['countries'])} country rows, {len(data['qty_units'])} units")
    if args.show:
        data = _read_file()
        if not data:
            print(f"No cache file at {CACHE_PATH}")
        else:
            multi = {k: v for k, v in country_index(data).items() if len(v["all"]) > 1}
            print(f"{CACHE_PATH}\nrefreshed_at: {data['refreshed_at']}  (age {_age_days(data):.1f} days)")
            print(f"countries: {len(data['countries'])} rows, units: {len(data['qty_units'])}")
            for v in multi.values():
                print(f"  {v['name']}: reporter {v['reporter']}  partner {v['partner']}")
    if args.question:
        contract, trace = precheck(args.question, ct.run_sql, ct.call_llm)
        print(json.dumps({k: v for k, v in trace.items() if k != "contract"}, indent=2, default=str))
        print("\n" + (contract or "(no contract)"))
    if not (args.refresh or args.show or args.question):
        ap.print_help()


if __name__ == "__main__":
    main()
