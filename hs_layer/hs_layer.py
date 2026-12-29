# hs_layer/hs_layer.py
"""
HS layer: resolves product -> HS codes ONCE per TRADE question, ABOVE the three routes.

    Classifier → Flow Builder (q1, q2 … TRADE / WEB / PERSONAL)
        │
        ▼
    resolve_flow(flow, sid)                       ← this module
        │   node["hs_scope"] on every TRADE node
        ▼
    Trade Decision → Mini Connector → Trade Router
        ├── TEXT2SQL  gets hs_scope (full codes; text2sql builds its own SQL contract)
        ├── COMTRADE  gets comtrade_contract(hs_scope)  (codes > 6 digits cut to 6)
        └── THINKING  gets the scope itself: thinking_note() for its plan, sub_question() for each step

Per TRADE question:

    STEP 0  EXTRACT   one LLM call for ALL TRADE nodes of the message → product_terms
                      parse_explicit_hs links each written code to its own product
                      a word of the user's own company name is no product
        ├── no product, no HS          → no scope
        ├── HS only                    → hs_only codes, as written
        ├── product + its own HS       → those codes, as written
        └── product without a code     → the checked table (product_codes.py), else the LADDER (hs_resolver.py)
                1 CACHE → 2 PROFILE → 3 COMPANY DATA (+ % rule)
                → 4 ALL RECORDS (+ % rule) → 5 WEB → 6 PICKER (this module)

    PICKER  only when EVERY step above failed. A word with several meanings ("nuts") or a very broad product is
            never asked back: the likeliest reading is used, and what_was_assumed() tells the user which one.
            resolve_flow() returns {"picker": {...}} with the HS2 domains; the app shows the
            options, then apply_picker_answer() + resolve_flow() continue the same flow.

State lives in the shared engine session (session["active_focus"]["product_hs_memory"] is
the cache, as before). The work for each node is kept on the node itself
(node["hs_work"]), so a picker answer never re-runs the ladder.
"""

from __future__ import annotations

import copy
import json
import os
import re
from typing import Any, Callable, Dict, List, Optional

from hs_layer import hs_resolver, product_codes, product_words

# =========================================================
# CONFIG
# =========================================================
HS_EXTRACT_MODEL = (os.getenv("HS_EXTRACT_MODEL") or os.getenv("GEMINI_MODEL") or "google/gemini-2.5-flash").strip()
HS_EXTRACT_MAX_TOKENS = int(os.getenv("HS_EXTRACT_MAX_TOKENS", "4000"))
COMTRADE_HS_MAX_DIGITS = 6

SCOPE_HEADER = "SYSTEM_RESOLVED_PRODUCT_FILTER_CONTRACT"


def _engine():
    """text2sql helpers (SQL runner, model call, cache writer). Imported lazily:
    text2sql_tool imports hs_resolver, so a top-level import here would be circular."""
    from trade_decision.text2sql import text2sql_tool
    return text2sql_tool


def _store():
    from trade_decision.session_store import STORE, SessionBusy
    return STORE, SessionBusy


def _own_company(sid: str) -> str:
    """The name of the user's company, as the profile in the engine session writes it."""
    try:
        return hs_resolver.company_name_from_profile(hs_resolver._user_profile(_store()[0].load(sid) or {})) or ""
    except Exception as exc:
        _log("HS LAYER OWN COMPANY FAILED", f"{type(exc).__name__}: {exc}")
        return ""


def _log(label: str, value: Any) -> None:
    try:
        _engine().dbg(label, value)
    except Exception:
        print(f"[{label}] {value}")


# =========================================================
# STEP 0: EXTRACT PRODUCT TERMS (one call for all TRADE nodes)
# =========================================================
EXTRACT_PROMPT = """You extract PRODUCT names from trade questions, for HS-code resolution.

For each question, list the concrete products (goods) the user names, exactly as written.

INCLUDE
- goods: "rice", "basmati rice", "coffee", "camping tents", "apple", "cotton yarn", "smartphones"
- a product written next to an HS code: "coffee (HS 0901)" -> "coffee"
- the whole name with its material, variety or kind: "importers of bamboo toothbrushes" -> "bamboo toothbrushes",
  never only "toothbrushes"
- every product when several are named, including ones without an HS code

EXCLUDE
- countries, regions, cities, ports, companies, people
- metrics and analysis words: trend, demand, growth, price, unit value, share, market,
  markets, buyers, sellers, suppliers, exporters, importers, imports, exports, shipments
- time words: 2025, last year, last 6 months, monthly
- HS codes and other numbers themselves
- generic references: "my products", "our products", "this product", "the product",
  "top product", "leading export product", "products", "goods", "items"
- questions about product discovery ("which products does India export most") -> []

Use only words that appear in the question. Do not translate, generalise or add products.

SET APART WORDS
Trade records are searched by HS code. For each product judge the FIRST of these that exists:
1. the code the user wrote next to it, exactly as short as they wrote it
2. the code(s) in "known_codes" under exactly its name. The code of "cotton" says nothing about "cotton t-shirts"
3. the product's own 6-digit code
Ask: are the goods in that code this product, and hardly anything else?
- Yes -> leave the product out of "set_apart". This is the normal case: "cashew", "coffee",
  "coffee (HS 0901)", "cotton t-shirts", "frozen shrimp", "laptops", "turmeric", "men's shirts".
- No, the code also holds other goods (other products, varieties, brands, grades, or "other"
  goods) -> give the word(s) of the product that set it apart inside the code:
  "basmati rice" -> ["basmati"]   "arabica coffee" -> ["arabica"]   "iphones" -> ["iphone"]
  "organic honey" -> ["organic"]   "moringa powder" -> ["moringa"]
  "turmeric (HS 0910)" -> ["turmeric"], because 0910 also holds ginger, saffron and other spices
  "cashew (HS 0801)" -> ["cashew"], because 0801 also holds coconuts and Brazil nuts
  "mangoes (HS 0804)" -> ["mango"], because 0804 also holds dates, figs and pineapples
In "set_apart" write each product exactly as in "product_terms", without its code.

QUESTIONS (JSON):
{questions}

Return ONLY this JSON (no prose, no markdown):
{{"nodes": [{{"id": "<question id>", "product_terms": ["<product>", ...],
             "set_apart": {{"<product>": ["<word>", ...]}}}}]}}
"""


