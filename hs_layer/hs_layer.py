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
        └── THINKING  gets thinking_note(hs_scope)      (its own sub-steps skip this layer)

Per TRADE question:

    STEP 0  EXTRACT   one LLM call for ALL TRADE nodes of the message → product_terms
                      parse_explicit_hs links each written code to its own product
        ├── no product, no HS          → no scope
        ├── HS only                    → hs_only codes, as written
        ├── product + its own HS       → those codes, as written
        └── product without a code     → LADDER (hs_resolver.py)
                1 CACHE → 2 PROFILE → 3 COMPANY DATA (+ % rule)
                → 4 ALL RECORDS (+ % rule) → 5 WEB → 6 PICKER (this module)

    PICKER  HS2 domain picker. resolve_flow() returns {"picker": {...}}; the app shows the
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

from hs_layer import hs_resolver

# =========================================================
# CONFIG
# =========================================================
HS_EXTRACT_MODEL = (os.getenv("HS_EXTRACT_MODEL") or os.getenv("GEMINI_MODEL") or "google/gemini-2.5-flash").strip()
HS_EXTRACT_MAX_TOKENS = int(os.getenv("HS_EXTRACT_MAX_TOKENS", "1500"))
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

QUESTIONS (JSON):
{questions}

Return ONLY this JSON (no prose, no markdown):
{{"nodes": [{{"id": "<question id>", "product_terms": ["<product>", ...]}}]}}
"""


def extract_product_terms(nodes: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """{node_id: [product terms]} for every node, in ONE LLM call. Never raises:
    on failure every node gets [] (explicit HS codes are still parsed)."""
    if not nodes:
        return {}
    questions = [{"id": n["id"], "question": node_query(n)} for n in nodes]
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
            out[nid] = hs_resolver._dedupe([t for t in terms if not eng.is_non_product_term(t)])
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
        if codes:
            work["products"].append({
                "term": entry["product"],
                "codes": hs_resolver._dedupe(codes),
                "source": entry.get("source") or "",
                "meaning": entry.get("meaning") or "",
            })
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


def _next_picker(session: Dict[str, Any], node: Dict[str, Any], work: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Walk the node's queue. Returns a picker request, or None when the queue is empty."""
    with _TraceOn(session, work):
        return _next_picker_inner(session, node, work)


