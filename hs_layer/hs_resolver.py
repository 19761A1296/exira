"""
HS resolution ladder (product -> HS codes). Used by hs_layer/hs_layer.py, which runs it
ABOVE the three trade routes (text2sql, comtrade, thinking).

STEP 0  parse_explicit_hs(): read every explicit HS code in the question and link it
        to its own product term. Terms are sorted into
            explicit  - has its own code        -> that code, no ladder
            wrapper   - "apple-branded electronic products" around a coded list -> ignored
            product   - no code                 -> resolution ladder
        Codes that cannot be linked are shared by the product terms without a code,
        or used as an HS-only filter when there are none.

LADDER  (per product term without a code; first hit wins)
    0. CHECKED TABLE product_codes.py: a product that stands in it always gets the same codes, without any AI.
                     In a question about the user's own trade, the codes of their profile come first, and the table
                     gives way when most of their own records that name the product are under other codes.
                     The steps below are for the words that aren't in the table.
    1. CACHE         per company + session; a term can hold several meanings
                     (apple -> fruit / electronics). Sonar picks the meaning by context;
                     the default (most records) is used when context cannot decide;
                     a meaning not in the cache sends the term down the ladder again.
    -  CAP           only the first HS_LAYER_MAX_PRODUCTS terms that still need resolving
    Steps 2 and 3 are only for questions about the user's own trade. In a question about a
    market ("rice exporters of Pakistan") the user's own codes say nothing about the codes the
    market uses: a furniture company's "rice paddle" shipments once decided what rice is.
    2. PROFILE       exact item match in the company profile
    3. COMPANY_DATA  company shipments (buyer OR seller), last HS_LOOKBACK_MONTHS months,
                     product_description MATCH_ALL -> Sonar validator keeps the codes that
                     ARE the product and groups them by meaning -> KEEP RULE in the chosen group
    4. ALL_RECORDS   same search over every company, same window -> validator -> KEEP RULE
    5. WEB           Sonar maps the product to 6-digit HS from context
    6. PICKER        HS2 domain picker (driven by hs_layer.py), only when all steps above failed

KEEP RULE  (steps 3 and 4)
    Codes are compared on their first 6 digits, which every country shares. From the most
    used code down, codes are kept until they cover HS_KEEP_SHARE_PCT of the records:
    narrow product (basmati)    -> 1 code
    wider product (tyres)       -> several 6-digit codes, at most HS_KEEP_MAX_CODES
    broad product (cotton)      -> 4-digit headings, at most HS_KEEP_MAX_HEADINGS
    still too many              -> too broad: next step; after ALL_RECORDS its biggest headings are used, and the
                                   user reads which part of the records they hold. The user isn't asked

All LLM calls here use Sonar (perplexity/sonar), and HS_SECOND_MODEL when Sonar gives no usable
answer. run_sql / call_model / save_scope /
normalize_key are passed in, so this module does not import text2sql_tool.
"""

from __future__ import annotations

import ast
import datetime
import hashlib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from hs_layer import judged_codes, product_codes

# =========================================================
# CONFIG
# =========================================================
HS_SONAR_MODEL = (os.getenv("HS_SONAR_MODEL") or "perplexity/sonar").strip()
HS_VALIDATOR_MODEL = HS_SONAR_MODEL
HS_WEB_MODEL = HS_SONAR_MODEL
HS_MEANING_MODEL = HS_SONAR_MODEL
HS_SECOND_MODEL = (os.getenv("HS_SECOND_MODEL") or os.getenv("GEMINI_MODEL") or "google/gemini-2.5-flash").strip()
HS_MEANING_MAX_TOKENS = int(os.getenv("HS_MEANING_MAX_TOKENS", "1500"))
HS_GROUP_TOP_CODES = int(os.getenv("HS_GROUP_TOP_CODES", "10"))
HS_PARALLEL_WORKERS = int(os.getenv("HS_PARALLEL_WORKERS", "5"))
HS_VALIDATOR_MAX_TOKENS = int(os.getenv("HS_VALIDATOR_MAX_TOKENS", "6000"))
HS_WEB_MAX_TOKENS = int(os.getenv("HS_WEB_MAX_TOKENS", "3500"))
HS_LAYER_MAX_PRODUCTS = int(os.getenv("HS_LAYER_MAX_PRODUCTS", "5"))
HS_COMPANY_LOOKBACK_MONTHS = int(os.getenv("HS_LOOKBACK_MONTHS") or os.getenv("HS_COMPANY_LOOKBACK_MONTHS") or "24")
HS_KEEP_SHARE_PCT = float(os.getenv("HS_KEEP_SHARE_PCT", "90"))
HS_KEEP_MAX_CODES = int(os.getenv("HS_KEEP_MAX_CODES", "20"))
HS_KEEP_MAX_HEADINGS = int(os.getenv("HS_KEEP_MAX_HEADINGS", "10"))
HS_OWN_CODE_MIN_PCT = float(os.getenv("HS_OWN_CODE_MIN_PCT", "2"))
HS_VALIDATOR_MAX_CANDIDATES = int(os.getenv("HS_VALIDATOR_MAX_CANDIDATES", "60"))
HS_CONTEXT_MAX_CHARS = 2500
HS_RETRY_WITHIN_SECONDS = 15
# How to search a product, kept with its codes: the codes that also hold other goods, the words that
# set the product apart in them, and all its codes for country statistics.
SEARCH_KEYS = ("shared_codes", "set_apart", "statistics_codes")
HS_TITLES_PATH = Path(__file__).resolve().parent / "hs_titles.tsv"

NOT_OWN_TRADE = "the question is about a market, not the user's own trade"

# session["active_focus"] keys owned by this module
TRACE_KEY = "hs_resolution_trace"
FLOW_CTX_KEY = "hs_flow_context"
CACHE_COMPANY_KEY = "product_hs_memory_company"
IGNORED_KEY = "hs_ignored_terms"
UNSCOPED_KEY = "hs_unscoped_terms"   # probe found no data: run without HS scope

# memory entry "source" values
SRC_EXPLICIT = "EXPLICIT"
SRC_PROFILE = "COMPANY_PROFILE"
SRC_COMPANY_DATA = "COMPANY_DATA_VALIDATED"
SRC_ALL_RECORDS = "ALL_RECORDS_VALIDATED"
SRC_WEB = "WEB_SONAR_HS6"
SRC_EXPLICIT_SHARED = "EXPLICIT_SHARED"
SRC_CHECKED_TABLE = "CHECKED_TABLE"
SRC_PICKER = "HS_PICKER"

SOURCE_LABELS = {
    SRC_EXPLICIT: "User-explicit HS",
    SRC_EXPLICIT_SHARED: "User-explicit HS (shared)",
    SRC_CHECKED_TABLE: "Checked product table",
    SRC_PROFILE: "Company profile",
    SRC_COMPANY_DATA: "Company data (Sonar validated)",
    SRC_ALL_RECORDS: "All records (Sonar validated)",
    SRC_WEB: "Web (Sonar, HS6)",
    SRC_PICKER: "HS domain picker",
}


# =========================================================
# SMALL HELPERS
# =========================================================
def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _digits(code: Any) -> str:
    return re.sub(r"[^0-9]", "", str(code or ""))


def _dedupe(items: List[str]) -> List[str]:
    seen, out = set(), []
    for x in items or []:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _row_get(row: Dict[str, Any], *names: str) -> Any:
    """Case-insensitive column lookup (VeloDB may return aliases in either case)."""
    lower = {str(k).lower(): v for k, v in (row or {}).items()}
    for n in names:
        if n.lower() in lower:
            return lower[n.lower()]
    return None


# def _sql_literal(value: str) -> str:
#     # MySQL-protocol engines treat backslash as an escape character too.
#     return (value or "").replace("\\", "\\\\").replace("'", "''").strip()


def _parse_json_loose(text: str) -> Dict[str, Any]:
    raw = (text or "").strip()
    raw = re.sub(r"```(?:json|JSON)?", "", raw).strip()
    try:
        return json.loads(raw)
    except Exception:
        m = re.search(r"(?s)\{.*\}", raw)
        if m:
            return json.loads(m.group(0))
    raise ValueError("model did not return JSON")


def _ask(call_model: Callable, prompt: str, max_tokens: int, model: str, key: str) -> Tuple[Dict[str, Any], str, str]:
    """The reply as JSON, the model that gave it and its text. Now and then Sonar answers with plain words after
    two seconds, although the prompt asks for JSON. Then the second model gets the same prompt."""
    error: Exception = ValueError("no model")
    for name in (model, HS_SECOND_MODEL):
        raw = ""
        try:
            raw = call_model(prompt, max_tokens, name) or ""
            data = _parse_json_loose(raw)
            found = data.get(key)
            if isinstance(found, str) or (isinstance(found, list) and all(isinstance(item, dict) for item in found)):
                return data, name, raw
            raise ValueError(f"model did not return \"{key}\"")
        except Exception as exc:
            error = exc
            print(f"[HS_LAYER] no answer from {name}: {type(exc).__name__}: {exc} {raw[:200]!r}")
    raise error


# =========================================================
# COMPANY PROFILE
# =========================================================
def _profile_obj(profile: Any) -> Any:
    """Profile may arrive as dict, JSON string, or Python-repr string."""
    if isinstance(profile, (dict, list)):
        return profile
    text = str(profile or "").strip()
    if not text:
        return None
    for loader in (json.loads, ast.literal_eval):
        try:
            return loader(text)
        except Exception:
            continue
    return text


def profile_blob(profile: Any) -> str:
    obj = _profile_obj(profile)
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    try:
        return json.dumps(obj, ensure_ascii=False, default=str)
    except Exception:
        return str(obj)