def _set_apart_words(term: str, found: Any, terms: List[str]) -> Optional[List[str]]:
    """The words that set a product apart inside its HS code ("basmati"). [] = the code is the
    product. None = the model's reply can't be used, so nothing was judged.
    Only words of the product itself are kept, so the model can't add a word the user never wrote."""
    name = lambda text: re.sub(r"\s*\(?\s*\bhs\b.*$", "", str(text).strip().lower())     # "turmeric (HS 0910)"
    lookup = {name(k): v for k, v in found.items()} if isinstance(found, dict) else {}
    if name(term) not in lookup:
        # A reply for a product that nobody asked about may have been meant for this one.
        return None if set(lookup) - {name(t) for t in terms} else []
    words = lookup[name(term)] or []
    words = [words] if isinstance(words, str) else words if isinstance(words, list) else []
    parts = [w for text in words if isinstance(text, str) for w in re.findall(r"\w+", text.lower())]
    in_term = re.findall(r"\w+", term.lower())
    # "mango" for "mangoes" and "iphone" for "iphones" are the user's own words.
    own = [w for w in parts if any(w in (t, t.rstrip("s")) or (len(w) >= 4 and t.startswith(w)) for t in in_term)]
    return hs_resolver._dedupe(own) if own or not parts else None


def extract_product_terms(nodes: List[Dict[str, Any]],
                          set_apart: Optional[Dict[str, Dict[str, Optional[List[str]]]]] = None) -> Dict[str, List[str]]:
    """_extract_once, and once more for the questions where the AI found no product although a product name of the
    checked table stands in them. A missed product gives another SQL than the same question a minute before."""
    out = _extract_once(nodes, set_apart)
    again = [n for n in nodes or [] if not out.get(n["id"]) and product_codes.may_name_a_product(node_query(n))]
    if again:
        _log("HS LAYER STEP 0 ASKED AGAIN", [n["id"] for n in again])
        out.update(_extract_once(again, set_apart))
    return out


def _extract_once(nodes: List[Dict[str, Any]],
                  set_apart: Optional[Dict[str, Dict[str, Optional[List[str]]]]] = None) -> Dict[str, List[str]]:
    """{node_id: [product terms]} for every node, in ONE LLM call. Never raises:
    on failure every node gets [] (explicit HS codes are still parsed).
    set_apart, when given, is filled with {node_id: {product term: [words]}}."""
    if not nodes:
        return {}
    questions = [{"id": n["id"], "question": node_query(n),
                  **({"known_codes": n["hs_known"]} if n.get("hs_known") else {})} for n in nodes]
    out: Dict[str, List[str]] = {n["id"]: [] for n in nodes}
    try:
        eng = _engine()
        raw = eng.call_openrouter_model(
            EXTRACT_PROMPT.format(questions=json.dumps(questions, ensure_ascii=False)),
            max_tokens=HS_EXTRACT_MAX_TOKENS, model=HS_EXTRACT_MODEL, temperature=0.0,
        )
        data = hs_resolver._parse_json_loose(raw)
        for item in data.get("nodes") or []:
            nid = str((item or {}).get("id") or "").strip()
            if nid not in out:
                continue
            terms = [re.sub(r"\s+", " ", t.strip()) for t in (item.get("product_terms") or [])
                     if isinstance(t, str) and t.strip()]
            asked = next((node_query(n) for n in nodes if n["id"] == nid), "")
            out[nid] = product_words.whole_names(hs_resolver._dedupe([t for t in terms if not eng.is_non_product_term(t)]), asked)
            if set_apart is not None:
                set_apart[nid] = {t: _set_apart_words(t, item.get("set_apart"), terms) for t in out[nid]}
    except Exception as exc:
        _log("HS LAYER STEP 0 FAILED", f"{type(exc).__name__}: {exc}")
    _log("HS LAYER STEP 0", out)
    return out


# =========================================================
# NODE HELPERS
# =========================================================
def node_query(node: Dict[str, Any]) -> str:
    return str(node.get("resolved_query") or node.get("query") or node.get("question")
               or node.get("text") or "").strip()