def _next_picker_inner(session: Dict[str, Any], node: Dict[str, Any], work: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    eng = _engine()
    while work["queue"]:
        term = work["queue"][0]
        options = eng.build_domain_options(eng.run_hs2_probe_sql(term))
        if len(options) > 1:
            text = eng.build_domain_clarification_text(term, options)
            return {
                "node_id": node["id"],
                "term": term,
                "question": text,
                "options": options,
                "labels": [o["label"] for o in options],
            }
        work["queue"].pop(0)
        if len(options) == 1:
            codes = options[0].get("full_domain_hs_codes") or options[0]["hs_codes"]
            _save_pick(session, work, term, options[0]["domain"], codes,
                       "only one HS domain found: auto-selected", [options[0]["domain"]])
        else:
            hs_resolver.record_picker(session, eng.normalize_product_key, term, [],
                                      "no matching shipments in the probe window: runs without HS scope")
            hs_resolver.mark_unscoped(session, eng.normalize_product_key(term))
            work["unscoped"].append(term)
    return None


def _save_pick(session: Dict[str, Any], work: Dict[str, Any], term: str, domain: str,
               codes: List[str], note: str, domains: Optional[List[str]] = None) -> None:
    eng = _engine()
    codes = hs_resolver._dedupe([_norm_code(c) for c in codes if _norm_code(c)])
    eng.save_product_scope(session, term, [{"domain": domain, "selected_hs_codes": codes}])
    hs_resolver.record_picker(session, eng.normalize_product_key, term, codes, note, domains or [domain])
    work["products"].append({"term": term, "codes": codes, "source": hs_resolver.SRC_PICKER, "meaning": domain})
    work["picks"].append({"term": term, "domain": domain, "codes": codes})


def _match_pick(pick: Dict[str, Any], reply: str):
    """(domain label, codes) for the user's reply: an option number, an option label,
    a domain name, or typed HS prefixes like "HS 17, 18"."""
    options = pick["options"]
    text = (reply or "").strip()
    if text.isdigit() and 1 <= int(text) <= len(options):
        o = options[int(text) - 1]
        return o["domain"], (o.get("full_domain_hs_codes") or o["hs_codes"])
    low = text.lower()
    for o in options:
        if low in (o["label"].lower(), o["domain"].lower()) or o["domain"].lower() in low:
            return o["domain"], (o.get("full_domain_hs_codes") or o["hs_codes"])
    typed = re.findall(r"\b\d{2,10}\b", text)
    if typed and re.search(r"(?i)\bhs\b|^\s*\d", text):
        return "User-typed HS", typed
    o = options[0]
    return o["domain"], (o.get("full_domain_hs_codes") or o["hs_codes"])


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
        extracted = extract_product_terms(need_terms)
        for n in need_terms:
            n["hs_terms"] = extracted.get(n["id"], [])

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
                    pick = _next_picker(session, node, work)
                finally:
                    STORE.save(sid, session)
        except SessionBusy:
            node["hs_scope"] = _final_scope(node.get("hs_work"), error="session busy")
            continue
        except Exception as exc:
            _log("HS LAYER NODE FAILED", f"{node.get('id')}: {type(exc).__name__}: {exc}")
            node["hs_scope"] = _final_scope(node.get("hs_work"), error=str(exc))
            continue

        if pick:
            _log("HS LAYER PICKER", {"node": node["id"], "term": pick["term"], "options": pick["labels"]})
            return {"flow": flow, "picker": pick}
        node["hs_scope"] = _final_scope(work)
        _log("HS LAYER SCOPE", {"node": node["id"], **{k: v for k, v in node["hs_scope"].items() if k != "trace"}})

    return {"flow": flow, "picker": None}


def apply_picker_answer(flow: Dict[str, Any], sid: str, pick: Dict[str, Any], reply: str) -> Dict[str, Any]:
    """Record the user's domain pick on its node. Call resolve_flow() afterwards."""
    node = next((n for n in trade_nodes(flow) if n.get("id") == pick["node_id"]), None)
    if node is None or node.get("hs_work") is None:
        return {"domain": None, "codes": []}
    work = node["hs_work"]
    domain, codes = _match_pick(pick, reply)
    STORE, _ = _store()
    with STORE.lock(sid):
        session = STORE.load(sid)
        try:
            if work["queue"] and work["queue"][0] == pick["term"]:
                work["queue"].pop(0)
            if session is not None:
                with _TraceOn(session, work):
                    _save_pick(session, work, pick["term"], domain, codes, "picked by the user", [domain])
        finally:
            if session is not None:
                STORE.save(sid, session)
    return {"domain": domain, "codes": codes}


def _final_scope(work: Optional[Dict[str, Any]], error: str = "") -> Dict[str, Any]:
    work = work or {}
    scope = {
        "done": True,
        "products": copy.deepcopy(work.get("products") or []),
        "hs_only": list(work.get("hs_only") or []),
        "unscoped": list(work.get("unscoped") or []),
        "dropped": list(work.get("dropped") or []),
        "picks": list(work.get("picks") or []),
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
        "products": [{"term": p["term"], "codes": list(p["codes"]), "source": p.get("source", "")}
                     for p in scope.get("products") or []],
        "hs_only": list(scope.get("hs_only") or []),
    }
    if str(route).upper() == "COMTRADE":
        for p in view["products"]:
            p["codes"] = truncate_for_comtrade(p["codes"])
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
    if view["hs_only"]:
        lines.append(f"HS-only scope (no product label): HS {', '.join(view['hs_only'])}")
    return "\n".join(lines)


def thinking_note(scope: Optional[Dict[str, Any]]) -> str:
    """Plain note appended to a THINKING question so its sub-questions can carry the codes."""
    view = for_route(scope, "THINKING")
    if not view:
        return ""
    parts = [f"{p['term']} = HS {', '.join(p['codes'])}" for p in view["products"]]
    if view["hs_only"]:
        parts.append(f"HS {', '.join(view['hs_only'])}")
    return ("Resolved HS scope (use these codes in sub-questions; for country-level / Comtrade "
            "sub-questions use their first 6 digits): " + "; ".join(parts) + ".")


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