def company_name_from_profile(profile: Any) -> Optional[str]:
    """Exact company name as written in the profile's company_name field."""
    obj = _profile_obj(profile)
    if isinstance(obj, dict):
        name = obj.get("company_name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    blob = profile_blob(profile)
    m = re.search(r"""["']company_name["']\s*:\s*["']([^"']+)["']""", blob)
    return m.group(1).strip() if m else None


# Simple descriptors that do not change what the product is (user-approved list).
PROFILE_DESCRIPTORS = {"FRESH", "FROZEN", "DRIED", "DRY", "CHILLED", "RAW", "WHOLE", "ORGANIC", "NATURAL"}

_HS_IN_PROFILE_RE = re.compile(
    r"\(\s*HS(?:\s*codes?)?\s*[:#]?\s*([0-9][0-9 ,./;\-]*)\)", re.IGNORECASE
)
_PHRASE_SPLIT_RE = re.compile(
    r"""[,;:.\n\[\]{}()"]|(?<![A-Za-z])'|'(?![A-Za-z])"""
    r"""|\b(?:are|is|include|includes|including|such\s+as|like|namely)\b""",
    re.IGNORECASE,
)
_PART_SPLIT_RE = re.compile(r"\s+(?:and|&|or)\s+|/", re.IGNORECASE)


def _singular(word: str) -> str:
    w = word
    if len(w) <= 3:
        return w
    if w.endswith("IES") and len(w) > 4:
        return w[:-3] + "Y"
    if w.endswith("OES"):
        return w[:-2]
    if re.search(r"(SSES|XES|CHES|SHES|ZES)$", w):
        return w[:-2]
    if w.endswith("S") and not w.endswith("SS") and not w.endswith("US") and not w.endswith("IS"):
        return w[:-1]
    return w


def normalize_item_phrase(text: str) -> str:
    """Upper-case, drop simple descriptors, singularise each word.

    "fresh pineapples" -> "PINEAPPLE";  "cotton garments" -> "COTTON GARMENT".
    Equality on this form means the product word is never matched when it is
    only a modifier ("COTTON" != "COTTON GARMENT").
    """
    words = re.findall(r"[A-Z0-9]+(?:-[A-Z0-9]+)*", (text or "").upper())
    words = [w for w in words if w not in PROFILE_DESCRIPTORS]
    return " ".join(_singular(w) for w in words)


# Another product than the word without its S.
_OWN_PLURALS = {"GLASSES", "IRONS", "TINS", "LEADS", "SMPS", "MOPS"}         # SMP is milk powder, MOP is potash


def product_name(text: str) -> str:
    """Upper-case, each word in the singular. Nothing is dropped: frozen shrimp and dried shrimp have other codes."""
    return " ".join(w if w in _OWN_PLURALS else _singular(w) for w in re.findall(r"\w+(?:-\w+)*", (text or "").upper()))


def parse_profile_hs_items(profile: Any) -> List[Dict[str, Any]]:
    """[{phrase, norm, codes}] for every '<item> (HS ...)' in the profile."""
    blob = profile_blob(profile)
    items: List[Dict[str, Any]] = []
    for m in _HS_IN_PROFILE_RE.finditer(blob):
        # A saved profile can have codes that lost their first zero: 8044001 is 08044001. The shipment records
        # hold both forms, so both are searched.
        codes = [form for c in re.findall(r"\d{2,18}", m.group(1)) for form in (("0" + c, c) if len(c) in (5, 7, 9) else (c,))]
        if not codes:
            continue
        before = blob[max(0, m.start() - 200):m.start()]
        pieces = _PHRASE_SPLIT_RE.split(before)
        phrase = (pieces[-1] if pieces else "").strip()
        phrase = re.sub(r"(?i)^(?:and|or)\s+", "", phrase).strip()
        if not phrase:
            continue
        for part in _PART_SPLIT_RE.split(phrase):
            part = part.strip()
            norm = normalize_item_phrase(part)
            if not norm or len(norm.split()) > 6:
                continue
            items.append({"phrase": part, "norm": norm, "codes": codes})
    return items


def profile_exact_match(profile: Any, product: str) -> Optional[Dict[str, Any]]:
    target = normalize_item_phrase(product)
    if not target:
        return None
    matched = [it for it in parse_profile_hs_items(profile) if it["norm"] == target]
    if not matched:
        return None
    return {
        "phrases": _dedupe([it["phrase"] for it in matched]),
        "codes": _dedupe([c for it in matched for c in it["codes"]]),
    }


# =========================================================
# COMPANY DATA SEARCH
# =========================================================
def company_search_window(today: Optional[datetime.date] = None) -> Tuple[datetime.date, datetime.date]:
    """Rolling window of the last N completed months ending at the anchor date
    (last day of the most recently completed month)."""
    today = today or datetime.date.today()
    first_this_month = today.replace(day=1)
    anchor = first_this_month - datetime.timedelta(days=1)
    y, m = divmod(first_this_month.year * 12 + (first_this_month.month - 1) - HS_COMPANY_LOOKBACK_MONTHS, 12)
    start = datetime.date(y, m + 1, 1)
    return start, anchor


# "my rice exports", "what do we sell". "Where can we sell rice?" asks about the market.
_OWN_TRADE_RE = re.compile(
    r"\b(?:my|mine|our|ours)\b"
    r"|(?<!can )(?<!could )(?<!should )\b(?:we|i)\s+(?:\w+\s+)?(?:sell|sold|export|import|buy|bought|ship|suppl)",
    re.IGNORECASE)
_LEGAL_WORDS = {"LTD", "LIMITED", "LLC", "LLP", "INC", "CORP", "CORPORATION", "CO", "COMPANY", "PVT", "PRIVATE", "PLC",
                "JSC", "SA", "SAC", "SRL", "SPA", "BV", "AG", "GMBH", "THE", "AND"}


def is_about_own_trade(query: str, company: Optional[str]) -> bool:
    """True when the question is about the user's own company: "my", "our", or its name."""
    if _OWN_TRADE_RE.search(query or ""):
        return True
    words = lambda text: re.findall(r"[A-Z0-9]+", (text or "").upper())
    name = [w for w in words(company) if w not in _LEGAL_WORDS][:2]
    return bool(name) and f" {' '.join(name)} " in f" {' '.join(words(query))} "


def _word_forms(word: str) -> str:
    """MATS -> "MAT MATS": records write a product in the singular or the plural. SHOES can come from
    SHO or SHOE, and COOKIES from COOKY or COOKIE, so both are searched for."""
    one = _singular(word)
    if len(one) <= 2 or not one.isalpha():
        return word
    if re.search(r"[^AEIOU]Y$", one):
        many = [one[:-1] + "IES"]
    elif one.endswith("O"):             # TOMATOES, but AVOCADOS
        many = [one + "ES", one + "S"]
    else:
        many = [one + ("ES" if re.search(r"(S|X|Z|CH|SH)$", one) else "S")]
    return " ".join(_dedupe([one, *many, word] + [word[:-1]] * word.endswith(("OES", "IES"))))


def product_match_sql(product: str) -> str:
    """Every word of the product, in either form. A second name in brackets is left out:
    records of "stainless steel (SS) pipes" rarely have both names."""
    return "\n  AND ".join(f"td.product_description_norm MATCH_ANY '{_word_forms(w)}'" for w in _product_words(product))


def _product_words(product: str) -> List[str]:
    """Without names in brackets and small words. "A" stays: vitamin A is not every vitamin."""
    product = (product or "").upper()
    words = _dedupe(re.findall(r"\w+", re.sub(r"\([^)]*\)", " ", product)) or re.findall(r"\w+", product))
    return [w for w in words if w not in ("AND", "OR", "OF", "FOR", "WITH", "IN", "ON", "TO", "BY", "THE")] or words


def any_word_sql(words: str) -> str:
    """"STAINLESS|INOX": the description has one of these words, in the singular or the plural."""
    forms = _dedupe([form for word in words.split("|") for form in _word_forms(word).split()])
    return f"td.product_description_norm MATCH_ANY '{' '.join(forms)}'"


def _company_sql(company: Optional[str]) -> str:
    name = (company or "").replace("\\", "\\\\").replace("'", "''").strip()
    return f"td.seller_company = '{name}' OR td.buyer_company = '{name}'"


def build_company_hs_sql(table: str, company: Optional[str], product: str,
                         start: datetime.date, end: datetime.date) -> str:
    """company given -> that company as buyer OR seller; company None -> every record.
    Codes are grouped on their first 6 digits: the rest differs from country to country."""
    company_filter = f"\n  AND ({_company_sql(company)})" if (company or "").strip() else ""
    limit = "" if company else f"\nLIMIT {HS_VALIDATOR_MAX_CANDIDATES}"
    return f"""
SELECT
    LEFT(td.hs_code, 6) AS HS6,
    COUNT(*) AS RECORD_COUNT,
    MIN(td.product_description_norm) AS SAMPLE_DESCRIPTION
FROM {table} td
WHERE td.shipping_date BETWEEN '{start.isoformat()}' AND '{end.isoformat()}'{company_filter}
  AND {product_match_sql(product)}
  AND CHAR_LENGTH(td.hs_code) >= 6
GROUP BY LEFT(td.hs_code, 6)
ORDER BY RECORD_COUNT DESC{limit}
""".strip()


def codes_that_rarely_name_it(run_sql: Callable, table: str, company: Optional[str], counts: Dict[str, int],
                             start: datetime.date, end: datetime.date) -> Tuple[List[str], bool]:
    """The codes where fewer than HS_OWN_CODE_MIN_PCT of all records name the product. Such a code
    can't be only this product: 0.3% of the records under 121190 (medicinal plants) say moringa.
    counts: {code: records that name the product}. The second value: could all codes be checked?"""
    who = f"\n  AND ({_company_sql(company)})" if company else ""
    rare: List[str] = []
    all_checked = True
    for length in sorted({len(c) for c in counts}):
        asked = {c: n for c, n in counts.items() if len(c) == length}
        ok, rows, _cols, err = run_sql(f"""
SELECT
    LEFT(td.hs_code, {length}) AS CODE,
    COUNT(*) AS RECORD_COUNT
FROM {table} td
WHERE td.shipping_date BETWEEN '{start.isoformat()}' AND '{end.isoformat()}'{who}
  AND ({' OR '.join(f"td.hs_code LIKE '{c}%'" for c in asked)})
GROUP BY LEFT(td.hs_code, {length})
""".strip())
        if not ok:
            all_checked = False
            print(f"[HS] the codes {', '.join(asked)} could not be checked: {err}")
        totals = {_digits(_row_get(r, "CODE")): int(_row_get(r, "RECORD_COUNT") or 0) for r in rows or []} if ok else {}
        rare += [c for c, n in asked.items() if n * 100.0 < HS_OWN_CODE_MIN_PCT * totals.get(c, 0)]
    return rare, all_checked


def search_company_hs(run_sql: Callable, table: str, company: Optional[str], product: str,
                      start: datetime.date, end: datetime.date) -> Dict[str, Any]:
    sql = build_company_hs_sql(table, company, product, start, end)
    t0 = time.time()
    ok, rows, _cols, err = run_sql(sql)
    if not ok and time.time() - t0 < HS_RETRY_WITHIN_SECONDS:       # a lost connection, not a query that ran out of time
        print(f"[HS_LAYER] search failed, one more try: {err}")
        ok, rows, _cols, err = run_sql(sql)
    out = {"sql": sql, "ok": bool(ok), "error": err or "", "rows": [],
           "elapsed_ms": int((time.time() - t0) * 1000)}
    if not ok:
        return out
    for r in rows or []:
        code = _digits(_row_get(r, "HS6"))
        if not code:
            continue
        try:
            cnt = int(_row_get(r, "RECORD_COUNT") or 0)
        except Exception:
            cnt = 0
        out["rows"].append({
            "hs_code": code,
            "record_count": cnt,
            "sample_description": str(_row_get(r, "SAMPLE_DESCRIPTION") or "")[:160],
        })
    return out


def _load_titles() -> Dict[str, str]:
    try:
        return dict(line.split("\t", 1) for line in HS_TITLES_PATH.read_text(encoding="utf-8").splitlines())
    except Exception as exc:
        print(f"[HS_LAYER] no official HS titles: {type(exc).__name__}: {exc}")
        return {}


# 6-digit code -> official title (UN Comtrade list, HS 2022 and HS 2017).
_HS_TITLES = _load_titles()
# Changes with the titles and with this file, so that kept codes never come from older rules (judged_codes.py).
_CODES_VERSION = hashlib.sha256(Path(__file__).read_bytes() + str(_HS_TITLES).encode("utf-8")).hexdigest()[:16]


# What a title leaves out: "other than cotton", "(excluding cast iron or stainless steel)", "not roasted".
_LEFT_OUT_RE = re.compile(r"\b(?:OTHER THAN|EXCLUD\w*|EXCEPT\w*|NOT)\b[^;)]*")
_RULED_OUT_RE = re.compile(_LEFT_OUT_RE.pattern.replace("[^;)]", "[^;,)]"))
# "Furniture; parts" and "Vehicle parts; clutches", but not "jewellery and parts thereof" or "edible parts of plants".
_ONLY_PARTS_RE = re.compile(r"(?:^|[;,:])\s*(?:(?!(?:AND|OR|INCLUDING|WITH|FOR|OF)\b)\w+\s+)?PARTS?\b")


def _says(text: str, word: str) -> bool:
    return bool(re.search(rf"\b({_word_forms(word).replace(' ', '|')})\b", text))


def only_parts(code: str, product: str) -> bool:
    """Is this 6-digit code for loose parts, when the user did not ask for parts?"""
    return bool(_ONLY_PARTS_RE.search(_HS_TITLES.get(code, "").upper())) and "PART" not in map(_singular, _product_words(product))


def title_names(code: str, product: str) -> bool:
    """Does the official title of this 6-digit code say every word of the product? What the title
    leaves out ("other than ...", "excluding ...", "not ...") does not count. Loose parts are not the product."""
    if only_parts(code, product):
        return False
    said = _LEFT_OUT_RE.sub(" ", _HS_TITLES.get(code, "").upper())
    words = _product_words(product)
    return bool(words) and all(_says(said, w) for w in words)


def title_rules_out(code: str, product: str) -> bool:
    """Does the official title say that this 6-digit code is the other kind of the product? 730419 is
    "pipe (excluding ... stainless steel)", so it is not stainless steel pipes. Only for a product of more words:
    840729 leaves out outboard motors, but not all motors. What is left out ends at a comma here:
    "other than wild, dried" is dried."""
    title = _HS_TITLES.get(code, "").upper().replace("WHETHER OR NOT", " ")
    said, left_out = _RULED_OUT_RE.sub(" ", title), " ".join(_RULED_OUT_RE.findall(title))
    words = _product_words(product)
    missing = [w for w in words if not _says(said, w)]
    return bool(missing) and missing[-1] != words[-1] and all(_says(left_out, w) for w in missing)


# =========================================================
# SONAR CALLS
# =========================================================
# =========================================================
# STEP 0: EXPLICIT HS PARSING AND LINKING
# =========================================================
_MARKER_RE = re.compile(
    r"(?i)(?<![A-Z0-9])(?P<exact>exact\s+)?hs"
    r"(?:\s*(?:codes?|chapters?|headings?|prefix(?:es)?))?\s*[-:#]?\s*(?=\d)"
)
_CODE_GROUP_RE = re.compile(r"\s*(\d[\d.\s/\-\u2013\u2014]*\d|\d)(?:\s*(?i:to)\s*(\d{1,2})(?!\d))?")
_LABEL_RE = re.compile(r"\s*\(([^()]*)\)")
_LIST_SEP_RE = re.compile(r"(?i)\s*(?:(?:,|;|&)\s*(?:(?:and|or)\b\s*)?|(?:and|or)\b\s*)(?=\d)")
_CONJ_BEFORE_RE = re.compile(r"(?i)\s*(?:,|&|\band\b|\bor\b)\s*(?:and\s+)?$")
_BARE_PAREN_RE = re.compile(r"\(\s*(\d[\d.\s/,]*\d)\s*\)")
_DASH_CODE_RE = re.compile(r"(?<=[A-Za-z])\s*[-\u2013\u2014]\s*(\d[\d.\s]*\d)(?![\d.])")
_SHARED_SCOPE_RE = re.compile(r"(?is)([^,;:.!?]{0,240})\b(?:in|under|within|using)\s*$")
# Only list separators between the end of one HS list and the next "HS" marker:
# "HS 100610, HS 100620 and HS 100630" is one list.
_CHAIN_GAP_RE = re.compile(r"(?i)\s*(?:(?:,|;|&)\s*(?:(?:and|or)\b\s*)?|(?:and|or)\b\s*)")

WRAPPER_WORDS = {
    "PRODUCT", "PRODUCTS", "GOODS", "ITEM", "ITEMS", "ELECTRONIC", "ELECTRONICS",
    "BRANDED", "CATEGORY", "CATEGORIES", "MERCHANDISE", "COMMODITY", "COMMODITIES",
    "PORTFOLIO", "RANGE", "LINEUP",
}


def _expand_codes(text: str, to_end: Optional[str] = None) -> List[str]:
    """'8471.41/8471.49' -> two codes; '50-63' -> 50..63; '6306 22 00' -> 63062200."""
    out: List[str] = []
    parts = [p for p in re.split(r"/", text or "") if p.strip()]
    for idx, part in enumerate(parts):
        rng = re.fullmatch(r"\s*(\d{1,2})\s*[-\u2013\u2014]\s*(\d{1,2})\s*", part)
        if rng:
            a, b = int(rng.group(1)), int(rng.group(2))
            if a <= b:
                out.extend(str(n).zfill(2) for n in range(a, b + 1))
                continue
        digits = _digits(part)
        if not digits or len(digits) > 18:
            continue
        if to_end and idx == len(parts) - 1 and len(digits) <= 2:
            a, b = int(digits), int(to_end)
            if a <= b:
                out.extend(str(n).zfill(2) for n in range(a, b + 1))
                continue
        out.append(digits.zfill(2) if len(digits) == 1 else digits)
    return _dedupe(out)


def _is_year(digits: str) -> bool:
    return len(digits) == 4 and 1900 <= int(digits) <= 2100


def _scan_explicit_items(raw: str) -> List[Dict[str, Any]]:
    """Every explicit HS mention with its span, codes, optional label and anchor."""
    items: List[Dict[str, Any]] = []
    consumed: List[Tuple[int, int]] = []

    def taken(a: int, b: int) -> bool:
        return any(a < e and b > s for s, e in consumed)

    # (1) "HS ..." marker lists, with optional "(label)" after each code group
    prev_list: Optional[Tuple[int, int]] = None     # (list_id, end) of the last marker list
    for marker in _MARKER_RE.finditer(raw):
        if taken(marker.start(), marker.end()):
            continue
        pos = marker.end()
        exact = bool(marker.group("exact"))
        first = True
        list_id = marker.start()
        # "HS 100610, HS 100620": a marker right after another list, with only a
        # separator between them, continues that list (same product link).
        chained = bool(prev_list and _CHAIN_GAP_RE.fullmatch(raw, prev_list[1], marker.start()))
        if chained:
            list_id = prev_list[0]
        while True:
            g = _CODE_GROUP_RE.match(raw, pos)
            if not g:
                break
            codes = _expand_codes(g.group(1), g.group(2))
            item_start = marker.start() if first else g.start(1)
            pos = g.end()
            label, label_span = "", None
            lm = _LABEL_RE.match(raw, pos)
            if lm and re.search(r"[A-Za-z]", lm.group(1)):
                label, label_span = lm.group(1).strip(), (lm.start(1), lm.end(1))
                pos = lm.end()
            if codes:
                items.append({
                    "kind": "marker", "codes": codes, "exact": exact, "list_id": list_id,
                    "start": item_start, "end": pos, "label": label, "label_span": label_span,
                    "anchor": marker.start() if first else g.start(1),
                    "text": raw[item_start:pos].strip(),
                })
            first = False
            sep = _LIST_SEP_RE.match(raw, pos)
            if not sep:
                break
            pos = sep.end()
        consumed.append((marker.start(), pos))
        prev_list = (list_id, pos)

    # (2) bare digits in brackets after a product: "bananas (080390110000)"
    for m in _BARE_PAREN_RE.finditer(raw):
        if taken(m.start(), m.end()):
            continue
        codes = [c for c in _expand_codes(m.group(1).replace(",", "/")) if len(c) >= 4 and not _is_year(c)]
        if codes:
            items.append({"kind": "paren", "codes": codes, "exact": False, "start": m.start(), "end": m.end(),
                          "label": "", "label_span": None, "anchor": m.start(), "text": m.group(0)})
            consumed.append((m.start(), m.end()))

    # (3) "rice - 1080"
    for m in _DASH_CODE_RE.finditer(raw):
        if taken(m.start(1), m.end(1)):
            continue
        digits = _digits(m.group(1))
        if len(digits) < 2 or _is_year(digits):
            continue
        items.append({"kind": "dash", "codes": [digits], "exact": False, "start": m.start(), "end": m.end(),
                      "label": "", "label_span": None, "anchor": m.start(), "text": m.group(0).strip()})
        consumed.append((m.start(), m.end()))

    items.sort(key=lambda x: x["start"])
    return items


def explicit_mentions(text: str) -> List[Dict[str, Any]]:
    """Old extract_explicit_hs_mentions() shape: [{start, end, text, codes, exact_codes}]."""
    raw = text or ""
    out = [{
        "start": it["start"], "end": it["end"], "text": it["text"],
        "codes": list(it["codes"]), "exact_codes": list(it["codes"]) if it["exact"] else [],
    } for it in _scan_explicit_items(raw)]
    if not out and re.fullmatch(r"\s*\d{2,18}\s*", raw):
        code = raw.strip()
        out.append({"start": 0, "end": len(raw), "text": code, "codes": [code], "exact_codes": []})
    return out


def _term_occurrences(raw_upper: str, term: str) -> List[Tuple[int, int]]:
    t = re.sub(r"\s+", " ", (term or "").strip().upper())
    if not t:
        return []
    pat = r"(?<![A-Z0-9])" + re.escape(t).replace(r"\ ", r"[\s\-]+") + r"(?:E?S)?(?![A-Z0-9])"
    return [(m.start(), m.end()) for m in re.finditer(pat, raw_upper)]


def is_wrapper_term(term: str) -> bool:
    words = set(re.findall(r"[A-Z]+", (term or "").upper()))
    return bool(words & WRAPPER_WORDS)


def parse_explicit_hs(raw: str, product_terms: List[str], normalize_key: Callable) -> Dict[str, Any]:
    """Link every explicit code to its own product term (no LLM).

    Returns {links: {KEY: [codes]}, link_kind: {KEY: how}, shared: {KEY: [codes]},
             hs_only: [codes], wrappers: [terms], exact_codes: [codes], items: [...], all_codes}.
    """
    raw = raw or ""
    up = raw.upper()
    items = _scan_explicit_items(raw)
    terms = _dedupe([re.sub(r"\s+", " ", t.strip()) for t in product_terms or [] if isinstance(t, str) and t.strip()])
    occ = {t: _term_occurrences(up, t) for t in terms}
    links: Dict[str, List[str]] = {}
    link_kind: Dict[str, str] = {}
    unlinked_items: List[Dict[str, Any]] = []

    def link(term: str, codes: List[str], how: str) -> None:
        key = normalize_key(term)
        links.setdefault(key, [])
        for c in codes:
            if c not in links[key]:
                links[key].append(c)
        link_kind.setdefault(key, how)

    list_terms: Dict[int, List[str]] = {}

    def conj_group(term: str, start: int) -> List[str]:
        """'rice and wheat HS ...': the product just before the code plus the ones joined to it."""
        group, cursor = [term], start
        while True:
            m = _CONJ_BEFORE_RE.search(up[:cursor])
            if not m:
                break
            prev = None
            for t in terms:
                for s_, e_ in occ[t]:
                    if e_ == m.start() and t not in group:
                        prev = (t, s_)
            if not prev:
                break
            group.append(prev[0])
            cursor = prev[1]
        return group

    for it in items:
        linked = False
        # code first: "HS 8517.62 (wearables such as apple watch)"
        if it["label_span"]:
            a, b = it["label_span"]
            for t in terms:
                if any(s >= a and e <= b for s, e in occ[t]):
                    link(t, it["codes"], "label")
                    linked = True
        if linked:
            continue
        if it.get("list_id") is not None and it["list_id"] in list_terms:
            for t in list_terms[it["list_id"]]:
                link(t, it["codes"], "product_first")
            continue
        # product first: "rice (HS 1006)", "rice HS 1006", "bananas (0803...)", "rice - 1080"
        anchor = it["anchor"]
        best, best_gap = None, None
        for t in terms:
            for s, e in occ[t]:
                if e <= anchor:
                    gap = up[e:anchor]
                    if len(gap) <= 6 and re.fullmatch(r"[\s(\-\u2013\u2014:,]*", gap):
                        if best_gap is None or len(gap) < best_gap:
                            best, best_gap = t, len(gap)
        if best:
            best_start = max(s_ for s_, e_ in occ[best] if e_ <= anchor)
            group = conj_group(best, best_start)
            for t in group:
                link(t, it["codes"], "product_first")
            if it.get("list_id") is not None:
                list_terms[it["list_id"]] = group
            continue
        # shared: "coffee and tea in HS 09"
        before = up[:it["start"]]
        ms = _SHARED_SCOPE_RE.search(before)
        if ms:
            clause_start = ms.start(1)
            scoped = [t for t in terms if any(s >= clause_start and e <= it["start"] for s, e in occ[t])]
            if scoped:
                for t in scoped:
                    link(t, it["codes"], "shared_scope")
                # the rest of this HS list ("under HS 100610, 100620 and 100630")
                # belongs to the same product(s)
                if it.get("list_id") is not None:
                    list_terms[it["list_id"]] = scoped
                continue
        unlinked_items.append(it)

    pool = _dedupe([c for it in unlinked_items for c in it["codes"]])
    all_codes = _dedupe([c for it in items for c in it["codes"]])

    wrappers: List[str] = []
    no_code_terms: List[str] = []
    for t in terms:
        if normalize_key(t) in links:
            continue
        if all_codes and is_wrapper_term(t):
            wrappers.append(t)
        else:
            no_code_terms.append(t)

    product_terms_real = [t for t in terms if t not in wrappers]

    # single product + codes anywhere: the codes are that product's, even when the
    # product already has codes of its own ("rice HS 100610 ... HS 100620").
    if pool and len(product_terms_real) == 1:
        link(product_terms_real[0], pool, "single_product")
        no_code_terms, pool = [], []

    # several products + codes nobody claims: every product gets them.
    shared: Dict[str, List[str]] = {}
    hs_only: List[str] = []
    if pool:
        if product_terms_real:
            for t in product_terms_real:
                if normalize_key(t) in links:
                    link(t, pool, "unclaimed_shared")
                else:
                    shared[normalize_key(t)] = list(pool)
        else:
            hs_only = list(pool)

    return {
        "links": links,
        "link_kind": link_kind,
        "shared": shared,
        "hs_only": hs_only,
        "wrappers": wrappers,
        "exact_codes": _dedupe([c for it in items if it["exact"] for c in it["codes"]]),
        "all_codes": all_codes,
        "items": [{k: it[k] for k in ("kind", "text", "codes", "label", "exact")} for it in items],
    }


# =========================================================
# SONAR CALLS
# =========================================================
VALIDATION_PROMPT = """You validate HS codes for a trade-data product filter.

PRODUCT the user asked about: "{product}"
USER QUESTION: {question}
CONVERSATION / FLOW CONTEXT:
{context}

The codes below were found in {where} because the word(s)
of the product appear in the shipment description. Each row: 6-digit HS code, number of
shipment rows, one sample description, and the official title of the code when it is known.

CANDIDATES (JSON):
{candidates}

Decide for every candidate code whether the goods under it ARE this product. Return only the
codes you keep, grouped by meaning.

Rules:
1. KEEP a code only if the goods classified under it ARE the product itself, including its
   varieties, grades and simple forms (for "rice": paddy, husked, milled, broken rice).
2. If the user's wording narrows the product ("basmati rice"), keep only codes for that.
3. REJECT codes for different articles that merely mention the product word: appliances
   (rice cooker), tableware (rice bowl), utensils, prepared foods, snacks, flavours,
   by-products, unless the user's wording itself names that article.
4. The product word may have several unrelated meanings ("apple": fruit vs Apple-brand
   electronics). Keep the codes of EVERY real meaning and put each kept code in a
   "group" named after its meaning, e.g. "apple (fruit)", "Apple brand electronics".
   Use the same group name for all codes of one meaning. One meaning = one group.
   What a product is made of, and how it is made, finished or packed, is NOT a meaning: tufted, woven and printed
   coir mats are all "coir mats"; cashew nuts in shell and shelled are all "cashew nuts".
5. "context_group": if the question or context clearly shows which meaning the user means
   (e.g. "mango, apple" -> fruit; "apple phone" -> electronics), give that group's name.
   Otherwise null. Do NOT use record counts to decide this.
6. Judge each code by its official title AND its sample description. Use the code strings exactly as given; never invent codes.
7. Leave rejected codes out of the reply. If you reject all of them, "kept" is [].
8. "only_this": are the goods classified under these 6 digits this product, and hardly anything else?
   Decide by the official title, not by the sample. A title that says the product (or its kinds) is true.
   true  -> every record under the code will be counted, whatever its description says. This is the
            normal case: cashew 080132, rice 100630, stainless steel pipes 730640, coir mats 570220
            (floor coverings of coconut fibres).
   false -> the code also holds many other goods, varieties or brands: basmati rice 100630 (all milled
            rice), iphones 851713 (all smartphones), coir mats 570390 (all other tufted carpets).
            Only records that name the product will be counted.
9. "set_apart": the word(s) of PRODUCT that tell it apart inside the codes with "only_this" false:
   ["basmati"], ["iphone"], ["coir"]. Only words of PRODUCT itself. [] when every code is true.
10. "whole": when PRODUCT names a whole class of goods, the complete HS chapters (2 digits) or headings
   (4 digits) that are this class and nothing else: garments ["61", "62"], furniture ["9401", "9403"],
   rice ["1006"], cotton yarn ["5205", "5206", "5207"]. A chapter only when every heading in it is PRODUCT:
   shirts are ["6105", "6106", "6205", "6206"], never 61 or 62, which also hold trousers and socks.
   [] when PRODUCT is only one kind of the goods in a heading: sofas (9401 also holds car seats and office
   chairs), wooden furniture, basmati rice, green tea, cotton T-shirts, stainless steel pipes, cashew nuts,
   frozen shrimp.

Return ONLY this JSON (no prose, no markdown, no citations):
{{"kept": [{{"hs_code": "<code>", "group": "<meaning>", "only_this": true | false}}],
  "set_apart": ["<word>"], "context_group": "<group name>" | null, "whole": ["<code>"]}}
"""

WEB_HS6_PROMPT = """You map a product to HS (Harmonized System, 2022) 6-digit subheadings.

PRODUCT: "{product}"
USER QUESTION: {question}
OTHER PRODUCTS IN THIS QUESTION (their codes are NOT for this product):
{others}
CONVERSATION / FLOW CONTEXT:
{context}

Return codes ONLY for "{product}". The question may name other products and HS codes;
never return those codes for this product.

Using the question and the context to understand what the product means here
(e.g. "oil" in a cooking / restaurant / biryani context means edible vegetable oil),
return the 6-digit HS subheadings that cover THIS product itself (its main forms,
e.g. crude and refined), not articles made from it or used with it.

- If the product is a broad category ("grains", "spices", "frozen food"), return the
  subheadings of its main products, at most {top} codes.
- If it is not a tradeable physical good (water, labour, services, rent, salary),
  return status "NOT_GOODS".
- If the context genuinely cannot decide between unrelated meanings, return "AMBIGUOUS" together with the
  codes of the ONE meaning that is traded most, and name that meaning in "interpretation".
- Codes must be exactly 6 digits. At most {top} codes, most relevant first.

Return ONLY this JSON (no prose, no markdown, no citations):
{{"status": "OK" | "NOT_GOODS" | "AMBIGUOUS",
  "interpretation": "<what the product means here, few words>",
  "hs6": [{{"code": "<6 digits>", "description": "<short>"}}]}}
"""

MEANING_PROMPT = """A product word was resolved to HS codes earlier, with these meanings:
{meanings}

PRODUCT: "{product}"
USER QUESTION: {question}
CONVERSATION / FLOW CONTEXT:
{context}

Which meaning does the user mean NOW?
- Give the meaning name exactly as listed if the question/context shows it.
- "DEFAULT" if the question/context does not show which meaning is meant.
- "NEW" if the question/context clearly means a different meaning that is not listed
  (e.g. listed only "apple (fruit)" but the user asks about Apple iPhones).

Return ONLY this JSON (no prose, no markdown, no citations):
{{"choice": "<meaning name>" | "DEFAULT" | "NEW", "reason": "<short>"}}
"""


def _choose_group(groups: Dict[str, Dict[str, Any]], context_group: Optional[str]) -> Tuple[str, str]:
    """Context first, then most records; on a tie the first name in A-Z order, so the same
    question always gets the same meaning."""
    if context_group and context_group in groups:
        return context_group, "context"
    best = max(g["record_count"] for g in groups.values())
    tied = sorted(name for name, g in groups.items() if g["record_count"] == best)
    if len(tied) == 1:
        return tied[0], "record count"
    return tied[0], "record count tie (first by name)"


def _join_kinds(kept: List[Dict[str, Any]], product: str) -> Dict[str, str]:
    """{the AI's name of a meaning: the name to use}. Rice in the husk and milled rice are both rice:
    meanings that hold a code of the same HS chapter whose title says the product are one meaning.
    Edible nuts and steel nuts are in two chapters, so they stay apart."""
    chapters: Dict[str, List[str]] = {}
    for k in sorted(kept, key=lambda k: -int(k["record_count"] or 0)):
        if title_names(k["hs_code"], product) and not any(k["group"] in names for names in chapters.values()):
            chapters.setdefault(k["hs_code"][:2], []).append(k["group"])
    return {name: product if len(chapters) == 1 else names[0]
            for names in chapters.values() if len(names) > 1 for name in names}


def _named_in_part(headings: List[str], names: Tuple[str, ...]) -> List[str]:
    """The headings where only some of the official titles say the product: 0801 also holds coconuts
    and 6204 also holds dresses, so all of 0801 is not cashew nuts and all of 6204 is not jackets.
    The code for loose parts doesn't count: 9403 is furniture, although 940391 is parts of furniture."""
    says = {h: {any(title_names(c, n) for n in names) for c in _HS_TITLES if c.startswith(h) and not only_parts(c, names[0])}
            for h in headings}
    return [h for h in headings if len(says[h]) == 2]


def _whole_class(whole: List[Any], kept: List[Dict[str, Any]], group: str, names: Tuple[str, ...]) -> List[str]:
    """The headings of a product that is a whole class of goods ("garments": all of chapters 61 and 62).
    Records rarely say such a word: a shirt is called a shirt. The AI names the chapters or headings
    ("whole"), but it also says 0801 for cashew nuts and chapters 61 and 62 for jackets, so:
      - chapters count when the AI kept codes from three of their headings and the product has no codes of
        its own: 91% or more of the records of jackets and fish are in codes whose title says the word,
        and at most 49% of garments, clothes and knitwear (measured 2026-12-26)
      - a heading counts when the titles of all its codes say the product, or of none of them
      - when none say it, the product must be one word (office chairs are only a part of 9401, the
        seats) and the AI must have kept half of the codes of these headings
      - together they must hold most of the records that the AI kept"""
    given = [_digits(c) for c in whole or []]
    mine = [k for k in kept if k["group"] == group]
    if any(len(c) == 2 for c in given):
        chapters = tuple(c for c in given if any(k["hs_code"].startswith(c) for k in kept))
        found = [k for k in kept if chapters and k["hs_code"].startswith(chapters)]
        named = sum(int(k["record_count"] or 0) for k in found if any(title_names(k["hs_code"], n) for n in names))
        if len({k["hs_code"][:4] for k in found}) < 3 or named * 4 > 3 * sum(int(k["record_count"] or 0) for k in found):
            return []
        headings = sorted({c[:4] for c in _HS_TITLES if c.startswith(chapters)})
    else:
        partly = _named_in_part([c for c in given if len(c) == 4], names)
        headings = sorted({c[:4] for c in _HS_TITLES if c[:4] in given and c[:4] not in partly})
        codes = [c for c in _HS_TITLES if c[:4] in headings and not only_parts(c, names[0])]
        if not all(any(title_names(c, n) for n in names) for c in codes) and (
                len(_product_words(names[0])) > 1 or 2 * sum(k["hs_code"] in codes for k in mine) < len(codes)):
            return []
    inside = sum(int(k["record_count"] or 0) for k in mine if k["hs_code"][:4] in headings)
    return headings if inside * 2 > sum(int(k["record_count"] or 0) for k in mine) else []


def _own_goods(kept: List[Dict[str, Any]], group: str, product: str) -> List[Dict[str, Any]]:
    """Without the codes that the official title rules out: loose parts, and the other kind of the product.
    Parts are loose parts next to the whole product, in the same heading. Brake pads have their code among
    the "vehicle parts", so there the AI's choice stays. It also stays when nothing else would be left."""
    whole = {k["hs_code"][:4] for k in kept if k["group"] == group and not only_parts(k["hs_code"], product)}
    goods = [k for k in kept if k["group"] != group
             or not ((k["hs_code"][:4] in whole and only_parts(k["hs_code"], product)) or title_rules_out(k["hs_code"], product))]
    return goods if any(k["group"] == group for k in goods) else kept


def _as_headings(codes: List[str], product: str) -> List[str]:
    """A heading in place of its codes when all of them are in the list: 610910 and 610990 are 6109.
    Loose parts don't have to be in the list, as in a whole class of goods."""
    goods: Dict[str, List[str]] = {}
    for code in _HS_TITLES:
        if not only_parts(code, product):
            goods.setdefault(code[:4], []).append(code)
    full = {h for h, inside in goods.items() if len(inside) > 1 and set(inside) <= set(codes)}
    return _dedupe([c[:4] if c[:4] in full else c for c in codes])


def _full_names(product: str, name: str, kept: List[Dict[str, Any]], set_apart: List[Any]) -> Tuple[str, ...]:
    """The product in the user's words and in the AI's. The AI's name does not count when it leaves out a word
    that the records must be searched for: basmati rice is not "rice". SS is not left out of "stainless steel"."""
    if all(k.get("only_this") is not False for k in kept if k["group"] == name):
        return product, name
    said = _product_words(name)
    forms, initials = " ".join(map(_word_forms, said)).split(), "".join(w[0] for w in said)
    needed = _product_words(" ".join(map(str, set_apart)))
    left_out = [w for w in _product_words(product) if (w in needed or not needed)
                and not set(_word_forms(w).split()) & set(forms) and w not in initials]
    return (product,) if left_out else (product, name)


def _statistics_codes(kept: List[Dict[str, Any]], group: str, selected: List[str], shared: List[str],
                      names: Tuple[str, ...]) -> List[str]:
    """Every code of the product, for country statistics. The codes that cover 90% of the shipment
    records find the companies, but a country's total needs all codes: for US furniture those 90%
    were USD 37B of 57B. The titles add the codes of the same headings that the records did not show,
    but not the codes that the AI put in another group: raw cashew nuts are not cashew kernels.
    When the product's own codes hold less than half of its records, their total would miss most of it
    (100620 for basmati rice, which is in 100630 with other rice). Then it is the selected codes."""
    whole = [c for c in selected if len(c) == 4 and c not in shared]        # a broad product: whole headings
    own = [k["hs_code"] for k in kept if k["group"] == group and k.get("only_this") is not False
           and not k["hs_code"].startswith(tuple(whole + shared))]
    headings = {c[:4] for c in own}
    other = {k["hs_code"] for k in kept if k["group"] != group}
    codes = whole + _dedupe(own + [c for c in _HS_TITLES if c[:4] in headings and c not in other
                                   and any(title_names(c, n) for n in names)])
    records = lambda found: sum(int(k["record_count"] or 0) for k in found if k["group"] == group)
    held = records(k for k in kept if codes and k["hs_code"].startswith(tuple(codes)))
    return codes if held * 2 >= records(kept) else selected


def validate_candidates(call_model: Callable, product: str, question: str, context: str,
                        candidates: List[Dict[str, Any]],
                        where: str = "the company's own shipment records") -> Dict[str, Any]:
    cands = candidates[:HS_VALIDATOR_MAX_CANDIDATES]
    prompt = VALIDATION_PROMPT.format(
        product=product, question=question or "(none)", context=context or "(none)",
        candidates=json.dumps(cands, ensure_ascii=False), where=where,
    )
    out: Dict[str, Any] = {
        "model": HS_VALIDATOR_MODEL, "status": "ERROR", "kept": [], "rejected": [],
        "groups": [], "chosen_group": "", "choice_reason": "", "context_group": None,
        "error": "", "raw": "", "candidates_sent": len(cands), "candidates_total": len(candidates),
    }
    t0 = time.time()
    try:
        data, out["model"], raw = _ask(call_model, prompt, HS_VALIDATOR_MAX_TOKENS, HS_VALIDATOR_MODEL, "kept")
        out["raw"] = raw[:4000]
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        out["elapsed_ms"] = int((time.time() - t0) * 1000)
        return out
    out["elapsed_ms"] = int((time.time() - t0) * 1000)

    counts = {c["hs_code"]: c.get("record_count", 0) for c in cands}
    kept, rejected = [], []
    for item in data.get("kept") or []:
        code = _digits((item or {}).get("hs_code"))
        if code in counts and code not in {k["hs_code"] for k in kept}:
            group = re.sub(r"\s+", " ", str((item or {}).get("group") or product)).strip()[:80]
            kept.append({"hs_code": code, "group": group, "record_count": counts[code],
                         "reason": str((item or {}).get("reason") or "")[:200],
                         "only_this": (item or {}).get("only_this") is not False})
    joined = _join_kinds(kept, product)
    kept = [{**k, "group": joined.get(k["group"], k["group"])} for k in kept]
    kept_set = {k["hs_code"] for k in kept}
    for item in data.get("rejected") or []:
        item = item if isinstance(item, dict) else {}
        code = _digits(item.get("hs_code"))
        if code in counts and code not in kept_set:
            rejected.append({"hs_code": code, "record_count": counts[code],
                             "reason": str(item.get("reason") or "")[:200]})
    judged = kept_set | {r["hs_code"] for r in rejected}
    for c in cands:
        if c["hs_code"] not in judged:
            rejected.append({"hs_code": c["hs_code"], "record_count": c.get("record_count", 0),
                             "reason": "not kept by validator"})
    out["kept"], out["rejected"] = kept, rejected
    out["set_apart"], out["whole"] = data.get("set_apart") or [], data.get("whole") or []
    if not kept:
        out["status"] = "NONE"
        return out

    groups: Dict[str, Dict[str, Any]] = {}
    for k in kept:
        g = groups.setdefault(k["group"], {"meaning": k["group"], "record_count": 0, "codes": []})
        g["record_count"] += int(k["record_count"] or 0)
        g["codes"].append((k["hs_code"], int(k["record_count"] or 0)))
    for g in groups.values():
        g["codes"].sort(key=lambda x: -x[1])
        g["hs_codes"] = [c for c, _ in g["codes"][:HS_GROUP_TOP_CODES]]
        g["codes_total"] = len(g["codes"])
        del g["codes"]
    ctx_group = data.get("context_group")
    ctx_group = joined.get(str(ctx_group).strip(), str(ctx_group).strip()) if ctx_group else None
    chosen, why = _choose_group(groups, ctx_group)
    out.update({
        "status": "OK",
        "context_group": ctx_group,
        "chosen_group": chosen,
        "choice_reason": why,
        "groups": sorted(groups.values(), key=lambda g: -g["record_count"]),
    })
    return out


def _codes_covering(counts: Dict[str, int], share_pct: float) -> List[str]:
    """The most used codes, from the top, until they cover share_pct of the records."""
    total = sum(counts.values())
    codes, covered = [], 0
    for code, n in sorted(counts.items(), key=lambda x: (-x[1], x[0])):
        if codes and covered * 100.0 >= share_pct * total:
            break
        codes.append(code)
        covered += n
    return codes


def _shared_codes(kept: List[Dict[str, Any]], group: str, selected: List[str]) -> List[str]:
    """The selected codes (or headings) that also hold other goods: most of their records are
    under codes that the validator marked "only_this": false."""
    shared = []
    for code in selected:
        under = [k for k in kept if k.get("group") == group and k["hs_code"].startswith(code)]
        other = sum(int(k.get("record_count") or 0) for k in under if k.get("only_this") is False)
        if other * 2 > sum(int(k.get("record_count") or 0) for k in under):
            shared.append(code)
    return shared


def apply_keep_rule(kept: List[Dict[str, Any]], group: str,
                    share_pct: float = HS_KEEP_SHARE_PCT) -> Dict[str, Any]:
    """KEEP RULE inside one meaning group of validated codes (see the top of this file).

    "selected" holds the 6-digit codes, or the 4-digit headings of a broad product.
    It is [] when the product is too broad for either.
    """
    counts: Dict[str, int] = {}
    for k in kept:
        if k.get("group") == group:
            counts[k["hs_code"]] = counts.get(k["hs_code"], 0) + int(k.get("record_count") or 0)
    total = sum(counts.values())
    shares = [{"hs_code": c, "records": n, "share_pct": round(n * 100.0 / total, 2) if total else 0.0}
              for c, n in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]
    out: Dict[str, Any] = {"group": group, "shares": shares[:10], "codes": len(counts),
                           "required_share_pct": share_pct, "selected": [], "records": total}
    if not counts:
        out["reason"] = "no validated code in this meaning"
        return out

    codes = _codes_covering(counts, share_pct)
    if len(codes) <= HS_KEEP_MAX_CODES:
        out["selected"] = codes
        out["reason"] = f"{len(codes)} of {len(counts)} codes cover {share_pct:g}% of the records"
        return out

    headings: Dict[str, int] = {}
    for code, n in counts.items():
        headings[code[:4]] = headings.get(code[:4], 0) + n
    top_headings = _codes_covering(headings, share_pct)
    if len(top_headings) <= HS_KEEP_MAX_HEADINGS:
        out["selected"] = top_headings
        out["reason"] = (f"broad product: {len(codes)} codes needed for {share_pct:g}% of the records, "
                         f"so {len(top_headings)} of {len(headings)} headings are used")
        return out
    out["reason"] = (f"too broad: {len(codes)} codes or {len(top_headings)} headings needed "
                     f"for {share_pct:g}% of the records")
    out["biggest"] = top_headings[:HS_KEEP_MAX_HEADINGS]
    out["biggest_pct"] = round(sum(headings[h] for h in out["biggest"]) * 100.0 / total) if total else 0
    return out


def _hs6(code: str) -> str:
    return code[:6] if len(code) >= 6 else ""


def web_lookup_hs6(call_model: Callable, product: str, question: str, context: str,
                   other_products: Optional[List[Tuple[str, List[str]]]] = None) -> Dict[str, Any]:
    others = other_products or []
    others_text = "\n".join(f"- {t}: HS {', '.join(c) or '(not resolved yet)'}" for t, c in others) or "(none)"
    prompt = WEB_HS6_PROMPT.format(
        product=product, question=question or "(none)", context=context or "(none)",
        top=HS_GROUP_TOP_CODES, others=others_text,
    )
    out: Dict[str, Any] = {"model": HS_WEB_MODEL, "status": "ERROR", "interpretation": "",
                           "hs6": [], "error": "", "raw": ""}
    t0 = time.time()
    try:
        data, out["model"], raw = _ask(call_model, prompt, HS_WEB_MAX_TOKENS, HS_WEB_MODEL, "status")
        out["raw"] = raw[:3000]
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        out["elapsed_ms"] = int((time.time() - t0) * 1000)
        return out
    out["elapsed_ms"] = int((time.time() - t0) * 1000)

    codes: List[Dict[str, str]] = []
    for item in data.get("hs6") or []:
        code = _digits((item or {}).get("code") if isinstance(item, dict) else item)
        if len(code) == 6 and code not in {c["code"] for c in codes}:
            desc = (item or {}).get("description") if isinstance(item, dict) else ""
            codes.append({"code": code, "description": str(desc or "")[:160]})
    other_hs6 = {_hs6(c): t for t, cs in others for c in cs if _hs6(c)}
    removed = [{"code": c["code"], "belongs_to": other_hs6[c["code"]]} for c in codes if c["code"] in other_hs6]
    codes = [c for c in codes if c["code"] not in other_hs6]
    out["removed_other_product_codes"] = removed
    codes = codes[:HS_GROUP_TOP_CODES]
    status = str(data.get("status") or "").upper().strip()
    if status not in {"OK", "NOT_GOODS", "AMBIGUOUS"}:
        status = "OK" if codes else "NONE"
    out["unsure"] = status == "AMBIGUOUS" and bool(codes)
    if out["unsure"]:                       # the meaning that is traded most, and the user reads it
        status = "OK"
    if status == "OK" and not codes:
        status = "NONE"
    if status != "OK":
        codes = []
    out.update({"status": status, "interpretation": str(data.get("interpretation") or "")[:200], "hs6": codes})
    return out


def pick_cached_meaning(call_model: Callable, product: str, question: str, context: str,
                        meanings: List[Dict[str, Any]]) -> Dict[str, Any]:
    listing = "\n".join(f'- "{m["meaning"]}": HS {", ".join(m.get("hs_codes") or [])}' for m in meanings)
    prompt = MEANING_PROMPT.format(meanings=listing, product=product,
                                   question=question or "(none)", context=context or "(none)")
    out = {"model": HS_MEANING_MODEL, "choice": "DEFAULT", "reason": "", "error": ""}
    try:
        data, out["model"], _ = _ask(call_model, prompt, HS_MEANING_MAX_TOKENS, HS_MEANING_MODEL, "choice")
        choice = str(data.get("choice") or "DEFAULT").strip()
        names = {m["meaning"] for m in meanings}
        if choice not in names and choice.upper() not in {"DEFAULT", "NEW"}:
            choice = "DEFAULT"
        out["choice"] = choice if choice in names else choice.upper()
        out["reason"] = str(data.get("reason") or "")[:200]
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


# =========================================================
# SESSION: CACHE / FLOW CONTEXT / TRACE
# =========================================================
def _user_profile(session: Dict[str, Any]) -> Any:
    user_memory = (session.get("active_focus") or {}).get("user_memory") or {}
    if isinstance(user_memory, dict):
        return user_memory.get("user_product_info")
    return None


def sync_cache_company(session: Dict[str, Any]) -> bool:
    """Clear product_hs_memory when the company profile changes. True if cleared."""
    focus = session.setdefault("active_focus", {})
    company = company_name_from_profile(_user_profile(session)) or ""
    stored = focus.get(CACHE_COMPANY_KEY)
    if stored is None:
        focus[CACHE_COMPANY_KEY] = company
        if company and focus.get("product_hs_memory"):
            focus["product_hs_memory"] = {}
            return True
        return False
    if stored != company:
        focus["product_hs_memory"] = {}
        focus[CACHE_COMPANY_KEY] = company
        focus[TRACE_KEY] = None
        return True
    return False


def set_flow_context(session: Dict[str, Any], ctx: Optional[Dict[str, Any]]) -> None:
    session.setdefault("active_focus", {})[FLOW_CTX_KEY] = dict(ctx or {})


def get_flow_context(session: Dict[str, Any]) -> Dict[str, Any]:
    return dict((session.get("active_focus") or {}).get(FLOW_CTX_KEY) or {})


def cache_view(session: Dict[str, Any]) -> Dict[str, Any]:
    """HS cache panel rows: one row per product meaning."""
    focus = session.get("active_focus") or {}
    rows = []
    for key, item in (focus.get("product_hs_memory") or {}).items():
        product = item.get("product_term") or key
        meanings = item.get("meanings") or []
        if meanings:
            for m in meanings:
                rows.append({
                    "product": product,
                    "meaning": m.get("meaning") or "",
                    "hs_codes": ", ".join(m.get("hs_codes") or []),
                    "records": m.get("record_count"),
                    "default": "yes" if m.get("meaning") == item.get("default_meaning") else "",
                    "source": SOURCE_LABELS.get(m.get("source"), m.get("source") or ""),
                })
        else:
            rows.append({
                "product": product, "meaning": "",
                "hs_codes": ", ".join(item.get("selected_hs_codes") or []),
                "records": None, "default": "yes",
                "source": SOURCE_LABELS.get(item.get("source"), item.get("source") or "HS domain picker"),
            })
    return {"company": focus.get(CACHE_COMPANY_KEY) or "", "rows": rows}


def _entry(trace: Dict[str, Any], product: str) -> Dict[str, Any]:
    for e in trace["products"]:
        if e["product"] == product:
            return e
    e = {"product": product, "steps": [], "final_codes": [], "source": "", "meaning": "", "status": "PENDING"}
    trace["products"].append(e)
    return e


def _step(entry: Dict[str, Any], step: str, outcome: str, note: str = "", **detail: Any) -> None:
    rec = {"step": step, "outcome": outcome, "note": note}
    if detail:
        rec["detail"] = detail
    entry["steps"].append(rec)


def _finish(entry: Dict[str, Any], codes: List[str], source: str, meaning: str = "",
            found: Optional[Dict[str, Any]] = None) -> None:
    """found: the meaning as it was found, with SEARCH_KEYS."""
    for key in SEARCH_KEYS:
        if key in (found or {}):
            entry[key] = list(found[key] or [])
    entry["final_codes"] = list(codes)
    entry["source"] = SOURCE_LABELS.get(source, source)
    entry["found_by"] = source          # stays when the codes come from the session cache
    entry["meaning"] = meaning
    entry["status"] = "RESOLVED"


def current_trace(session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    return (session.get("active_focus") or {}).get(TRACE_KEY)


def pop_trace(session: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    focus = session.setdefault("active_focus", {})
    trace = focus.get(TRACE_KEY)
    focus[TRACE_KEY] = None
    return trace


def tag_cache(session: Dict[str, Any], key: str, source: str) -> None:
    """Mark the source of a product_hs_memory entry written outside this module."""
    focus = session.get("active_focus") or {}
    item = (focus.get("product_hs_memory") or {}).get(key)
    if item is not None:
        item["source"] = source
        item["company"] = focus.get(CACHE_COMPANY_KEY) or ""
        item["resolved_at"] = _now_iso()
        item.pop("meanings", None)
        item.pop("default_meaning", None)


def ignored_keys(session: Dict[str, Any]) -> List[str]:
    """Product keys the picker must skip: over the cap, dropped, or already found to have no data."""
    focus = session.get("active_focus") or {}
    return list(focus.get(IGNORED_KEY) or []) + list(focus.get(UNSCOPED_KEY) or [])


def mark_unscoped(session: Dict[str, Any], key: str) -> None:
    focus = session.setdefault("active_focus", {})
    focus.setdefault(UNSCOPED_KEY, [])
    if key not in focus[UNSCOPED_KEY]:
        focus[UNSCOPED_KEY].append(key)


def record_picker(session: Dict[str, Any], normalize_key: Callable, product: str,
                  codes: List[str], how: str, domains: Optional[List[str]] = None) -> None:
    """Called by the old HS2 picker path (user pick / single-domain auto pick / no data)."""
    focus = session.setdefault("active_focus", {})
    key = normalize_key(product)
    item = (focus.get("product_hs_memory") or {}).get(key)
    if item is not None and codes:
        item["source"] = SRC_PICKER
        item["company"] = focus.get(CACHE_COMPANY_KEY) or ""
        item["resolved_at"] = _now_iso()
    trace = focus.get(TRACE_KEY)
    if not trace:
        return
    entry = _entry(trace, product)
    _step(entry, "PICKER", "HIT" if codes else "MISS", how, hs_codes=list(codes or []), domains=domains or [])
    if codes:
        _finish(entry, codes, SRC_PICKER)
    else:
        entry["status"] = "UNSCOPED"


def note_step(session: Dict[str, Any], product: str, step: str, outcome: str, note: str = "",
              status: Optional[str] = None, **detail: Any) -> None:
    """Append a step to the current trace (no-op when no trace is active)."""
    trace = (session.get("active_focus") or {}).get(TRACE_KEY)
    if not trace:
        return
    entry = _entry(trace, product)
    _step(entry, step, outcome, note, **detail)
    if status:
        entry["status"] = status


def _context_text(session: Dict[str, Any], recent_turns: List[Dict[str, str]]) -> str:
    lines = []
    flow = get_flow_context(session)
    if flow.get("original_question"):
        lines.append(f"Original user question: {flow['original_question']}")
    for p in flow.get("parents") or []:
        lines.append(f"Earlier step ({p.get('route')}): asked {p.get('asked', '')!r}; "
                     f"answered: {str(p.get('answer') or '')[:900]}")
    for t in (recent_turns or [])[-6:]:
        lines.append(f"{t.get('role')}: {str(t.get('content') or '')[:300]}")
    text = "\n".join(lines)
    return text[-HS_CONTEXT_MAX_CHARS:] if len(text) > HS_CONTEXT_MAX_CHARS else text


def _cache_lookup(memory: Dict[str, Any], key: str) -> Optional[str]:
    """Exact key, else a key that is the same product ignoring plurals (rice / rices)."""
    if key in memory:
        return key
    target = product_name(key)
    for k in memory:
        if product_name(k) == target:
            return k
    return None


# =========================================================
# LADDER
# =========================================================
def _data_step(call_model: Callable, run_sql: Callable, table: str, company: Optional[str],
               term: str, query: str, context: str, start: datetime.date, end: datetime.date,
               step: str, source: str) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """One data step (COMPANY_DATA when company is given, ALL_RECORDS when it is None):
    search -> Sonar validator -> KEEP RULE. Returns (step record, outcome or None)."""
    res = search_company_hs(run_sql, table, company, term, start, end)
    who = f"{company}'s shipments" if company else "all shipments"
    if not res["ok"]:
        return ({"step": step, "outcome": "ERROR", "note": res["error"][:300],
                 "detail": {"sql": res["sql"]}}, None)
    if not res["rows"]:
        return ({"step": step, "outcome": "MISS", "note": f"0 of {who} match this product",
                 "detail": {"sql": res["sql"], "elapsed_ms": res["elapsed_ms"]}}, None)

    where = ("the company's own shipment records" if company
             else "shipment records of all companies")
    # The AI judged a code differently from run to run when it had to know the title by heart.
    rows = [{**r, "title": _HS_TITLES.get(r["hs_code"], "")[:250]} for r in res["rows"][:HS_VALIDATOR_MAX_CANDIDATES]]
    v = validate_candidates(call_model, term, query, context, rows, where=where)
    detail: Dict[str, Any] = {
        "sql": res["sql"], "elapsed_ms": res["elapsed_ms"], "candidates": rows[:50],
        "candidates_total": len(res["rows"]),
        "validator": {k: v.get(k) for k in (
            "model", "status", "kept", "rejected", "groups", "context_group", "chosen_group",
            "choice_reason", "set_apart", "whole", "error", "elapsed_ms", "candidates_sent", "candidates_total")},
    }
    if v["status"] != "OK" or not v["groups"]:
        note = {"NONE": "no candidate code is the product itself",
                "ERROR": "validator call failed: " + (v.get("error") or "")}.get(v["status"], v["status"])
        return {"step": step, "outcome": "MISS", "note": note, "detail": detail}, None

    chosen = v["chosen_group"]
    # A code whose official title says the product is the product's own code, whatever the AI said.
    names = _full_names(term, chosen, v["kept"], v.get("set_apart") or [])
    named = {k["hs_code"] for k in v["kept"] if any(title_names(k["hs_code"], n) for n in names)}
    # What the user ships themselves is their product, also when the code is for parts.
    goods = v["kept"] if company else _own_goods(v["kept"], chosen, term)
    v = {**v, "kept": [{**k, "only_this": True} if k["hs_code"] in named else k for k in goods]}
    rule = apply_keep_rule(v["kept"], chosen)
    whole = _whole_class(v.get("whole"), v["kept"], chosen, names)
    if whole:
        rule = {**rule, "selected": whole, "reason": "a whole class of goods, so its headings are used"}
    told = ""
    if not rule["selected"] and not company and rule.get("biggest"):
        # The web step would return a short list for a product this broad, and the answer would
        # silently miss the rest. So its biggest headings are used, and the user reads what they hold.
        rule = {**rule, "selected": rule["biggest"], "reason": f"{rule['reason']}, so the biggest {len(rule['biggest'])} headings are used"}
        told = (f"\u201c{term}\u201d is a very broad product. I used its {len(rule['selected'])} biggest HS headings "
                f"({', '.join(rule['selected'])}), which hold about {rule['biggest_pct']}% of its shipment records. "
                "Name a narrower product or an HS code for a complete answer.")
    detail["keep_rule"] = rule
    if not rule["selected"]:
        return ({"step": step, "outcome": "MISS",
                 "note": f"\"{chosen}\" ({v['choice_reason']}): {rule['reason']}", "detail": detail}, None)

    codes = rule["selected"]
    # Only the chosen meaning is cached; other meanings resolve again when asked for.
    shared = [] if whole else _shared_codes(v["kept"], chosen, codes)
    unsure = {c: sum(int(k["record_count"] or 0) for k in v["kept"] if k["group"] == chosen and k["hs_code"].startswith(c))
              for c in codes if not whole and c not in shared and not any(n.startswith(c) for n in named)}
    # The codes outside the 90% count in the country statistics, so they are checked too.
    unsure.update({k["hs_code"]: int(k["record_count"] or 0) for k in v["kept"] if k["group"] == chosen and k["only_this"]
                   and k["hs_code"] not in named and not k["hs_code"].startswith(tuple(codes))})
    rare, detail["all_checked"] = codes_that_rarely_name_it(run_sql, table, company, unsure, start, end)
    shared += [c for c in rare if c in codes]
    kept = [{**k, "only_this": False} if k["hs_code"] in rare else k for k in v["kept"]]
    in_part = [] if whole else _named_in_part([c for c in codes if len(c) == 4 and c not in shared], names)
    statistics = _statistics_codes(kept, chosen, [c for c in codes if c not in in_part], shared, names)
    shared += in_part
    if not company:
        # The 90% go by the number of records, but large transformers are few records with much value. So a list
        # of companies in a market also gets the product's other codes, when they are in the same headings.
        own = [c for c in codes if c not in shared]
        own += [c for c in statistics if c.startswith(tuple(h[:4] for h in own)) and not c.startswith(tuple(codes))]
        codes = _as_headings(own, term) + [c for c in codes if c in shared]
        statistics = _as_headings([c for c in statistics if c not in shared], term) + [c for c in statistics if c in shared]
    note = f"\"{chosen}\" ({v['choice_reason']}): {rule['reason']} -> {', '.join(codes)}"
    detail["shared_codes"] = shared
    groups = [{"meaning": chosen, "hs_codes": codes, "record_count": rule["records"], "shared_codes": shared,
               "set_apart": v.get("set_apart") or [], "statistics_codes": statistics}]
    return ({"step": step, "outcome": "HIT", "note": note, "detail": detail},
            {"source": source, "groups": groups, "chosen": chosen, "told": told})


def _filed_elsewhere(run_sql: Callable, table: str, company: str, term: str, codes: List[str],
                     start: datetime.date, end: datetime.date) -> bool:
    """Are most of the company's own records that name the product under other codes than those of the table?"""
    rows = search_company_hs(run_sql, table, company, term, start, end)["rows"]
    inside = sum(r["record_count"] for r in rows if r["hs_code"].startswith(tuple(codes)))
    return inside * 2 < sum(r["record_count"] for r in rows)


def _remote_ladder(call_model: Callable, run_sql: Callable, table: str, company: Optional[str],
                   term: str, query: str, context: str, start: datetime.date, end: datetime.date,
                   wanted_new_meaning: bool,
                   other_products: Optional[List[Tuple[str, List[str]]]] = None,
                   own_trade: bool = True, store: Any = None, listed: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """COMPANY_DATA -> ALL_RECORDS -> WEB for one term. Pure (no session access) so it can
    run in a thread. own_trade False: the question is about a market, so no COMPANY_DATA.
    store: where the codes of a product are kept for all chats (judged_codes.py).
    listed: what the checked table says about this term, for a question about the user's own trade."""
    steps: List[Dict[str, Any]] = []
    result: Dict[str, Any] = {"term": term, "steps": steps, "outcome": None}
    if listed and listed["lines"] and not _filed_elsewhere(run_sql, table, company, term,
                                                           product_codes.codes_of(listed["lines"]), start, end):
        result["outcome"] = {"listed": listed}
        return result

    # 3. COMPANY_DATA
    if company and own_trade:
        rec, outcome = _data_step(call_model, run_sql, table, company, term, query, context,
                                  start, end, "COMPANY_DATA", SRC_COMPANY_DATA)
        steps.append(rec)
        if outcome:
            result["outcome"] = outcome
            return result
    else:
        steps.append({"step": "COMPANY_DATA", "outcome": "SKIPPED",
                      "note": NOT_OWN_TRADE if company else "no company profile / company_name"})
    if listed:                                      # its own records don't say it either
        result["outcome"] = {"listed": listed}
        return result

    # 4. ALL_RECORDS
    about = (table, start, end, product_name(term), HS_VALIDATOR_MODEL, HS_KEEP_SHARE_PCT, HS_KEEP_MAX_CODES,
             HS_KEEP_MAX_HEADINGS, HS_OWN_CODE_MIN_PCT, VALIDATION_PROMPT, _CODES_VERSION)
    earlier = None if wanted_new_meaning else judged_codes.find(store, about)
    if earlier:
        steps.append({**earlier["step"], "note": f"as in an earlier chat: {earlier['step']['note']}"})
        result["outcome"] = earlier["outcome"]
        return result
    rec, outcome = _data_step(call_model, run_sql, table, None, term, query, context,
                              start, end, "ALL_RECORDS", SRC_ALL_RECORDS)
    judged = rec["detail"].get("validator") or {}
    if rec["outcome"] == "HIT" and len(judged["groups"]) == 1 and not wanted_new_meaning \
            and judged["model"] == HS_VALIDATOR_MODEL and rec["detail"]["all_checked"]:
        judged_codes.keep(store, about, {"step": rec, "outcome": outcome})
    steps.append(rec)
    if outcome:
        result["outcome"] = outcome
        return result

    # 5. WEB. A name of several words means the same in every question, so its first codes are kept for all chats.
    clear = len(_product_words(term)) > 1 and not wanted_new_meaning
    web_about = ("web", product_name(term), HS_WEB_MODEL, WEB_HS6_PROMPT, _CODES_VERSION)
    w = judged_codes.find(store, web_about) if clear else None
    if not w:
        w = web_lookup_hs6(call_model, term, query, context, other_products)
        if clear and w["status"] == "OK" and w["hs6"] and not w.get("unsure") and not w.get("removed_other_product_codes"):
            judged_codes.keep(store, web_about, w)
    wdetail = {k: w.get(k) for k in ("model", "status", "interpretation", "hs6", "removed_other_product_codes",
                                     "error", "elapsed_ms")}
    if w["status"] == "OK" and w["hs6"]:
        codes = [c["code"] for c in w["hs6"]]
        meaning = w.get("interpretation") or term
        steps.append({"step": "WEB", "outcome": "HIT", "note": f"Sonar mapped to {len(codes)} HS6 code(s)",
                      "detail": wdetail})
        told = (f"I read \u201c{term}\u201d as {meaning} ({product_codes.short_codes(codes)}). If you meant something else, please say so."
                if w.get("unsure") else "")
        result["outcome"] = {"source": SRC_WEB, "chosen": meaning, "told": told,
                             "groups": [{"meaning": meaning, "hs_codes": codes, "record_count": None}]}
        return result
    if w["status"] == "NOT_GOODS":
        steps.append({"step": "WEB", "outcome": "SKIPPED", "note": "not a physical good: no HS scope",
                      "detail": wdetail})
        result["outcome"] = {"drop": True}
        return result
    steps.append({"step": "WEB", "outcome": "MISS",
                  "note": w.get("error") or f"status {w['status']}", "detail": wdetail})
    return result


def _other_kind_of_question(item: Dict[str, Any], own_trade: bool) -> bool:
    """True when the cached codes were found for the other kind of question: the user's own
    trade or a market. Codes the user gave or picked always stay."""
    found_by_search = item.get("source") in (SRC_PROFILE, SRC_COMPANY_DATA, SRC_ALL_RECORDS, SRC_WEB)
    return found_by_search and item.get("own_trade", own_trade) != own_trade


def _keeps_its_codes(item: Dict[str, Any], own_trade: bool) -> bool:
    """Codes that the user gave or picked stay, and in a question about their own trade also the codes of their
    profile and records. Codes that a search found before give way to the checked table."""
    source = item.get("source")
    return bool(item) and not item.get("lines") and (
        source in (SRC_EXPLICIT, SRC_EXPLICIT_SHARED, SRC_PICKER, None)
        or (own_trade and item.get("own_trade") is True and source in (SRC_PROFILE, SRC_COMPANY_DATA)))


def _default_meaning(meanings: List[Dict[str, Any]], fallback: str) -> str:
    """Default = the meaning with the most records (ties keep the chosen one)."""
    best = max((m.get("record_count") or 0) for m in meanings)
    top = [m["meaning"] for m in meanings if (m.get("record_count") or 0) == best]
    return fallback if fallback in top else top[0]


def _merge_meanings(old: List[Dict[str, Any]], new: List[Dict[str, Any]], source: str) -> List[Dict[str, Any]]:
    by_name = {m["meaning"]: dict(m) for m in old or []}
    for g in new:
        by_name[g["meaning"]] = {"meaning": g["meaning"], "hs_codes": list(g["hs_codes"]),
                                 "record_count": g.get("record_count"), "source": source,
                                 **{k: g[k] for k in SEARCH_KEYS if k in g}}
    return list(by_name.values())


def run_layers(
    session: Dict[str, Any],
    query: str,
    product_terms: List[str],
    explicit_map: Dict[str, List[str]],
    *,
    save_scope: Callable,
    normalize_key: Callable,
    run_sql: Callable,
    call_model: Callable,
    table: str,
    recent_turns: List[Dict[str, str]],
    log: Optional[Callable] = None,
    parse: Optional[Dict[str, Any]] = None,
    store: Any = None,
) -> Dict[str, Any]:
    """Resolve product terms. Returns {unresolved (for picker), ignored, dropped, trace}.

    explicit_map: product KEY -> codes the user gave (step 0). Resolved terms are saved
    into session product_hs_memory, so the picker / filter contract use them unchanged.
    """
    focus = session.setdefault("active_focus", {})
    focus.setdefault("product_hs_memory", {})
    sync_cache_company(session)
    memory = focus["product_hs_memory"]

    profile = _user_profile(session)
    has_profile = profile not in (None, "", {}, [])
    company = company_name_from_profile(profile) if has_profile else None
    own_trade = is_about_own_trade(query, company)
    flow_ctx = get_flow_context(session)
    start, end = company_search_window()
    context = _context_text(session, recent_turns)
    parse = parse or {}

    trace: Dict[str, Any] = {
        "query": query,
        "company": company or "",
        "has_profile": has_profile,
        "own_trade": own_trade,
        "window": [start.isoformat(), end.isoformat()],
        "derived_from_flow": bool(flow_ctx.get("derived")),
        "flow_parent_routes": [p.get("route") for p in flow_ctx.get("parents") or []],
        "max_products": HS_LAYER_MAX_PRODUCTS,
        "explicit_parse": {k: parse.get(k) for k in ("items", "hs_only", "wrappers", "link_kind")} if parse else {},
        "products": [],
        "ignored": [],
        "dropped": [],
        "started_at": _now_iso(),
    }

    def save(term: str, groups: List[Dict[str, Any]], chosen: str, source: str) -> List[str]:
        key = normalize_key(term)
        old = (memory.get(key) or {}).get("meanings") or []
        old_default = (memory.get(key) or {}).get("default_meaning")
        meanings = _merge_meanings(old, groups, source)
        codes = next(m["hs_codes"] for m in meanings if m["meaning"] == chosen)
        save_scope(session, term, [{"domain": f"{SOURCE_LABELS[source]}: {chosen}", "selected_hs_codes": list(codes)}])
        item = memory.get(key)
        if item is not None:
            item.update({
                "source": source, "company": company or "", "own_trade": own_trade, "resolved_at": _now_iso(),
                "meanings": meanings, "active_meaning": chosen,
                "default_meaning": old_default if (old_default and any(m["meaning"] == old_default for m in meanings))
                else _default_meaning(meanings, chosen),
            })
        return codes

    def use_table(term: str, entry: Dict[str, Any], listed: Dict[str, Any]) -> None:
        lines, codes = listed["lines"], product_codes.codes_of(listed["lines"])
        save_scope(session, term, [{"domain": f"{SOURCE_LABELS[SRC_CHECKED_TABLE]}: {', '.join(lines)}", "selected_hs_codes": codes}])
        item = memory.get(normalize_key(term))
        if item is not None:
            item.update(source=SRC_CHECKED_TABLE, company=company or "", own_trade=own_trade, resolved_at=_now_iso(), lines=lines)
        _step(entry, "CHECKED_TABLE", "HIT", listed["why"], hs_codes=codes, lines=lines)
        entry.update(lines=lines, told=listed["told"])
        _finish(entry, codes, SRC_CHECKED_TABLE, ", ".join(lines))

    terms = _dedupe([re.sub(r"\s+", " ", t.strip()) for t in product_terms or [] if isinstance(t, str) and t.strip()])
    explicit_map = explicit_map or {}
    chat_codes = [code for item in memory.values() for code in item.get("selected_hs_codes") or []]
    own_codes = [code for item in parse_profile_hs_items(profile) for code in item["codes"]] if has_profile else []
    listed_terms: Dict[str, Dict[str, Any]] = {}            # own trade: the profile and the own records come first
    unresolved: List[str] = []
    shared_keys = set((parse.get("shared") or {}).keys())

    pending: List[Tuple[str, bool]] = []          # (term, wanted_new_meaning)
    for term in terms:
        key = normalize_key(term)
        entry = _entry(trace, term)
        if key in explicit_map and explicit_map[key]:
            codes = list(explicit_map[key])
            how = (parse.get("link_kind") or {}).get(key, "shared" if key in shared_keys else "")
            _step(entry, "EXPLICIT", "HIT", f"HS given in the question ({how or 'linked'}); trusted as-is",
                  hs_codes=codes)
            _finish(entry, codes, SRC_EXPLICIT_SHARED if key in shared_keys else SRC_EXPLICIT)
            continue
        ck = _cache_lookup(memory, key)
        item = memory.get(ck) or {}
        listed = None if _keeps_its_codes(item, own_trade) else product_codes.find(
            term, query, [t for t in terms if t != term], item.get("lines") or [], chat_codes, own_codes)
        if listed and own_trade and company and not (listed["lines"] and listed["lines"] == item.get("lines") and item.get("own_trade")):
            listed_terms[term] = listed
            continue
        if listed and listed["lines"]:
            use_table(term, entry, listed)
            continue
        if ck is None:
            _step(entry, "CACHE", "MISS")
            pending.append((term, False))
            continue
        if company and _other_kind_of_question(item, own_trade):
            _step(entry, "CACHE", "MISS", "found earlier for " + ("a market" if own_trade else "the user's own trade")
                  + " question: resolving again")
            del memory[ck]
            pending.append((term, False))
            continue
        meanings = item.get("meanings") or []
        if len(meanings) <= 1:
            codes = list(item.get("selected_hs_codes") or [])
            if not codes and meanings:
                codes = list(meanings[0].get("hs_codes") or [])
            _step(entry, "CACHE", "HIT", "resolved earlier in this session", hs_codes=codes,
                  source=SOURCE_LABELS.get(item.get("source"), item.get("source") or "HS domain picker"))
            if ck != key:
                save_scope(session, term, [{"domain": "Session cache", "selected_hs_codes": codes}])
                memory[key].update({k: v for k, v in item.items() if k not in ("product_term",)})
            _finish(entry, codes, item.get("source") or SRC_PICKER, (meanings[0]["meaning"] if meanings else ""),
                    meanings[0] if meanings else None)
            entry["source"] = "Session cache"
            continue
        pick = pick_cached_meaning(call_model, term, query, context, meanings)
        choice = pick["choice"]
        detail = {"meanings": meanings, "default": item.get("default_meaning"), "sonar": pick}
        if choice == "NEW":
            _step(entry, "CACHE", "MISS", "context points to a meaning not in the cache: resolving again", **detail)
            pending.append((term, True))
            continue
        if choice == "DEFAULT" or choice not in {m["meaning"] for m in meanings}:
            choice = item.get("default_meaning") or meanings[0]["meaning"]
            why = "context did not decide: default meaning"
        else:
            why = "meaning picked by context"
        codes = next(m["hs_codes"] for m in meanings if m["meaning"] == choice)
        source = next((m.get("source") for m in meanings if m["meaning"] == choice), item.get("source"))
        picked = next(m for m in meanings if m["meaning"] == choice)
        save(term, [picked], choice, source or SRC_COMPANY_DATA)
        _step(entry, "CACHE", "HIT", f"{why}: \"{choice}\"", hs_codes=codes, **detail)
        _finish(entry, codes, source or SRC_COMPANY_DATA, choice, picked)
        entry["source"] = "Session cache"

    capped, ignored = pending[:HS_LAYER_MAX_PRODUCTS], pending[HS_LAYER_MAX_PRODUCTS:]
    for term, _ in ignored:
        e = _entry(trace, term)
        e["status"] = "IGNORED"
        _step(e, "CAP", "IGNORED", f"only the first {HS_LAYER_MAX_PRODUCTS} products are resolved per question")
    trace["ignored"] = [t for t, _ in ignored]
    focus[IGNORED_KEY] = [normalize_key(t) for t, _ in ignored]
    focus[UNSCOPED_KEY] = []

    # ---- PROFILE (local, fast) ----
    remote: List[Tuple[str, bool]] = []
    for term, new_meaning in capped + [(t, False) for t in listed_terms]:
        entry = _entry(trace, term)
        if not has_profile:
            _step(entry, "PROFILE", "SKIPPED", "no company profile loaded")
            remote.append((term, new_meaning))
            continue
        if not own_trade:
            _step(entry, "PROFILE", "SKIPPED", NOT_OWN_TRADE)
            remote.append((term, new_meaning))
            continue
        pm = None if new_meaning else profile_exact_match(profile, term)
        if pm and pm["codes"]:
            _step(entry, "PROFILE", "HIT", "exact item match in company profile",
                  matched_items=pm["phrases"], hs_codes=pm["codes"])
            meaning = pm["phrases"][0]
            codes = save(term, [{"meaning": meaning, "hs_codes": pm["codes"], "record_count": None}], meaning, SRC_PROFILE)
            _finish(entry, codes, SRC_PROFILE, meaning)
            continue
        _step(entry, "PROFILE", "MISS" if not new_meaning else "SKIPPED",
              "no exact item match in company profile" if not new_meaning else "looking for a new meaning")
        remote.append((term, new_meaning))

    # ---- COMPANY_DATA + WEB (remote; terms in parallel) ----
    results: List[Dict[str, Any]] = []
    if remote:
        missing = [t for t, _ in remote if t not in listed_terms and product_codes.CHECKED_LIST]
        if missing:
            print(f"[HS_LAYER] not in the checked product table: {', '.join(missing)}")
        # Codes already given to / resolved for the other products of this question.
        known = {e["product"]: list(e["final_codes"]) for e in trace["products"] if e.get("final_codes")}
        all_terms = [e["product"] for e in trace["products"]]

        def others_for(term: str) -> List[Tuple[str, List[str]]]:
            return [(t, known.get(t, [])) for t in all_terms if t != term]

        args = [(call_model, run_sql, table, company, t, query, context, start, end, nm, others_for(t), own_trade, store,
                 listed_terms.get(t)) for t, nm in remote]
        if len(args) == 1:
            results = [_remote_ladder(*args[0])]
        else:
            with ThreadPoolExecutor(max_workers=min(HS_PARALLEL_WORKERS, len(args))) as pool:
                results = list(pool.map(lambda a: _remote_ladder(*a), args))

    dropped: List[str] = []
    for res in results:
        term = res["term"]
        entry = _entry(trace, term)
        entry["steps"].extend(res["steps"])
        out = res["outcome"]
        if out and out.get("drop"):
            entry["status"] = "DROPPED"
            dropped.append(term)
            continue
        if out and out.get("listed"):
            use_table(term, entry, out["listed"])
            continue
        if out:
            codes = save(term, out["groups"], out["chosen"], out["source"])
            _finish(entry, codes, out["source"], out["chosen"],
                    next((g for g in out["groups"] if g["meaning"] == out["chosen"]), None))
            entry["told"] = out.get("told") or ""
            continue
        entry["status"] = "TO_PICKER"
        unresolved.append(term)

    focus[IGNORED_KEY] = list(focus.get(IGNORED_KEY) or []) + [normalize_key(t) for t in dropped]
    trace["dropped"] = dropped
    trace["picker_products"] = unresolved
    focus[TRACE_KEY] = trace
    if log:
        try:
            log("HS RESOLUTION LAYER", trace)
        except Exception:
            pass
    return {"unresolved": unresolved, "ignored": [t for t, _ in ignored], "dropped": dropped, "trace": trace}