def trade_nodes(flow: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [n for n in (flow or {}).get("questions") or []
            if str(n.get("route") or "TRADE").upper() == "TRADE" and node_query(n)]


def _norm_code(code: Any) -> str:
    return re.sub(r"\D", "", str(code or ""))


def _known_codes(sid: str, question: str) -> Dict[str, List[str]]:
    """{product: codes} that step 0 can't read in the question: codes the user typed earlier in
    this chat, and codes in the company profile. Only products that the question names."""
    try:
        session = _store()[0].load(sid) or {}
        hs_resolver.sync_cache_company(session)          # not saved: _run_node does it for real
        memory = (session.get("active_focus") or {}).get("product_hs_memory") or {}
        profile = hs_resolver._user_profile(session)
        found = [(item.get("product_term") or key, item.get("selected_hs_codes") or []) for key, item in memory.items()
                 if item.get("source") in (hs_resolver.SRC_EXPLICIT, hs_resolver.SRC_EXPLICIT_SHARED, hs_resolver.SRC_PROFILE)]
        found += [(item["phrase"], hs_resolver.profile_exact_match(profile, item["phrase"])["codes"])
                  for item in hs_resolver.parse_profile_hs_items(profile)]
    except Exception as exc:
        _log("HS LAYER KNOWN CODES FAILED", f"{type(exc).__name__}: {exc}")
        return {}
    text = f" {hs_resolver.normalize_item_phrase(question)} "
    known: Dict[str, List[str]] = {}
    for phrase, codes in found:
        name = hs_resolver.normalize_item_phrase(phrase)
        if name and codes and f" {name} " in text:
            known.setdefault(name.lower(), [_norm_code(c) for c in codes])
    return known


def _without_own_name(terms: List[str], question: str, company: str) -> List[str]:
    """"My top buyers" is rewritten to "the top buyers of ABC SEAFOODS LTD". SEAFOODS is no product there, unless
    the question names it once more. A name without a word such as LTD can be plain words ("VIETNAM COFFEE"), so
    it counts only when it is written exactly as in the profile."""
    words = re.findall(r"\w+", company)
    if not words:
        return terms
    legal = hs_resolver._LEGAL_WORDS & {word.upper() for word in words}
    rest = re.sub(r"(?<!\w)" + r"\W+".join(words) + r"(?!\w)", " ", question, flags=re.IGNORECASE if legal else 0)
    if rest == question:
        return terms
    names = lambda text, term: f" {hs_resolver.normalize_item_phrase(term)} " in f" {hs_resolver.normalize_item_phrase(text)} "
    return [term for term in terms if names(rest, term) or not names(company, term)]


def _code_was_judged(term: str, codes: List[str], known: Optional[Dict[str, List[str]]] = None,
                     in_question: bool = False, found_by: str = "") -> bool:
    """Is step 0's answer about THESE codes? It judged the code in the question, else the known
    codes, else the product's 6-digit code. Another short code (one typed in the picker) can hold
    other goods (0910: all spices). Headings that the keep rule chose are the product by count."""
    judged = (known or {}).get(hs_resolver.normalize_item_phrase(term).lower())
    return (in_question or found_by in (hs_resolver.SRC_COMPANY_DATA, hs_resolver.SRC_ALL_RECORDS)
            or (set(judged) == set(codes) if judged else all(len(c) >= 6 for c in codes)))


# "Use both HS code and product description", but not "both buyers and sellers ... HS ... description"
_BOTH_FILTERS_RE = re.compile(
    r"\bboth (?:the )?(?:filters )?(?:the )?(?:hsn? (?:codes? )?and (?:the |its )?(?:product )?descriptions?|(?:product )?descriptions? and (?:the )?hsn?)\b"
)


def _wants_both_filters(question: str) -> bool:
    """The codes, brackets and commas between the words don't matter: "both HS code (080132) and description"."""
    text = re.sub(r"[&+]", " and ", (question or "").lower())
    text = re.sub(r"\band(?: and)+\b", "and", " ".join(re.sub(r"[^a-z]+", " ", text).split()))
    return bool(_BOTH_FILTERS_RE.search(text))


# =========================================================
# LADDER FOR ONE NODE (step 0 parse + steps 1-5)
# =========================================================
def _run_node(session: Dict[str, Any], node: Dict[str, Any], terms: List[str],
              recent: List[Dict[str, str]]) -> Dict[str, Any]:
    """Return node work: products resolved, hs_only codes, picker queue, trace."""
    eng = _engine()
    query = node_query(node)
    hs_resolver.sync_cache_company(session)

    parse = hs_resolver.parse_explicit_hs(query, terms, eng.normalize_product_key)
    wrapper_keys = {eng.normalize_product_key(w) for w in parse["wrappers"]}
    terms = [t for t in terms if eng.normalize_product_key(t) not in wrapper_keys]
    explicit = {**parse["links"], **parse["shared"]}

    work: Dict[str, Any] = {
        "query": query,
        "terms": terms,
        "hs_only": [_norm_code(c) for c in parse["hs_only"] if _norm_code(c)],
        "products": [],
        "queue": [],
        "unscoped": [],
        "dropped": [],
        "picks": [],
        "told": [],             # what the user must read about a word with several meanings
        "trace": None,
    }
    if not terms:
        return work

    layer = eng.run_hs_resolution_layer(session, query, terms, explicit, parse=parse)

    # explicit codes go into the session cache too (next "coffee" without a code reuses them)
    term_lookup = {eng.normalize_product_key(t): t for t in terms}
    for key, codes in explicit.items():
        if key in term_lookup and codes:
            eng.save_product_scope(session, term_lookup[key],
                                   [{"domain": "User-explicit HS", "selected_hs_codes": list(codes)}])
            hs_resolver.tag_cache(session, key, hs_resolver.SRC_EXPLICIT)

    trace = hs_resolver.pop_trace(session) or {}
    work["trace"] = trace
    work["dropped"] = list(layer.get("dropped") or [])
    for entry in trace.get("products") or []:
        codes = [_norm_code(c) for c in entry.get("final_codes") or [] if _norm_code(c)]
        if entry.get("lines"):
            work["products"] += product_codes.as_products(entry["product"], entry["lines"])
            work["told"] += [entry["told"]] if entry.get("told") else []
        elif codes:
            work["products"].append({
                "term": entry["product"],
                "codes": hs_resolver._dedupe(codes),
                "source": entry.get("source") or "",
                "meaning": entry.get("meaning") or "",
                "judged": _code_was_judged(entry["product"], codes, node.get("hs_known"),
                                           eng.normalize_product_key(entry["product"]) in explicit,
                                           entry.get("found_by") or ""),
                **{k: entry[k] for k in hs_resolver.SEARCH_KEYS if k in entry},
            })
            work["told"] += [entry["told"]] if entry.get("told") else []
    done = {eng.normalize_product_key(p["term"]) for p in work["products"]}
    work["queue"] = [t for t in layer.get("unresolved") or []
                     if eng.normalize_product_key(t) not in done]
    return work


# =========================================================
# STEP 6: PICKER
# =========================================================
class _TraceOn:
    """Put the node's trace back on the session while picker steps are recorded into it
    (record_picker writes to session["active_focus"][TRACE_KEY])."""

    def __init__(self, session: Dict[str, Any], work: Dict[str, Any]):
        self.focus = session.setdefault("active_focus", {})
        self.work = work

    def __enter__(self):
        if self.work.get("trace") is None:
            self.work["trace"] = {"query": self.work.get("query"), "products": []}
        self.focus[hs_resolver.TRACE_KEY] = self.work["trace"]
        return self

    def __exit__(self, *exc):
        self.focus.pop(hs_resolver.TRACE_KEY, None)
        return False


def _next_picker(session: Dict[str, Any], node: Dict[str, Any], work: Dict[str, Any], asked: bool = False) -> Optional[Dict[str, Any]]:
    """Walk the node's queue. Returns a picker request, or None when the queue is empty.
    asked: the user already answered one for this message. They are not asked again, but read what was chosen."""
    with _TraceOn(session, work):
        return _next_picker_inner(session, node, work, asked)


def _next_picker_inner(session: Dict[str, Any], node: Dict[str, Any], work: Dict[str, Any], asked: bool) -> Optional[Dict[str, Any]]:
    eng = _engine()
    while work["queue"]:
        term = work["queue"][0]
        # Words of the checked table never come here: find() always reads them. So every step has failed.
        options = eng.build_domain_options(eng.run_hs2_probe_sql(term))
        text = eng.build_domain_clarification_text(term, options)
        if len(options) > 1 and not asked:
            return {
                "node_id": node["id"],
                "term": term,
                "question": text,
                "options": options,
                "labels": [o["label"] for o in options],
            }
        work["queue"].pop(0)
        if options:                         # the first is the usual meaning, or has the most shipments
            first, others = options[0], [o["domain"] for o in options[1:]]
            codes = first.get("full_domain_hs_codes") or first["hs_codes"]
            _save_pick(session, work, term, first["domain"], codes, "one question back is enough: the first one was taken" if others else
                       "only one HS domain found: auto-selected", [first["domain"]], [first["line"]] if first.get("line") else None)
            work["told"] += [product_codes.as_read(term, first["domain"], codes, others)] if others else []
        else:
            hs_resolver.record_picker(session, eng.normalize_product_key, term, [],
                                      "no matching shipments in the probe window: runs without HS scope")
            hs_resolver.mark_unscoped(session, eng.normalize_product_key(term))
            work["unscoped"].append(term)
    return None


def _save_pick(session: Dict[str, Any], work: Dict[str, Any], term: str, domain: str,
               codes: List[str], note: str, domains: Optional[List[str]] = None, lines: Optional[List[str]] = None) -> None:
    """lines: the products of the checked table that were picked."""
    eng = _engine()
    codes = hs_resolver._dedupe([_norm_code(c) for c in codes if _norm_code(c)])
    eng.save_product_scope(session, term, [{"domain": domain, "selected_hs_codes": codes}])
    hs_resolver.record_picker(session, eng.normalize_product_key, term, codes, note, domains or [domain])
    if lines:
        session["active_focus"]["product_hs_memory"][eng.normalize_product_key(term)]["lines"] = lines
        work["products"] += product_codes.as_products(term, lines)
    else:
        work["products"].append({"term": term, "codes": codes, "source": hs_resolver.SRC_PICKER, "meaning": domain,
                                 "judged": _code_was_judged(term, codes)})
    work["picks"].append({"term": term, "domain": domain, "codes": codes})


_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8}
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8}
_PICK_FILLER = set("i ll d want need would like let s do give me show pick choose select take use go with just only "
                   "option options number no the one ones that please of them these and to "
                   "yes ok okay sure looks right good correct fine".split())
_JOINS = {",", "&", "and", "-", "\u2013", "to"}
_HS_WORD_RE = re.compile(r"\b(?:hs|hsn|codes?|chapters?|headings?)\b")


def _pick_words(text: str) -> str:
    """The words of a reply or an option name that say which option it is."""
    return " ".join(w for w in re.findall(r"\w+", (text or "").lower()) if w not in _PICK_FILLER)


def _picked_numbers(reply: str, count: int) -> Optional[List[int]]:
    """The option numbers when the reply says nothing else, out of `count` options:
    "go with option 2" -> [2], "1-3" -> [1, 2, 3], "all" and "all 3" -> every option.
    [] = nothing but such words, but it is not clear which option: ask again.
    None = the reply has other words, so it is something else."""
    words = re.findall(r"\w+|[,&\u2013-]", (reply or "").lower())
    at = lambda i: words[i] if 0 <= i < len(words) else ""
    numbers: List[int] = []
    said: List[int] = []                    # "all 3", "the 2 options": how many options, not which one
    everything = unclear = False
    for i, word in enumerate(words):
        ordinal = re.fullmatch(r"([1-8])(?:st|nd|rd|th)", word)
        which = int(ordinal[1]) if ordinal else _ORDINALS.get(word)
        number = _NUMBER_WORDS.get(word) or (int(word) if re.fullmatch(r"[1-8]", word) else None)
        if word == "one" and (at(i + 1) == "of" or not (i == 0 or at(i - 1) in _JOINS | {"option", "options", "number"})):
            number = None                   # "the second one", "one of them"
        if which:
            numbers.append(which)
        elif number:
            before, after = at(i - 1), at(i + 1)
            if before == "first" and number > 1:                             # "the first two"
                numbers.extend(range(2, number + 1))
            elif before in ("-", "\u2013", "to") and numbers and at(i - 2) not in _JOINS | {""}:       # "1-3"
                unclear |= number < numbers[-1]
                numbers.extend(range(numbers[-1] + 1, number + 1))
            elif after in ("option", "options", "ones") or (after == "of" and at(i + 2) in ("them", "these")) \
                    or (before in ("all", "both") and after not in _JOINS):
                said.append(number)
            elif before == "the" and not after:
                unclear = True              # "the 2": the second one, or both?
            else:
                numbers.append(number)
        elif word in ("all", "both", "everything"):
            everything = True
            said += [2] if word == "both" else []
        elif word.isdigit():
            unclear = True                  # "52" is an HS chapter, "9" is no option
        elif word not in _PICK_FILLER and word not in _JOINS:
            return None
    if unclear:
        return []
    numbers = list(dict.fromkeys(numbers))
    if everything or said:
        if numbers:                         # "both 1 and 3" is clear, "all 1" is not
            return numbers if said == [len(numbers)] and max(numbers) <= count else []
        return list(range(1, count + 1)) if set(said) <= {count} else []
    return numbers if numbers and max(numbers) <= count else []


_MORE_CODES_RE = re.compile(r"(?i)\s*\band\s+\d+\s+more\b")          # a line of the list, copied: "edible nuts (HS 080121, 080122 and 21 more)"


def _named_options(options: List[Dict[str, Any]], reply: str) -> List[Dict[str, Any]]:
    """The options a reply names, when it says nothing else: "the machinery one", "3. Machinery" as in
    the list, but not "price of machinery" or "not machinery"."""
    said, chosen = f" {_pick_words(_MORE_CODES_RE.sub('', reply))} ", []
    for option in sorted(options, key=lambda o: -len(o["domain"])):      # "Organic Chemicals" before "Chemicals"
        name = f" {_pick_words(option['domain'])} "
        if name.strip() and name in said:
            said = said.replace(name, " ")
            chosen.append(option)
    if chosen:
        # The option's own number and chapters may stand next to its name, as they do in the list.
        own = {"hs", "full", "domain", "detected"} | {str(options.index(o) + 1) for o in chosen}
        own |= {c for o in chosen for c in o["hs_codes"] + (o.get("full_domain_hs_codes") or [])}
        return [] if set(said.split()) - own else [o for o in options if o in chosen]
    # A part of a name counts from the start of a word: "textile", but not "last" in "Plastics".
    part = [o for o in options if len(said.strip()) >= 4 and said.rstrip() in f" {_pick_words(o['domain'])}"]
    return part if len(part) == 1 else []


def _typed_codes(reply: str) -> List[str]:
    """HS codes when the whole reply is codes: "17, 18", "please use HS 5201".
    "10 biggest buyers of rice" is not HS 10, and "give me 10" is no code either."""
    text = (reply or "").lower().rstrip(" .!?")
    if _HS_WORD_RE.search(text) and not re.match(r"(?:please\s+)?(?:show|give)\b", text):       # "show HS 1006" is a question
        text = " ".join(w for w in text.split() if w.strip(".,;:!") not in _PICK_FILLER)
    if not re.fullmatch(r"(?:(?:hs|hsn|codes?|chapters?|headings?|and|please|\d[\d.]*\d)[\s,;:&]*)+", text):
        return []
    typed = [_norm_code(c) for c in re.findall(r"\d[\d.]*\d", text)]
    return typed if all(len(c) <= 10 for c in typed) else []


def _chosen_options(options: List[Dict[str, Any]], text: str) -> List[Dict[str, Any]]:
    chosen = [o for o in options if text.lower() == o["label"].lower()]
    return chosen or [options[n - 1] for n in _picked_numbers(text, len(options)) or []] or _named_options(options, text)


def _match_pick(pick: Dict[str, Any], reply: str):
    """(domain label, codes) for the user's reply: an option number, several option
    numbers ("1 and 3"), "all", an option label, a domain name, or typed HS prefixes
    like "HS 17, 18". (None, []) when the reply is none of these: never a guess."""
    text = " ".join((reply or "").split())
    chosen = _chosen_options(pick["options"], text)
    if chosen:
        codes = [c for o in chosen for c in (o.get("full_domain_hs_codes") or o["hs_codes"])]
        return ", ".join(o["domain"] for o in chosen), list(dict.fromkeys(codes))
    typed = _typed_codes(text)
    return ("User-typed HS", typed) if typed else (None, [])


_NEW_QUESTION_RE = re.compile(
    r"(?i)^(?:who|whom|which|what|how|where|when|why|show|list|top|give|find|compare|tell|is|are|do|does|did|"
    r"can|could|should|i\s+want|i\s+need|help|instead|forget|never\s*mind|cancel)\b"
)
# "how about option 2": about the options, so never a new question. "The last one" is too, but not
# in a longer question: "top buyers of rice in the last one year?"
_ABOUT_OPTIONS_RE = re.compile(r"(?i)\boptions?\s+(?:\d|one\b|two\b|three\b)")
_THAT_ONE_RE = re.compile(r"(?i)\b(?:which|that|this|first|second|third|last|other)\s+(?:options?|ones?)\b(?!\s+(?:year|quarter|month|week|day)s?\b)")
_SHORT_WORDS = 5
_UNSURE_RE = re.compile(r"(?i)\b(?:not\s+(?:so\s+)?sure|unsure|no\s+idea|do\s*n.?t\s+know|none\s+of)\b")
_PICK_MAX_WORDS = 12


def read_pick_reply(pick: Dict[str, Any], reply: str) -> str:
    """What the user did while the picker was open:
    "pick", "unclear" (ask again) or "new_question" (close the picker)."""
    text = " ".join((reply or "").split())
    if _match_pick(pick, text)[1]:
        return "pick"
    if _picked_numbers(text, len(pick["options"])) is not None or _ABOUT_OPTIONS_RE.search(text):
        return "unclear"
    if _THAT_ONE_RE.search(text) and (not text.endswith("?") or len(text.split()) <= _SHORT_WORDS):
        return "unclear"
    if text.endswith("?") or _NEW_QUESTION_RE.match(text) or len(text.split()) > _PICK_MAX_WORDS:
        return "new_question"
    # "please show buyers of rice" is a question too, although it starts with no question word.
    return "new_question" if len(text.split()) >= 4 and not _UNSURE_RE.search(text) else "unclear"


# =========================================================
# PUBLIC API
# =========================================================
def resolve_flow(flow: Dict[str, Any], sid: str,
                 recent: Optional[List[Dict[str, str]]] = None) -> Dict[str, Any]:
    """Resolve HS scope for every TRADE node of the flow.

    Returns {"flow": flow, "picker": None} when every node is done (node["hs_scope"] set),
    or {"flow": flow, "picker": {...}} when the user must pick a domain first.
    Re-entrant: call again after apply_picker_answer() to continue.
    Never raises on LLM / DB failure: a failed node just gets an empty scope.
    """
    nodes = [n for n in trade_nodes(flow) if not (n.get("hs_scope") or {}).get("done")]
    if not nodes:
        return {"flow": flow, "picker": None}

    STORE, SessionBusy = _store()
    need_terms = [n for n in nodes if n.get("hs_work") is None and "hs_terms" not in n]
    if need_terms:
        set_apart: Dict[str, Dict[str, Optional[List[str]]]] = {}
        for n in need_terms:
            n["hs_known"] = _known_codes(sid, node_query(n))
        extracted = extract_product_terms(need_terms, set_apart)
        for n in need_terms:
            n["hs_terms"] = _without_own_name(extracted.get(n["id"], []), node_query(n), _own_company(sid))
            # The user asked for both filters: then every product keeps its words beside the code.
            n["hs_set_apart"] = {} if _wants_both_filters(node_query(n)) else set_apart.get(n["id"], {})

    for node in nodes:
        try:
            with STORE.lock(sid):
                session = STORE.load(sid)
                if session is None:
                    node["hs_scope"] = _final_scope(None, error="engine session not found")
                    continue
                try:
                    work = node.get("hs_work")
                    if work is None:
                        work = _run_node(session, node, node.get("hs_terms") or [], recent or [])
                        node["hs_work"] = work
                    pick = _next_picker(session, node, work, bool(flow.get("hs_asked")))
                finally:
                    STORE.save(sid, session)
        except SessionBusy:
            node["hs_scope"] = _final_scope(node.get("hs_work"), error="session busy",
                                            set_apart=node.get("hs_set_apart"))
            continue
        except Exception as exc:
            _log("HS LAYER NODE FAILED", f"{node.get('id')}: {type(exc).__name__}: {exc}")
            node["hs_scope"] = _final_scope(node.get("hs_work"), error=str(exc),
                                            set_apart=node.get("hs_set_apart"))
            continue

        if pick:
            _log("HS LAYER PICKER", {"node": node["id"], "term": pick["term"], "options": pick["labels"]})
            return {"flow": flow, "picker": pick}
        node["hs_scope"] = _final_scope(work, set_apart=node.get("hs_set_apart"))
        _log("HS LAYER SCOPE", {"node": node["id"], **{k: v for k, v in node["hs_scope"].items() if k != "trace"}})

    return {"flow": flow, "picker": None}


def apply_picker_answer(flow: Dict[str, Any], sid: str, pick: Dict[str, Any], reply: str) -> Dict[str, Any]:
    """Record the user's domain pick on its node. Call resolve_flow() afterwards.
    A reply that is not a pick changes nothing: resolve_flow() then asks again."""
    node = next((n for n in trade_nodes(flow) if n.get("id") == pick["node_id"]), None)
    if node is None or node.get("hs_work") is None:
        return {"domain": None, "codes": []}
    work = node["hs_work"]
    domain, codes = _match_pick(pick, reply)
    if not codes and not flow.get("hs_unclear"):
        flow["hs_unclear"] = True               # asked once more, and never a third time
        return {"domain": None, "codes": []}
    if not codes:
        first = pick["options"][0]
        reply, domain, codes = first["label"], first["domain"], first.get("full_domain_hs_codes") or first["hs_codes"]
        work.setdefault("told", []).append(product_codes.as_read(
            pick["term"], domain, codes, [o["domain"] for o in pick["options"][1:]]))
    flow["hs_asked"] = True
    STORE, _ = _store()
    with STORE.lock(sid):
        session = STORE.load(sid)
        try:
            if work["queue"] and work["queue"][0] == pick["term"]:
                work["queue"].pop(0)
            if session is not None:
                lines = [o["line"] for o in _chosen_options(pick["options"], " ".join(reply.split())) if o.get("line")]
                with _TraceOn(session, work):
                    _save_pick(session, work, pick["term"], domain, codes, "picked by the user", [domain], lines)
        finally:
            if session is not None:
                STORE.save(sid, session)
    return {"domain": domain, "codes": codes}


def _words_and_codes(product: Dict[str, Any], words: Optional[List[str]], both: bool = False) -> Dict[str, Any]:
    """How to search a product. words: step 0's answer, given before the codes were known.
    When the codes come from shipment records, the validator has seen them, so it decides which
    codes also hold other goods. Only those need the words. Without any word from the AI, all
    words of the product: every record of a shared code would be far too much.
    A product of the checked table brings its own words, unless the user asks for the codes and the description (both)."""
    if product.get("line"):
        return {"line": None, "set_apart": None, "shared_codes": None} if both else {}
    if not product.get("judged", True) or words is None or "shared_codes" not in product:
        return {"set_apart": words if product.get("judged", True) else None, "shared_codes": None}
    shared = product["shared_codes"]
    term = str(product.get("term") or "")
    if not shared:
        return {"set_apart": [], "shared_codes": []}
    words = words or _set_apart_words(term, {term: product.get("set_apart") or []}, [term])
    return {"set_apart": words or hs_resolver._dedupe(re.findall(r"\w+", term.lower())), "shared_codes": shared}


def _settled(product: Dict[str, Any], both: bool) -> Dict[str, Any]:
    """The words beside the code, decided by code and not by the AI's mood (product_words.py)."""
    if both:
        return product
    try:
        return product_words.settle(product, _store()[0])
    except Exception as exc:
        _log("HS LAYER WORDS FAILED", f"{type(exc).__name__}: {exc}")
        return product


def _final_scope(work: Optional[Dict[str, Any]], error: str = "",
                 set_apart: Optional[Dict[str, Optional[List[str]]]] = None) -> Dict[str, Any]:
    work = work or {}
    words = {t.lower(): w for t, w in (set_apart or {}).items()}
    both = _wants_both_filters(work.get("query") or "")
    scope = {
        "done": True,
        # set_apart: words to search for beside the code; [] = the code alone; None = not judged
        # shared_codes: the only codes that need those words; None = all of them
        "products": [_settled({**copy.deepcopy(p), **_words_and_codes(p, words.get(str(p.get("term") or "").lower()), both)}, both)
                     for p in work.get("products") or []],
        "hs_only": list(work.get("hs_only") or []),
        "unscoped": list(work.get("unscoped") or []),
        "dropped": list(work.get("dropped") or []),
        "picks": list(work.get("picks") or []),
        "told": list(work.get("told") or []),
        "trace": work.get("trace"),
    }
    if error:
        scope["error"] = error
    return scope


def has_scope(scope: Optional[Dict[str, Any]]) -> bool:
    return bool(scope and (scope.get("products") or scope.get("hs_only")))


# =========================================================
# PER-ROUTE VIEWS OF THE SCOPE
# =========================================================
def truncate_for_comtrade(codes: List[str]) -> List[str]:
    """Comtrade stores HS at 2/4/6 digits: national codes longer than 6 digits keep their
    first 6. Shorter codes are left exactly as they are. Duplicates removed."""
    out = []
    for c in codes or []:
        d = _norm_code(c)
        if not d:
            continue
        out.append(d[:COMTRADE_HS_MAX_DIGITS] if len(d) > COMTRADE_HS_MAX_DIGITS else d)
    return hs_resolver._dedupe(out)


def for_route(scope: Optional[Dict[str, Any]], route: str) -> Optional[Dict[str, Any]]:
    """The scope a route should see. COMTRADE: every code cut to 6 digits."""
    if not has_scope(scope):
        return None
    view = {
        "products": [{"term": p["term"], "asked": p.get("asked"), "codes": list(p["codes"]), "source": p.get("source", ""),
                      "set_apart": p.get("set_apart"), "shared_codes": p.get("shared_codes"),
                      "statistics_codes": p.get("statistics_codes"), "line": p.get("line")}
                     for p in scope.get("products") or []],
        "hs_only": list(scope.get("hs_only") or []),
    }
    if str(route).upper() == "COMTRADE":
        for p in view["products"]:
            # Country statistics can't be searched by a word: use the codes that are the product, if there are any.
            shared = p.get("shared_codes") or []
            own = p.get("statistics_codes") or [c for c in p["codes"] if shared and c not in shared]
            p["left_out"] = truncate_for_comtrade([c for c in p["codes"] if c in shared and c not in own]) if own else []
            p["codes"] = truncate_for_comtrade(own or p["codes"])
        view["hs_only"] = truncate_for_comtrade(view["hs_only"])
        view["products"] = [p for p in view["products"] if p["codes"]]
    return view


def comtrade_contract(scope: Optional[Dict[str, Any]]) -> str:
    """Contract block appended to a COMTRADE question (codes already 6-digit or shorter)."""
    view = for_route(scope, "COMTRADE")
    if not view or not (view["products"] or view["hs_only"]):
        return ""
    lines = [
        f"{SCOPE_HEADER} (AUTHORITATIVE; INTERNAL)",
        "HS codes below were resolved upstream (national codes longer than 6 digits were cut to "
        "their first 6). Copy them exactly; do not infer, broaden or narrow them.",
        "Each product keeps its own code list: td.cmd_code IN (...). Never move a code to another product.",
    ]
    for p in view["products"]:
        lines.append(f"Product: {p['term']} -> HS {', '.join(p['codes'])}")
        if p.get("left_out"):
            lines.append(f"Note: {p['term']} is also traded under HS {', '.join(p['left_out'])}, together with other goods. "
                         "Country statistics can't tell them apart, so these codes are left out. Say so in the answer.")
        elif p.get("set_apart"):
            part = (product_codes.table()[0].get(p.get("line")) or {}).get("part")
            lines.append(f"Note: country statistics have no code for {p['term']} alone. The figures cover "
                         + (f"everything under the code, and about {part:.0%} of its shipments are {p['term']}." if part else "everything under the code.")
                         + " Say so in the answer.")
        elif p.get("set_apart") is None and any(len(c) < COMTRADE_HS_MAX_DIGITS for c in p["codes"]):
            lines.append(f"Note: this code can hold other goods than {p['term']}. Say in the answer that the "
                         "figures cover everything under the code.")
    if view["hs_only"]:
        lines.append(f"HS-only scope (no product label): HS {', '.join(view['hs_only'])}")
    return "\n".join(lines)


def no_un_figures(scope: Optional[Dict[str, Any]], question: str = "") -> str:
    """Why shipment records must answer instead of UN Comtrade, or "": a product without a code of its own would get the total
    of everything under its codes. Moringa would come out about a hundred times too big. question: only the products it names."""
    if not has_scope(scope):
        return ""
    products = _asked_about(question, scope) if question else scope["products"]
    small = [p for p in products if p.get("shared_codes") and product_codes.too_small_a_part(p.get("line"))]
    if not small:
        return ""
    names = " and ".join(hs_resolver._dedupe([str(p["term"]).lower() for p in small]))
    codes = product_codes.short_codes(truncate_for_comtrade([c for p in small for c in p["codes"]]))
    return (f"UN Comtrade has no code for {names} alone: most of the trade under {codes} is other goods. These figures come from shipment records, "
            "which can be searched by the product's name. They hold only the countries that publish their shipments, so the whole trade is larger.")


def _codes_in_short(codes: List[str]) -> str:
    """"HS 080131, 080132", or "13 codes under HS 7304, 7305, 7306"."""
    if len(codes) <= product_codes.SHOWN_CODES:
        return f"HS {', '.join(codes)}"
    return f"{len(codes)} codes under HS {', '.join(sorted({c[:4] for c in codes}))}"


def thinking_note(scope: Optional[Dict[str, Any]]) -> str:
    """Note with the codes in words, for a caller that appends it to the question and doesn't pass
    scope= to thinking_master.run (exira_core/chat.py). With scope=, thinking_products() is used."""
    view = for_route(scope, "THINKING")
    if not view:
        return ""
    parts = []
    for p in view["products"]:
        shared, words = p.get("shared_codes"), p.get("set_apart")
        own = [c for c in p["codes"] if c not in (p["codes"] if shared is None else shared)]
        text = f"{p['term']} = HS {', '.join(p['codes'])}"
        if words is None:
            how = "also match the product's words in the description"
        elif not words:
            how = "search by the HS code alone, without the product's name"
        else:
            some = " and ".join(w.replace("|", " or ") for w in words).upper()
            how = (f"HS {', '.join(own)} alone; the other codes only for records whose description says {some}" if own
                   else f"only records whose description says {some}")
        parts.append(f"{text} ({how})")
    if view["hs_only"]:
        parts.append(f"HS {', '.join(view['hs_only'])}")
    return ("Resolved HS scope (copy the codes and the note beside each product into every sub-question; for country-level / "
            "Comtrade sub-questions use the first 6 digits): " + "; ".join(parts) + ".")


def thinking_products(scope: Optional[Dict[str, Any]]) -> str:
    """What the thinking engine reads about the products of its question. It writes their names,
    and sub_question() adds the codes."""
    view = for_route(scope, "THINKING")
    if not view:
        return ""
    lines = []
    if view["products"]:
        names = "; ".join(f"{p['term']} ({_codes_in_short(p['codes'])})" for p in view["products"])
        lines.append(f"Products whose HS codes are already chosen: {names}. In a sub-question for a database, write the product's name exactly as "
                     "it stands here and leave its HS codes out: the system adds its complete filter. Write an HS code only when the "
                     "sub-question is about a part of the product, for example one of these codes alone.")
    if view["hs_only"]:
        lines.append(f"HS codes that the user gave without a product: HS {', '.join(view['hs_only'])}. Write them in every sub-question that needs them.")
    return "\n".join(lines)


def _narrowed(codes: Optional[List[str]], typed: List[str]) -> Optional[List[str]]:
    """The codes of a list that belong to the typed ones: HS 7304 keeps 730411 of the list, and HS 100630 is a part of its 1006."""
    if codes is None:
        return None
    return hs_resolver._dedupe([code if code.startswith(t) else t for code in codes for t in typed if code.startswith(t) or t.startswith(code)])


def _asked_about(question: str, scope: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The products of the scope that this sub-question names, in any of their names. When it also names codes, only those."""
    products = for_route(scope, "THINKING")["products"]
    names: Dict[str, List[int]] = {}
    for i, p in enumerate(products):
        for name in {product_codes.plain_name(n) for n in [p["term"], p.get("asked"), *product_codes.names_of(p.get("line"))] if n}:
            names.setdefault(name, []).append(i)
    for i, p in enumerate(products):                    # "organic honey" isn't in the table: "honey" is what the AI may call it
        if not p.get("line"):
            names.setdefault(product_codes.plain_name(p["term"]).split(" ")[-1], [i])
    named = [products[i] for i in product_codes.named_in(question, names)]
    if products and not named:
        print(f"[HS_LAYER] the sub-question names none of the chosen products, so it gets no HS codes: {question[:160]}")
    # Only numbers that are written as codes: "the last 12 months" is not HS 12.
    typed = [c for m in hs_resolver.explicit_mentions(question) for c in m["codes"]] + re.findall(r"\b\d{6,}\b", question)
    out = []
    for p in named:
        codes = _narrowed(p["codes"], typed)
        if codes:
            shared = _narrowed(p["shared_codes"], typed)
            p = {**p, "codes": codes, "shared_codes": shared, "statistics_codes": _narrowed(p["statistics_codes"], typed),
                 "set_apart": [] if p["shared_codes"] and not shared else p["set_apart"]}
        out.append(p)
    return out


def sub_question(question: str, scope: Optional[Dict[str, Any]], route: str) -> str:
    """A question of the thinking engine with the contract of the products it names: the same one that
    the shipment tool and the UN tool get for a question of the user."""
    products = _asked_about(question, scope) if has_scope(scope) else []
    if not products:
        return question
    if route == "COMTRADE":
        contract = comtrade_contract({"products": products})
        return f"{question}\n\n{contract}" if contract else question
    eng = _engine()
    return eng.build_product_scopes_context(
        question, {"active_focus": {"external_hs_scope": {"products": products}}}, [p["term"] for p in products],
        explicit_hs_overrides={eng.normalize_product_key(p["term"]): p["codes"] for p in products}, hs_only_codes=[])


def what_was_assumed(flow: Optional[Dict[str, Any]]) -> str:
    """What the user must read below the answer: which meaning of a word was used, and what else it could be."""
    told = [line for node in (flow or {}).get("questions") or [] for line in (node.get("hs_scope") or {}).get("told") or []]
    return "\n".join(hs_resolver._dedupe(told))


def strip_contract(text: str) -> str:
    """Question text without an appended contract block."""
    return (text or "").split(f"\n\n{SCOPE_HEADER}", 1)[0].rstrip()


def decider_summary(scope: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Small view of a node's scope for the trade decider."""
    if not has_scope(scope):
        return None
    return {
        "products": {p["term"]: p["codes"] for p in scope.get("products") or []},
        "hs_only": list(scope.get("hs_only") or []),
        "comtrade_6_digit": {p["term"]: p["codes"] for p in (for_route(scope, "COMTRADE") or {}).get("products", [])},
    }