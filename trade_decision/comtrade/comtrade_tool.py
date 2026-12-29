# trade_decision/comtrade/comtrade_tool.py
"""
comtrade: text2sql over UN Comtrade country-level goods trade (VeloDB database `comtrade`).

Modelled on trade_decision/text2sql/text2sql_tool.py, but standalone: it imports nothing
from text2sql/ (only the shared session store).

Two ways in
-----------
1) Stateful (main COMTRADE route, called by the trade decision layer):

    from trade_decision import comtrade
    resp = comtrade.send(sid, "India's exports of HS 1006 to the world in 2025")
    if resp["state"] == "AWAITING_CONFIRMATION":
        resp = comtrade.confirm(sid, "proceed")

   State lives in the SAME engine session as text2sql (same session_id, shared Redis /
   memory store), in its own section:  session["comtrade"] = {...}
   text2sql's part of the session (active_focus, conversation_last_10, ...) is never
   written here; user_memory is READ from session["active_focus"]["user_memory"].

       message
         │  load session["comtrade"]
         ▼
       pending clarification? ── yes → original query + "Clarification answer: ..."
         │
         ▼
       pending country pick? ── yes → user's reply → cache name → saved in country_picks
         │                                 → PRE-CHECK again (below)
         ▼
       Normalize → Trade Agent ── ANSWER_DIRECT      → answer
                               ├─ ASK_CLARIFICATION  → save pending, return clarification
                               └─ CONFIRM_QUERY
                                    ▼
                                  PRE-CHECK (comtrade_ref.py): reference cache file (monthly)
                                    → entity extract (LLM) → country codes (+ this session's
                                    country_picks) → unit check S8 → entity contract
                                    ├─ a country not in the table → "Did you mean: A; B; C?"
                                    │    (clarification, data.options = the names)
                                    └─ all resolved → AWAITING_CONFIRMATION
                                                      (the app auto-proceeds, like text2sql)
       confirm("proceed")
         ▼
       saved entity contract (no second pre-check)
         ▼
       Prompt A (codes-only SQL) → VeloDB comtrade → Prompt B fixes (retries)
         → NAME ENRICH (comtrade_ref.enrich_rows: codes → names from the cache)
         → Prompt C (answer + chart)
         ▼
       Followup Agent → save history → messages

   Responses use the same message format as text2sql
   ({"session_id", "state", "messages": [{"type", "content", "data"}]}), so the app's
   consume() reads both the same way.

2) Stateless (thinking layer):

    from trade_decision.comtrade import run
    out = run("Top 10 importers of HS 0901 in 2025")
    # {"stage", "narrative", "visualization", "sql", "rows", "cols", "error", ...}

   Normalize → PRE-CHECK → Prompt A → VeloDB → Prompt B fixes → Prompt C. No agent,
   no follow-ups, no session. A country not in the table cannot be asked about here: it is
   listed as Unresolved in the contract and Prompt A returns no rows for it.

HS codes
    - Resolved by the HS layer above the routes (hs_layer/). The caller passes the
      ready contract text (codes already cut to 6 digits) as hs_contract=...; it is
      appended to the query that Prompt A runs, never shown to the Trade Agent.
      comtrade gets an empty product_hs_memory and never shows an HS picker.

Not done here (by design, for now)
    - The Product Scope Resolver prompt is kept in the prompts file but not called.
    - Country / null coverage notes.

CLI (from the project root):
    python -m trade_decision.comtrade.comtrade_tool                  # chat, stateful
    python -m trade_decision.comtrade.comtrade_tool -q "question"    # one stateful turn (auto-proceed)
    python -m trade_decision.comtrade.comtrade_tool -q "..." --run   # stateless pipeline (thinking path)
    python -m trade_decision.comtrade.comtrade_tool -q "..." --plan --json out.json

.env
    COMTRADE_VELODB_DATABASE      default "comtrade"
    COMTRADE_VELODB_HOST/PORT/USER/PASSWORD   default: the shared VELODB_* values
    COMTRADE_MODEL                default: GEMINI_MODEL
    COMTRADE_ENTITY_MODEL         pre-check entity extract; default: COMTRADE_MODEL
    COMTRADE_REF_REFRESH_DAYS     reference cache file age before reload, default 30
    COMTRADE_<NAME>_MAX_TOKENS    default: the shared <NAME>_MAX_TOKENS, then a built-in value
    COMTRADE_MAX_SQL_FIX_ATTEMPTS default: MAX_SQL_FIX_ATTEMPTS, then 3
    DEBUG_COMTRADE                default: DEBUG_TRADE
"""

import argparse
import datetime
import json
import os
import re
import time
import uuid
from decimal import Decimal
from trade_decision.evidence_quality import (
    correct_insufficient_history, contract_hs_codes, verify_sql_hs, sql_hs_scope_error,
    sql_structure_error, product_reference, comtrade_scope_probe, seasonality_status,
)
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pymysql
import requests
from dotenv import load_dotenv

from trade_decision.session_store import STORE as SESSION_STORE, SessionBusy
from trade_decision.comtrade import comtrade_ref
from trade_decision.comtrade.comtrade_prompts.comtrade_prompts_all import (
    FOLLOWUP_AGENT_PROMPT_TEMPLATE,
    NORMALIZE_PROMPT_TEMPLATE,
    PROMPT_A_SKELETON_BIBLE,
    PROMPT_A_TEMPLATE,
    PROMPT_B_TEMPLATE,
    PROMPT_C_TEMPLATE,
    TRADE_AGENT_PROMPT_TEMPLATE,
)

# =========================================================
# PATHS / ENV
# =========================================================
BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parents[1]          # trade_decision/comtrade -> project root
load_dotenv(PROJECT_ROOT / ".env")


def _env(own: str, shared: str, default: str) -> str:
    return (os.getenv(own) or os.getenv(shared) or default).strip()


def _env_int(own: str, shared: str, default: int) -> int:
    return int(_env(own, shared, str(default)))


# =========================================================
# CONSTANTS / CONFIG
# =========================================================
SESSION_KEY = "comtrade"                     # section inside the shared engine session
HS_CONTRACT_HEADER = "SYSTEM_RESOLVED_PRODUCT_FILTER_CONTRACT"

HISTORY_TURNS = 10
EXECUTED_TRADE_HISTORY_LIMIT = 5
GENERAL_TRADE_QA_HISTORY_LIMIT = 5
RESULT_ROWS_MEMORY_LIMIT = 10
RESULT_ROWS_TRACE_LIMIT = 100

# Same strings as text2sql, so callers can check states the same way.
STATE_IDLE = "IDLE"
STATE_AWAITING_CLARIFICATION = "AWAITING_CLARIFICATION"
STATE_AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
STATE_READY = "READY_FOR_NEW_QUERY"

OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY") or "").strip()
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL = _env("COMTRADE_MODEL", "GEMINI_MODEL", "google/gemini-2.5-flash")

DEBUG = _env("DEBUG_COMTRADE", "DEBUG_TRADE", "1") not in {"0", "false", "False", ""}

NORMALIZE_MAX_TOKENS = _env_int("COMTRADE_NORMALIZE_MAX_TOKENS", "NORMALIZE_MAX_TOKENS", 3000)
TRADE_AGENT_MAX_TOKENS = _env_int("COMTRADE_TRADE_AGENT_MAX_TOKENS", "TRADE_AGENT_MAX_TOKENS", 8000)
FOLLOWUP_AGENT_MAX_TOKENS = _env_int("COMTRADE_FOLLOWUP_AGENT_MAX_TOKENS", "FOLLOWUP_AGENT_MAX_TOKENS", 2500)
PROMPT_A_MAX_TOKENS = _env_int("COMTRADE_PROMPT_A_MAX_TOKENS", "PROMPT_A_MAX_TOKENS", 30000)
PROMPT_B_MAX_TOKENS = _env_int("COMTRADE_PROMPT_B_MAX_TOKENS", "PROMPT_B_MAX_TOKENS", 8000)
PROMPT_C_MAX_TOKENS = _env_int("COMTRADE_PROMPT_C_MAX_TOKENS", "PROMPT_C_MAX_TOKENS", 8000)

MAX_SQL_FIX_ATTEMPTS = _env_int("COMTRADE_MAX_SQL_FIX_ATTEMPTS", "MAX_SQL_FIX_ATTEMPTS", 3)
TRANSIENT_RETRY_DELAY_SECONDS = float(_env("COMTRADE_VELODB_TRANSIENT_RETRY_DELAY_SECONDS",
                                           "VELODB_TRANSIENT_RETRY_DELAY_SECONDS", "1.0"))
COMTRADE_AVAILABILITY_CACHE_SECONDS = _env_int(
    "COMTRADE_AVAILABILITY_CACHE_SECONDS",
    "COMTRADE_AVAILABILITY_CACHE_SECONDS",
    300,
)

_COMTRADE_AVAILABILITY_CACHE: Dict[str, Any] = {
    "loaded_at": 0.0,
    "latest_year": None,
    "latest_month_key": None,
}

# ---------------- VeloDB (Apache Doris, MySQL protocol) ----------------
VELODB_HOST = _env("COMTRADE_VELODB_HOST", "VELODB_HOST", "")
VELODB_PORT = _env_int("COMTRADE_VELODB_PORT", "VELODB_PORT", 9030)
VELODB_USER = _env("COMTRADE_VELODB_USER", "VELODB_USER", "")
VELODB_PASSWORD = os.getenv("COMTRADE_VELODB_PASSWORD") or os.getenv("VELODB_PASSWORD") or ""
VELODB_DATABASE = (os.getenv("COMTRADE_VELODB_DATABASE") or "comtrade").strip()

# =========================================================
# SCHEMA CONTEXT (Trade Agent grounding + Prompt B)
# =========================================================
SCHEMA_CONTEXT = """SCHEMA_CONTEXT (for grounding only)
Engine: VeloDB (Apache Doris) - MySQL-compatible SQL dialect. Database: comtrade (UN Comtrade goods trade, HS up to 6 digits).
Fact tables (same columns): comtrade_yearly (annual, ref_month = 52), comtrade_monthly (ref_month 1..12)
- ref_year, ref_month: time (integers; no date column)
- reporter_code: country whose trade is reported
- flow_code: 'X' export / 'M' import, relative to the reporter
- partner_code: trading partner country; 0 = World
- cmd_code: HS code at 2, 4 or 6 digits (leading zeros kept)
- mot_code: mode of transport (0 = all)
- qty_unit_code, qty: quantity in its reported unit
- net_wgt: net weight in kg
- primary_value: trade value in USD
Reference tables: ref_country (country names / ISO codes), ref_qty_unit (unit labels)
No companies, buyers, sellers, ports, states, cities or shipments exist in this data.
"""

SCHEMA_DESCRIPTION = """Engine: VeloDB (Apache Doris) - MySQL-compatible SQL dialect
Database: comtrade
Fact tables (identical columns; use exactly one per query, alias td):
  comtrade_yearly  (annual rows, ref_month = 52)
  comtrade_monthly (monthly rows, ref_month = 1..12)
Columns:
- ref_year (smallint)
- ref_month (smallint)
- reporter_code (int)
- flow_code (varchar; 'M' or 'X')
- partner_code (int; 0 = World)
- partner2_code (int; always 0)
- cmd_code (varchar; digit-only HS code, leading zeros preserved)
- customs_code (varchar; always 'C00')
- mot_code (int; 0 = all modes, 1000 Sea, 2000 Air, 3100 Rail, 3200 Road)
- qty_unit_code (int)
- qty (decimal(28,6))
- net_wgt (decimal(28,6); kg)
- primary_value (decimal(28,6); USD)
Reference tables:
- ref_country: country_code (int), name, comtrade_name, iso2, iso3, kind, is_reporter, is_partner, expired_date
- ref_qty_unit: qty_unit_code (int), abbr, description
"""

# =========================================================
# UTIL
# =========================================================
def now_ms() -> int:
    return int(time.time() * 1000)


def current_date_iso() -> str:
    return datetime.date.today().isoformat()


def current_date_pretty() -> str:
    return datetime.date.today().strftime("%B %d, %Y")


def has_real_prompt(template: str) -> bool:
    return bool(template and template.strip())


def strip_markdown_fences(text: str) -> str:
    s = (text or "").strip()
    s = re.sub(r"^```(?:sql|json)?\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*```$", "", s)
    return s.strip()


def strip_sql_end(text: str) -> str:
    s = (text or "").strip()
    s = re.sub(r"\n?\s*SQL_END\s*$", "", s, flags=re.IGNORECASE)
    return s.strip()


def convert_decimals(obj):
    if isinstance(obj, list):
        return [convert_decimals(x) for x in obj]
    if isinstance(obj, dict):
        return {k: convert_decimals(v) for k, v in obj.items()}
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, (datetime.date, datetime.datetime)):
        return obj.isoformat()
    return obj


def extract_json_object(text: str) -> Dict[str, Any]:
    if not text:
        return {}
    cleaned = strip_markdown_fences(text).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            return json.loads(cleaned[start:end + 1])
        raise


def parse_json_strict(text: str) -> Dict[str, Any]:
    raw = (text or "").strip()
    try:
        return json.loads(strip_markdown_fences(raw))
    except Exception:
        m = re.search(r"(?s)\{.*\}", raw)
        if m:
            return json.loads(m.group(0))
    raise RuntimeError("Model did not return valid JSON")


def clean_narrative_answer(text: str) -> str:
    s = (text or "").strip()
    return re.sub(r"(?is)^\s*Narrative Answer\s*:?\s*", "", s).strip()


def dedupe_preserve(items: List[str]) -> List[str]:
    seen, out = set(), []
    for q in items or []:
        if not isinstance(q, str):
            continue
        key = re.sub(r"\s+", " ", q.strip()).lower()
        if key and key not in seen:
            seen.add(key)
            out.append(q.strip())
    return out


def normalize_question_key(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower().rstrip("?"))


def trim_json_for_memory(value: Any, max_list_items: int = RESULT_ROWS_MEMORY_LIMIT,
                         max_str_len: int = 5000) -> Any:
    if isinstance(value, list):
        return [trim_json_for_memory(v, max_list_items, max_str_len) for v in value[:max_list_items]]
    if isinstance(value, dict):
        return {k: trim_json_for_memory(v, max_list_items, max_str_len) for k, v in value.items()}
    if isinstance(value, str) and len(value) > max_str_len:
        return value[:max_str_len] + "..."
    return value


def dbg(label: str, value: Any):
    if not DEBUG:
        return
    print(f"\n{'=' * 20} COMTRADE {label} {'=' * 20}")
    if isinstance(value, (dict, list)):
        print(json.dumps(value, indent=2, ensure_ascii=False, default=str)[:4000])
    else:
        print(str(value)[:4000])


# Explicit HS digits in the user's words ("HS 0901", "HS codes 0901, 0902", "chapter 09").
_HS_MENTION_RE = re.compile(
    r"(?i)\b(?:hs|hts|hs\s*code|hs\s*codes|chapter|heading|subheading|commodity\s*code)s?\s*[:#]?\s*"
    r"(\d{2,16}(?:\s*(?:,|/|and|&|or)\s*\d{2,16})*)"
)


def extract_explicit_hs_codes(text: str) -> List[str]:
    codes: List[str] = []
    for m in _HS_MENTION_RE.finditer(text or ""):
        codes.extend(re.findall(r"\d{2,16}", m.group(1)))
    return dedupe_preserve(codes)


# =========================================================
# MESSAGES (same shapes as text2sql)
# =========================================================
def msg_answer(content: str, data: Optional[dict] = None) -> Dict[str, Any]:
    return {"type": "answer", "content": content, "data": data or {}}


def msg_clarification(content: str, data: Optional[dict] = None) -> Dict[str, Any]:
    return {"type": "clarification", "content": content, "data": data or {}}


def msg_confirm(resolved_query: str) -> Dict[str, Any]:
    return {"type": "confirm", "content": "Confirm:", "data": {"resolved_query": resolved_query}}


def msg_followup(items: List[str], title: str = "Suggested questions:", limit: Optional[int] = 3) -> Dict[str, Any]:
    safe_items = items or []
    if limit is not None:
        safe_items = safe_items[:limit]
    return {"type": "followup", "content": title, "data": {"items": safe_items}}


def _response(sid: str, sec: Dict[str, Any], messages: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"session_id": sid, "state": sec["state"], "route": "COMTRADE", "messages": messages}


def _error(message: str) -> Dict[str, Any]:
    return {"error": message}


# =========================================================
# SESSION SECTION  (session["comtrade"])
# =========================================================
def new_comtrade_state() -> Dict[str, Any]:
    return {
        "state": STATE_IDLE,
        "conversation_last_10": [],
        "pending_query_text": None,
        "pending_clarification": None,
        "pending_clarification_query": None,
        "executed_trade_history": [],
        "general_trade_qa_history": [],
        "last_executed_query_text": None,
        "last_executed_answer": None,
        "last_trace": None,
        "last_followups_sets": [],
        "active_hs_contract": "",
        "country_picks": {},          # norm(user wording) → ref_country name the user picked
        "pending_country": None,      # open "did you mean" question (see _country_gate)
        "pending_entity": None,       # {"contract", "trace"} saved at confirm time
    }


def strip_hs_contract(text: str) -> str:
    """Question text without any appended SYSTEM_RESOLVED_* contract (HS or entity)."""
    return (text or "").split("\n\nSYSTEM_RESOLVED_", 1)[0].rstrip()


def with_hs_contract(query: str, contract: str) -> str:
    base = strip_hs_contract(query)
    return f"{base}\n\n{contract}" if contract else base


def section(session: Dict[str, Any]) -> Dict[str, Any]:
    """Return session["comtrade"], creating it (or any missing key) on first use."""
    sec = session.get(SESSION_KEY)
    if not isinstance(sec, dict):
        sec = new_comtrade_state()
        session[SESSION_KEY] = sec
    for key, value in new_comtrade_state().items():
        sec.setdefault(key, value)
    return sec


def user_memory(session: Dict[str, Any]) -> Dict[str, Any]:
    """User / company memory, owned by text2sql's active_focus (read-only here)."""
    return ((session or {}).get("active_focus") or {}).get("user_memory") or {}


def append_turn(sec: Dict[str, Any], role: str, content: str):
    sec["conversation_last_10"].append({"role": role, "content": content, "ts": now_ms()})
    sec["conversation_last_10"] = sec["conversation_last_10"][-HISTORY_TURNS:]


def recent_turns(sec: Dict[str, Any]) -> List[Dict[str, str]]:
    return [{"role": t["role"], "content": t["content"]} for t in sec["conversation_last_10"][-HISTORY_TURNS:]]


def get_last_6_followups_shown(sec: Dict[str, Any]) -> List[str]:
    flat = []
    for group in sec.get("last_followups_sets", [])[-2:]:
        for q in group or []:
            if isinstance(q, str) and q.strip():
                flat.append(re.sub(r"\s+", " ", q.strip()))
    return flat[-6:]


def safe_fallback_followups(sec: Dict[str, Any], exclude_questions: Optional[List[str]] = None) -> List[str]:
    candidates = [
        "Which countries were the top importers of HS 0901 in 2025?",
        "What is the trend of India's exports of HS 1006 to the world over the last 5 years?",
        "Which markets show rising import demand for HS 0901 over the last 5 years?",
        "Which import markets for HS 1006 have low competition among supplying countries in 2025?",
        "Which month do United States imports of HS 0805 usually peak?",
        "Is world export supply of HS 0901 concentrated in a few countries in 2025?",
    ]
    banned = {normalize_question_key(q) for q in get_last_6_followups_shown(sec)}
    banned |= {normalize_question_key(q) for q in (exclude_questions or [])}
    out = [q for q in candidates if normalize_question_key(q) not in banned][:3]
    for q in candidates:
        if len(out) == 3:
            break
        if q not in out:
            out.append(q)
    return out


def finalize_followups(sec: Dict[str, Any], followups: List[str]) -> List[str]:
    recent_keys = {normalize_question_key(q) for q in get_last_6_followups_shown(sec)}
    out: List[str] = []
    for q in dedupe_preserve(followups or []):
        if normalize_question_key(q) in recent_keys:
            continue
        out.append(q)
        if len(out) == 3:
            return out
    for q in safe_fallback_followups(sec, exclude_questions=out):
        if len(out) == 3:
            break
        if q not in out:
            out.append(q)
    return out[:3]


def store_followups(sec: Dict[str, Any], followups: List[str]):
    final = finalize_followups(sec, followups)
    if final:
        sec["last_followups_sets"].append(final[:3])
        sec["last_followups_sets"] = sec["last_followups_sets"][-2:]


def store_executed_trade_history(sec: Dict[str, Any], user_query: str, answer: str, result_json: Dict[str, Any]):
    sec["executed_trade_history"].append({
        "user_query": user_query, "answer": answer,
        "result_json": trim_json_for_memory(result_json), "ts": now_ms(),
    })
    sec["executed_trade_history"] = sec["executed_trade_history"][-EXECUTED_TRADE_HISTORY_LIMIT:]


def store_general_trade_qa_history(sec: Dict[str, Any], question: str, answer: str):
    sec["general_trade_qa_history"].append({"question": question, "answer": answer, "ts": now_ms()})
    sec["general_trade_qa_history"] = sec["general_trade_qa_history"][-GENERAL_TRADE_QA_HISTORY_LIMIT:]


def clear_pending(sec: Dict[str, Any]):
    sec["pending_query_text"] = None
    sec["pending_clarification"] = None
    sec["pending_clarification_query"] = None
    sec["pending_country"] = None
    sec["pending_entity"] = None


# =========================================================
# LLM
# =========================================================
class _LLMReply(str):
    """Keep provider finish metadata without changing the string API."""
    def __new__(cls, content, finish_reason=None):
        obj = super().__new__(cls, content if isinstance(content, str) else "")
        obj.finish_reason = finish_reason
        return obj


def call_llm(prompt: str, max_tokens: int, temperature: float = 0.0, model: Optional[str] = None) -> str:
    if not OPENROUTER_API_KEY:
        raise RuntimeError("OPENROUTER_API_KEY is not set")
    resp = requests.post(
        OPENROUTER_URL,
        headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"},
        json={
            "model": model or MODEL,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "top_p": 0.95,
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=120,
    )
    try:
        data = resp.json()
    except Exception as exc:
        raise RuntimeError(f"OpenRouter returned non-JSON ({resp.status_code}): {resp.text[:500]}") from exc
    if "error" in data:
        raise RuntimeError(data["error"].get("message", "OpenRouter API error"))
    try:
        choice = data["choices"][0]
        reason = choice.get("finish_reason") or choice.get("native_finish_reason")
        if reason == "length":
            dbg("LLM OUTPUT TRUNCATED", f"finish_reason=length; max_tokens={max_tokens}")
        return _LLMReply(choice["message"]["content"], reason)
    except (KeyError, IndexError) as exc:
        raise RuntimeError(f"Unexpected OpenRouter response: {data}") from exc


def _explicit_years(text: str) -> set[str]:
    """Protect explicit calendar-year tokens from normalization/history rewrites."""
    return set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", text or ""))


def fallback_normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def normalize_user_message(raw_message: str) -> str:
    raw_message = (raw_message or "").strip()
    if not raw_message or not has_real_prompt(NORMALIZE_PROMPT_TEMPLATE):
        return fallback_normalize(raw_message)
    prompt = (NORMALIZE_PROMPT_TEMPLATE
              .replace("{current_date}", current_date_pretty())
              .replace("{raw_message}", raw_message))
    try:
        out = call_llm(prompt, max_tokens=NORMALIZE_MAX_TOKENS).strip()
        out = strip_markdown_fences(out).strip().strip('"').strip("'")
        return fallback_normalize(raw_message if _explicit_years(raw_message) and _explicit_years(raw_message) != _explicit_years(out) else (out or raw_message))
    except Exception:
        return fallback_normalize(raw_message)


# =========================================================
# TRADE AGENT
# =========================================================
_TRADE_AGENT_SCHEMA = """{
  "action": "ANSWER_DIRECT|ASK_CLARIFICATION|CONFIRM_QUERY",
  "assistant_text": "string",
  "clarification_question": "string or null",
  "final_query_text": "string or null",
  "product_terms": ["string"],
  "product_term": "string or null",
  "hs_code": "string or null",
  "followups": ["Q1", "Q2", "Q3"]
}"""


def build_trade_agent_prompt(session: Dict[str, Any], sec: Dict[str, Any], normalized_message: str) -> str:
    memory = user_memory(session)
    payload = {
        "current_date": current_date_iso(),
        "state": sec["state"],
        "normalized_message": normalized_message,
        "conversation_last_10": recent_turns(sec),
        "product_hs_memory": {},                       # HS is resolved by a layer above
        "executed_trade_history_last_5": sec["executed_trade_history"][-EXECUTED_TRADE_HISTORY_LIMIT:],
        "general_trade_qa_history_last_5": sec["general_trade_qa_history"][-GENERAL_TRADE_QA_HISTORY_LIMIT:],
        "pending_state": {
            "pending_query_text": sec.get("pending_query_text"),
            "pending_clarification": sec.get("pending_clarification"),
            "pending_clarification_query": sec.get("pending_clarification_query"),
        },
        "last_execution": {
            "last_executed_query_text": sec.get("last_executed_query_text"),
            "last_executed_answer": sec.get("last_executed_answer"),
        },
        "active_focus": {"user_memory": memory},
        "last_followups_sets": sec.get("last_followups_sets", []),
        "prompt_a_skeleton": PROMPT_A_SKELETON_BIBLE,
        "runtime_data_availability": get_comtrade_data_availability(),
        "schema": SCHEMA_CONTEXT,
        "output_actions": ["ANSWER_DIRECT", "ASK_CLARIFICATION", "CONFIRM_QUERY"],
    }
    prompt = TRADE_AGENT_PROMPT_TEMPLATE.replace(
        "{TRADE_AGENT_INPUT_JSON}", json.dumps(payload, ensure_ascii=False, default=str))
    return f"{_availability_prompt_override(get_comtrade_data_availability())}\n\n{prompt}"


def fallback_trade_agent(sec: Dict[str, Any], normalized_message: str) -> Dict[str, Any]:
    codes = extract_explicit_hs_codes(normalized_message)
    return {
        "action": "ANSWER_DIRECT",
        "assistant_text": ("I can help with country-level trade questions: a country's imports or exports of an "
                           "HS code, top markets and supplier countries, trends, demand, competition, market "
                           "share, unit values, seasonality and more."),
        "clarification_question": None,
        "final_query_text": None,
        "product_terms": [],
        "product_term": None,
        "hs_code": ",".join(codes) or None,
        "followups": safe_fallback_followups(sec),
    }


def call_trade_agent(session: Dict[str, Any], sec: Dict[str, Any], normalized_message: str) -> Dict[str, Any]:
    if not has_real_prompt(TRADE_AGENT_PROMPT_TEMPLATE):
        return fallback_trade_agent(sec, normalized_message)
    raw = call_llm(build_trade_agent_prompt(session, sec, normalized_message), max_tokens=TRADE_AGENT_MAX_TOKENS)
    try:
        return parse_json_strict(raw)
    except Exception:
        repair_prompt = (
            "Repair the previous Trade Agent response into valid JSON only.\n\n"
            f"User message:\n{normalized_message}\n\nInvalid response:\n{raw}\n\n"
            f"Return ONLY valid JSON matching exactly:\n{_TRADE_AGENT_SCHEMA}"
        )
        return parse_json_strict(call_llm(repair_prompt, max_tokens=1200))


def safe_call_trade_agent(session: Dict[str, Any], sec: Dict[str, Any], normalized_message: str) -> Dict[str, Any]:
    try:
        return call_trade_agent(session, sec, normalized_message)
    except Exception as exc:
        dbg("TRADE AGENT FAILED", f"{type(exc).__name__}: {exc}")
        return fallback_trade_agent(sec, normalized_message)


def _clarification_resume_context(sec: Dict[str, Any], answer: str) -> Tuple[bool, str, str]:
    """(is_resume, original_query, combined_query). A clarification answer fills one slot of
    the original query; it never replaces it."""
    if sec.get("state") != STATE_AWAITING_CLARIFICATION or not sec.get("pending_clarification"):
        return False, "", answer
    original = str(sec.get("pending_clarification_query") or sec.get("pending_query_text") or "").strip()
    if not original:
        return False, "", answer
    return True, original, f"{original}\nClarification answer: {(answer or '').strip()}".strip()


# =========================================================
# FOLLOWUP AGENT
# =========================================================
def build_followup_agent_prompt(session: Dict[str, Any], sec: Dict[str, Any]) -> str:
    payload = {
        "executed_trade_history_last_5": [
            {"user_query": h.get("user_query"), "answer": h.get("answer")}
            for h in sec["executed_trade_history"][-EXECUTED_TRADE_HISTORY_LIMIT:]
        ],
        "last_6_followups_shown": get_last_6_followups_shown(sec),
        "product_hs_memory": {},
        "prompt_a_skeleton": PROMPT_A_SKELETON_BIBLE,
        "user_memory": user_memory(session),
    }
    prompt = FOLLOWUP_AGENT_PROMPT_TEMPLATE.replace(
        "{FOLLOWUP_AGENT_INPUT_JSON}", json.dumps(payload, ensure_ascii=False, default=str))
    return f"{_availability_prompt_override(get_comtrade_data_availability())}\n\n{prompt}"


def generate_post_execution_followups(session: Dict[str, Any], sec: Dict[str, Any]) -> List[str]:
    agent_followups: List[str] = []
    if has_real_prompt(FOLLOWUP_AGENT_PROMPT_TEMPLATE):
        try:
            data = parse_json_strict(call_llm(build_followup_agent_prompt(session, sec),
                                              max_tokens=FOLLOWUP_AGENT_MAX_TOKENS))
            agent_followups = [q.strip() for q in data.get("followups") or [] if isinstance(q, str) and q.strip()]
        except Exception as exc:
            dbg("FOLLOWUP AGENT FAILED", f"{type(exc).__name__}: {exc}")
    if not agent_followups:
        codes = (sec.get("last_trace") or {}).get("verified_hs_codes") or []
        if codes:
            scope = "HS " + ", ".join(codes)
            agent_followups = [
                f"Which countries have the highest import value for {scope}?",
                f"Which markets are showing the strongest import growth for {scope}?",
                f"Which countries are the leading exporters of {scope}?",
            ]
    followups = finalize_followups(sec, agent_followups)
    if followups:
        store_followups(sec, followups)
    return followups


# =========================================================
# PROMPT A / B / C
# =========================================================
def build_prompt_a(user_query: str) -> str:
    # Runtime availability is authoritative. The static prompt still contains
    # historical 2025 examples/defaults; this prefix overrides them so the
    # database can advance without a code/prompt edit.
    availability = _availability_prompt_override(get_comtrade_data_availability())
    prompt = (PROMPT_A_TEMPLATE
              .replace("{current_date}", current_date_pretty())
              .replace("{user_query}", user_query))
    return f"{availability}\n\n{prompt}"


def build_prompt_b(user_query: str, interpretation: str, plan: str, attempt_history: str,
                   latest_sql: str, latest_error: str, attempt_index: int) -> str:
    availability = _availability_prompt_override(get_comtrade_data_availability())
    prompt = (PROMPT_B_TEMPLATE
              .replace("{current_date}", current_date_pretty())
              .replace("{user_query}", user_query)
              .replace("{interpretation_summary}", interpretation)
              .replace("{sql_implementation_plan}", plan)
              .replace("{schema_description}", SCHEMA_DESCRIPTION)
              .replace("{attempt_history}", attempt_history)
              .replace("{latest_sql}", latest_sql)
              .replace("{latest_error}", latest_error)
              .replace("{latest_attempt_index}", str(attempt_index)))
    return f"{availability}\n\n{prompt}"


def build_prompt_c(user_query: str, interpretation: str, plan: str, executed_sql: str,
                   rows: List[Dict[str, Any]], cols: List[str]) -> str:
    availability = _availability_prompt_override(get_comtrade_data_availability())
    prompt = (PROMPT_C_TEMPLATE
              .replace("{current_date}", current_date_pretty())
              .replace("{user_query}", user_query)
              .replace("{interpretation_summary}", interpretation)
              .replace("{sql_implementation_plan}", plan)
              .replace("{executed_sql}", executed_sql)
              .replace("{row_count}", str(len(rows)))
              .replace("{column_names}", ", ".join(cols))
              .replace("{result_rows}", json.dumps(rows[:RESULT_ROWS_TRACE_LIMIT], ensure_ascii=False, default=str)))
    return f"{availability}\n\n{prompt}"


def parse_prompt_a_output(text: str) -> Dict[str, str]:
    raw = text or ""
    interp = plan = sql = ""
    m = re.search(r"(?is)Interpretation Summary\s*(.*?)(?:SQL Implementation Plan)", raw)
    if m:
        interp = m.group(1).strip(" \n:*#")
    m = re.search(r"(?is)SQL Implementation Plan\s*(.*?)(?:Generated SQL|SQL\s*:)", raw)
    if m:
        plan = m.group(1).strip(" \n:*#")
    m = re.search(r"(?is)Generated SQL\s*:?\s*([\s\S]*?)\n\s*SQL_END\s*$", raw)
    if not m:
        m = re.search(r"(?is)Generated SQL\s*:?\s*([\s\S]*)$", raw)
    if m:
        sql = strip_markdown_fences(m.group(1).strip().lstrip("*#: \n"))
    sql = strip_sql_end(sql)
    if not sql:
        m = re.search(r"(?is)\b(WITH\b[\s\S]*?;|\bSELECT\b[\s\S]*?;)", raw)
        sql = m.group(1).strip() if m else ""
    return {"interpretation_summary": interp, "sql_plan": plan, "sql": strip_sql_end(sql), "raw": raw}


def parse_prompt_b_output(text: str) -> str:
    raw = strip_sql_end(strip_markdown_fences(strip_sql_end(text or ""))).strip()
    m = re.search(r"(?is)\b(?:WITH|SELECT)\b", raw)
    return raw[m.start():].strip() if m else ""


def format_attempt_history(attempts: List[Dict[str, str]]) -> str:
    return "\n".join(f"Attempt {i}:\nSQL:\n{a['sql']}\nERROR:\n{a['error']}\n"
                     for i, a in enumerate(attempts, start=1)).strip()


def default_visualization(rows: List[Dict[str, Any]], cols: List[str],
                          reason: str = "Fallback visualization.") -> Dict[str, Any]:
    return {
        "type": "structured_table" if rows else "none",
        "title": "Result Table" if rows else None,
        "x_column": None, "y_column": None, "series_column": None, "trendline_column": None,
        "columns": cols if rows else [],
        "reason": reason,
    }


def sanitize_visualization_spec(raw_visualization: Any, safe_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    allowed_types = {"none", "structured_table", "line_chart", "bar_chart", "pie_chart", "scatter_chart"}
    available_columns = list(safe_rows[0].keys()) if safe_rows else []
    if not isinstance(raw_visualization, dict):
        raw_visualization = {}
    visual_type = raw_visualization.get("type", "none")
    if visual_type not in allowed_types:
        visual_type = "none"
    if not safe_rows:
        return {"type": "none", "title": None, "x_column": None, "y_column": None, "series_column": None,
                "trendline_column": None, "columns": [], "reason": "No rows returned."}

    def valid_col(value):
        if not value:
            return None
        if value in available_columns:
            return value
        for col in available_columns:
            if col.upper() == str(value).upper():
                return col
        return None

    clean_columns: List[str] = []
    for col in raw_visualization.get("columns") or []:
        matched = valid_col(col)
        if matched and matched not in clean_columns:
            clean_columns.append(matched)
    if visual_type == "structured_table" and not clean_columns:
        clean_columns = available_columns

    x_column = valid_col(raw_visualization.get("x_column"))
    y_column = valid_col(raw_visualization.get("y_column"))
    series_column = valid_col(raw_visualization.get("series_column"))
    trendline_column = valid_col(raw_visualization.get("trendline_column"))
    if visual_type in {"line_chart", "bar_chart", "pie_chart", "scatter_chart"} and (not x_column or not y_column):
        visual_type = "structured_table"
        clean_columns = clean_columns or available_columns
        x_column = y_column = series_column = trendline_column = None
    if visual_type != "line_chart":
        trendline_column = None
    return {
        "type": visual_type, "title": raw_visualization.get("title"),
        "x_column": x_column, "y_column": y_column, "series_column": series_column,
        "trendline_column": trendline_column, "columns": clean_columns,
        "reason": raw_visualization.get("reason"),
    }


# =========================================================
# VELODB EXECUTION
# =========================================================
READ_ONLY_SQL_RE = re.compile(r"(?is)^\s*(?:(?:--[^\n]*\n|/\*.*?\*/)\s*)*(SELECT|WITH)\b")

_TRANSIENT_VELODB_ERROR_MARKERS = (
    "compute_groups_no_alive_be", "no alive be", "backend nodes", "backend node", "compute group",
    "connection reset", "connection refused", "server has gone away", "lost connection",
    "read timed out", "connect timeout", "timed out", "temporarily unavailable", "too many connections",
)


def is_transient_velodb_error(error: str) -> bool:
    low = (error or "").lower()
    return bool(low and any(marker in low for marker in _TRANSIENT_VELODB_ERROR_MARKERS))


def get_velodb_conn():
    if not VELODB_HOST:
        raise RuntimeError("VELODB_HOST (or COMTRADE_VELODB_HOST) is not set")
    return pymysql.connect(host=VELODB_HOST, port=VELODB_PORT, user=VELODB_USER, password=VELODB_PASSWORD,
                           database=VELODB_DATABASE or None, charset="utf8mb4", autocommit=True)


def run_sql(sql: str) -> Tuple[bool, List[Dict[str, Any]], List[str], str]:
    """Execute one read-only query on the comtrade database. (ok, rows, cols, error)."""
    conn = cur = None
    try:
        clean_sql = (sql or "").strip()
        while clean_sql.endswith(";"):
            clean_sql = clean_sql[:-1].rstrip()
        if not clean_sql:
            return False, [], [], "Empty SQL"
        if not READ_ONLY_SQL_RE.match(clean_sql):
            return False, [], [], "Only a single read-only SELECT/WITH query is allowed."
        conn = get_velodb_conn()
        cur = conn.cursor()
        cur.execute(clean_sql)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = cur.fetchall() if cur.description else []
        return True, [dict(zip(cols, r)) for r in rows], cols, ""
    except Exception as e:
        return False, [], [], str(e)
    finally:
        for closer in (cur, conn):
            try:
                if closer:
                    closer.close()
            except Exception:
                pass


# =========================================================
# RUNTIME COMTRADE DATA AVAILABILITY
# =========================================================

def get_comtrade_data_availability(force: bool = False) -> Dict[str, Any]:
    """Read the latest periods actually present in the COMTRADE database.

    This deliberately replaces calendar hardcoding. The values are cached for a
    few minutes because availability changes far less often than user queries.
    Failure to read the anchors does not fail a user query; explicit periods are
    still queried exactly as requested and the SQL result remains authoritative.
    """

    now = time.time()
    cached_at = float(_COMTRADE_AVAILABILITY_CACHE.get("loaded_at") or 0.0)
    if (
        not force
        and cached_at
        and now - cached_at < COMTRADE_AVAILABILITY_CACHE_SECONDS
    ):
        return dict(_COMTRADE_AVAILABILITY_CACHE)

    latest_year = None
    latest_month_key = None
    errors: List[str] = []

    ok, rows, _, err = run_sql(
        "SELECT MAX(ref_year) AS latest_year FROM comtrade_yearly"
    )
    if ok and rows:
        try:
            value = rows[0].get("latest_year")
            latest_year = int(value) if value is not None else None
        except Exception:
            latest_year = None
    elif err:
        errors.append(f"yearly: {err}")

    ok, rows, _, err = run_sql(
        "SELECT MAX(ref_year * 100 + ref_month) AS latest_month_key "
        "FROM comtrade_monthly WHERE ref_month BETWEEN 1 AND 12"
    )
    if ok and rows:
        try:
            value = rows[0].get("latest_month_key")
            latest_month_key = int(value) if value is not None else None
        except Exception:
            latest_month_key = None
    elif err:
        errors.append(f"monthly: {err}")

    _COMTRADE_AVAILABILITY_CACHE.update(
        {
            "loaded_at": now,
            "latest_year": latest_year,
            "latest_month_key": latest_month_key,
            "error": "; ".join(errors),
        }
    )
    return dict(_COMTRADE_AVAILABILITY_CACHE)


def _availability_prompt_override(info: Dict[str, Any]) -> str:
    latest_year = info.get("latest_year")
    latest_month_key = info.get("latest_month_key")

    if isinstance(latest_month_key, int) and latest_month_key >= 100001:
        latest_month = f"{latest_month_key // 100:04d}-{latest_month_key % 100:02d}"
    else:
        latest_month = "UNKNOWN"

    year_text = str(latest_year) if latest_year else "UNKNOWN"

    return f"""RUNTIME DATA AVAILABILITY OVERRIDE - HIGHEST PRIORITY
- Actual latest year currently present in comtrade_yearly: {year_text}
- Actual latest month currently present in comtrade_monthly: {latest_month}
- These runtime values OVERRIDE every fixed 2025 / 2025-12 availability anchor,
  example, default, or statement elsewhere in this prompt.
- NEVER reject or reroute an explicit requested year/month merely because it is
  later than a legacy example. Query the requested period exactly as written.
- For 'latest', 'recent', no-timeframe defaults, and unspecified rolling reporting windows,
  use the runtime anchors above when known. If an anchor is UNKNOWN, determine
  the latest period from the relevant table with MAX(ref_year) / MAX(period_key)
  rather than assuming a fixed calendar year.
- Explicit 'this year' / 'current year' means the actual current calendar year.
- Do not state that a period is unavailable before executing the database query.
- The stateful agent must CONFIRM_QUERY for a concrete country-level task even
  if the requested period is later than the latest data. NEVER ask the user to
  switch years in lieu of execution.
- A company used solely to identify the HS scope is not a company-level task.
- For SQL generation, aggregate queries must include scope_record_count = COUNT(*)
  over the exact source scope before analytical eligibility/ranking, not a count
  of final result rows. When there are no eligible results, return a sentinel
  with this count and NULL metrics; distinguish zero scope from existing data
  that fails a threshold or has insufficient history. Do not COALESCE missing
  evidence to a real zero. In narrative, do not show this internal count unless
  explicitly requested; never treat an existing positive count as no data.
  Availability is a runtime data fact, not a hardcoded prompt fact.
""".strip()


def classify_comtrade_data_status(result: Dict[str, Any]) -> Tuple[str, str]:
    """Classify only successful SQL evidence; never trust generated prose."""
    stage = str(result.get("stage") or "").strip().lower()
    if stage != "success" or result.get("error"):
        return "ERROR", stage or "unknown_stage"
    rows = result.get("rows")
    if not isinstance(rows, list):
        return "ERROR", "missing_sql_result"
    if result.get("season_status") in {"INSUFFICIENT_HISTORY","UNKNOWN"}:
        return result["season_status"], "seasonality_evidence"
    if not rows:
        if result.get("scope_probe_attempted"):
            count = result.get("scope_probe_count")
            if count == 0: return "NO_DATA", "verified_zero_scope_records"
            if isinstance(count, (int,float,Decimal)) and count > 0:
                return "NO_QUALIFYING_RESULTS", "positive_scope_no_eligible_rows"
            return "UNKNOWN", "source_scope_count_unverified"
        return "NO_DATA", "zero_rows"
    # SQL can return a sentinel for aggregate/filtered queries. A real 0 value
    # or lack of qualifying candidates does not establish missing source data.
    counts = [next((v for k, v in row.items() if str(k).lower() == "scope_record_count"), None)
              for row in rows if isinstance(row, dict)]
    if len(counts) == len(rows) and counts and all(
        isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) and v == 0
        for v in counts
    ):
        return "NO_DATA", "zero_scope_records"
    return "HAS_DATA", "rows_returned"


# =========================================================
# PIPELINE: Prompt A → VeloDB (+ Prompt B fixes) → Prompt C
# =========================================================
def _pipeline_result(stage: str, **kw) -> Dict[str, Any]:
    out = {
        "stage": stage,
        "narrative": "",
        "visualization": default_visualization([], []),
        "sql": "",
        "rows": [],
        "cols": [],
        "attempts": [],
        "prompt_a_raw": "",
        "prompt_a_parts": {"interpretation_summary": "", "sql_plan": "", "sql": "", "raw": ""},
        "prompt_c_raw": "",
        "error": None,
    }
    out.update(kw)
    return out


def _narrate(final_query_text: str, a_parts: Dict[str, str], sql: str,
             rows: List[Dict[str, Any]], cols: List[str]) -> Tuple[str, Dict[str, Any], str]:
    """Prompt C → (narrative, visualization, raw)."""
    # Prompt C narrates for the user: give it the question without the internal contracts.
    c_raw = call_llm(build_prompt_c(strip_hs_contract(final_query_text), a_parts.get("interpretation_summary", ""),
                                    a_parts.get("sql_plan", ""), sql, rows, cols),
                     max_tokens=PROMPT_C_MAX_TOKENS).strip()
    try:
        c_json = extract_json_object(c_raw)
        narrative = clean_narrative_answer(str(c_json.get("narrative_answer", "")).strip())
        visualization = sanitize_visualization_spec(c_json.get("visualization"), rows)
    except Exception:
        narrative = clean_narrative_answer(c_raw)
        visualization = default_visualization(rows, cols, "Fallback: Prompt C returned no valid visualization JSON.")
    if not narrative:
        narrative = (f"As per our trade records, the query returned {len(rows)} row{'s' if len(rows) != 1 else ''}."
                     if rows else
                     "As per our trade records, there is no reported trade matching those criteria for the "
                     "selected period, so the requested metric cannot be computed.")
    return narrative, visualization, c_raw


def with_entity_contract(query: str, contract: str) -> str:
    """Query + entity contract, placed after any HS contract already on the query."""
    return f"{query.rstrip()}\n\n{contract}" if contract else query


def execute_prompt_pipeline(final_query_text: str,
                            pre_checked: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """PRE-CHECK → Prompt A → VeloDB (+ Prompt B fixes) → Prompt C.
    pre_checked = {"contract", "trace"} already made before confirmation (stateful route);
    without it the pre-check runs here (stateless route).
    Never raises; check result['stage'] == 'success'. result['pre_check'] = pre-check trace."""
    if pre_checked:
        contract, pre_trace = pre_checked.get("contract") or "", pre_checked.get("trace") or {}
    else:
        contract, pre_trace = comtrade_ref.precheck(final_query_text, run_sql, call_llm)
    dbg("PRE-CHECK", {k: v for k, v in pre_trace.items() if k not in ("extracted",)})
    if pre_trace.get("unresolved"):
        return _pipeline_result("scope_unresolved", narrative="The country scope could not be confirmed.",
                                error="Unresolved country scope", pre_check=pre_trace)
    if (pre_trace.get("error") or str(pre_trace.get("cache") or "").startswith("no reference data:")
            or (pre_trace.get("unit_check") or {}).get("error")):
        return _pipeline_result("precheck_failure", narrative="The trade-statistics scope could not be verified.",
                                error="Reference or unit precheck failed", pre_check=pre_trace)
    scope_kind = (pre_trace.get("extracted") or {}).get("product_scope_type")
    if "extracted" in pre_trace and not contract_hs_codes(final_query_text) and scope_kind not in {"ALL_PRODUCTS", "DISCOVERY", "SPECIFIC"}:
        return _pipeline_result("scope_unresolved", narrative="The product scope could not be verified.", error="Missing product scope classification", pre_check=pre_trace)
    if not contract_hs_codes(final_query_text) and scope_kind == "SPECIFIC":
        return _pipeline_result("scope_unresolved", narrative="The product's HS code could not be established, so product-specific country statistics cannot be verified.",
                                error="Unresolved product scope", pre_check=pre_trace)
    result = _execute_query(with_entity_contract(final_query_text, contract))
    result["pre_check"] = pre_trace
    return result


def _execute_query(final_query_text: str) -> Dict[str, Any]:
    a_raw = ""
    a_parts = {"interpretation_summary": "", "sql_plan": "", "sql": "", "raw": ""}
    sql_to_run = ""
    attempts: List[Dict[str, str]] = []
    try:
        dbg("QUERY", final_query_text)
        a_raw = call_llm(build_prompt_a(final_query_text), max_tokens=PROMPT_A_MAX_TOKENS)
        a_parts = parse_prompt_a_output(a_raw)
        sql_to_run = (a_parts.get("sql") or "").strip()
        dbg("SQL FROM PROMPT A", sql_to_run)
        if not sql_to_run:
            return _pipeline_result("prompt_a_no_sql", narrative="No SQL could be prepared for this question.",
                                    prompt_a_raw=a_raw, prompt_a_parts=a_parts, error="Prompt A did not produce SQL")

        expected_hs = contract_hs_codes(final_query_text)
        generation_truncated = getattr(a_raw, "finish_reason", None) == "length"
        if not expected_hs and product_reference(strip_hs_contract(final_query_text)):
            return _pipeline_result("scope_unresolved", narrative="The product HS code could not be established.",
                                    error="Unresolved product scope")
        for attempt_idx in range(1, MAX_SQL_FIX_ATTEMPTS + 1):
            # Reject truncated/incomplete text before attempting SQL or HS
            # validation. A provider length stop is not verified SQL evidence
            # even when the returned prefix happens to look syntactically valid.
            structure_error = ("model response stopped at the token limit"
                               if generation_truncated else sql_structure_error(sql_to_run))
            scope_error = (sql_hs_scope_error(sql_to_run, expected_hs)
                           if expected_hs and not structure_error else "")
            if structure_error:
                err = "SQL_STRUCTURE_INVALID: " + structure_error
                ok, rows, cols = False, [], []
            elif scope_error:
                err = ("PRODUCT_SCOPE_INVALID: " + scope_error +
                       "; required HS scope: " + ", ".join(expected_hs))
                ok, rows, cols = False, [], []
            else:
                ok, rows, cols, err = run_sql(sql_to_run)
            if ok:
                rows = correct_insufficient_history(convert_decimals(rows))
                rows, cols = comtrade_ref.enrich_rows(rows, cols, run_sql)   # codes → names, before Prompt C
                dbg("ROW COUNT", f"{len(rows)} rows, cols = {cols}")
                probe_attempted = not rows
                probe_count = None
                if probe_attempted:
                    probe = comtrade_scope_probe(sql_to_run)
                    if probe:
                        probe_ok, probe_rows, _, _ = run_sql(probe)
                        if probe_ok and probe_rows:
                            value = probe_rows[0].get("scope_record_count")
                            if isinstance(value,(int,float,Decimal)) and not isinstance(value,bool) and value >= 0:
                                probe_count = value
                data_status, _ = classify_comtrade_data_status({"stage": "success", "rows": rows,
                    "scope_probe_attempted":probe_attempted,"scope_probe_count":probe_count})
                if data_status == "NO_DATA":
                    narrative = "No reported country-level trade was found for the requested scope and period."
                    visualization, c_raw = default_visualization([], []), ""
                elif data_status in {"UNKNOWN","NO_QUALIFYING_RESULTS"}:
                    narrative = ("No results qualified for the requested analysis, although matching trade records exist." if data_status == "NO_QUALIFYING_RESULTS"
                                 else "The requested analysis returned no qualifying results, but the underlying trade-record availability could not be verified.")
                    visualization, c_raw = default_visualization([], []), ""
                else:
                    narrative, visualization, c_raw = _narrate(final_query_text, a_parts, sql_to_run, rows, cols)
                seasonal = bool(re.search(r"\b(?:seasonal|seasonality|peak month|trough month)\b", strip_hs_contract(final_query_text), re.I))
                season_status = seasonality_status(rows) if seasonal and data_status == "HAS_DATA" else None
                if season_status in {"INSUFFICIENT_HISTORY","UNKNOWN"}:
                    narrative = "The reported trade history does not establish sufficient recurring monthly observations to verify a reliable seasonal pattern."
                    visualization = default_visualization([], [])
                dbg("ANSWER", narrative)
                return _pipeline_result("success", narrative=narrative, visualization=visualization,
                                        sql=sql_to_run, rows=rows, cols=cols, attempts=attempts,
                                        scope_probe_attempted=probe_attempted, scope_probe_count=probe_count, season_status=season_status,
                                        prompt_a_raw=a_raw, prompt_a_parts=a_parts, prompt_c_raw=c_raw)

            attempts.append({"sql": sql_to_run, "error": err})
            dbg(f"SQL FAILED (attempt {attempt_idx})", err)

            # Infrastructure failures are not SQL problems: retry the same SQL, never rewrite it.
            if is_transient_velodb_error(err):
                if attempt_idx == MAX_SQL_FIX_ATTEMPTS:
                    return _pipeline_result(
                        "sql_infrastructure_failure",
                        narrative="The trade-statistics service is temporarily unavailable, so this analysis "
                                  "could not be completed.",
                        sql=sql_to_run, attempts=attempts, prompt_a_raw=a_raw, prompt_a_parts=a_parts, error=err)
                if TRANSIENT_RETRY_DELAY_SECONDS > 0:
                    time.sleep(TRANSIENT_RETRY_DELAY_SECONDS * (2 ** (attempt_idx - 1)))
                continue

            if attempt_idx == MAX_SQL_FIX_ATTEMPTS:
                if err.startswith("PRODUCT_SCOPE_INVALID"):
                    return _pipeline_result("scope_unresolved", narrative="The product-specific trade statistics could not be verified.",
                                            sql=sql_to_run, attempts=attempts, prompt_a_raw=a_raw, prompt_a_parts=a_parts, error=err)
                if err.startswith("SQL_STRUCTURE_INVALID"):
                    return _pipeline_result("sql_generation_failure",
                                            narrative="The trade-statistics query could not be completed.",
                                            sql=sql_to_run, attempts=attempts, prompt_a_raw=a_raw,
                                            prompt_a_parts=a_parts, error=err)
                return _pipeline_result("sql_execution_failure", narrative="SQL execution failed.",
                                        sql=sql_to_run, attempts=attempts, prompt_a_raw=a_raw,
                                        prompt_a_parts=a_parts, error=err)

            b_raw = call_llm(build_prompt_b(
                user_query=final_query_text,
                interpretation=a_parts.get("interpretation_summary", ""),
                plan=a_parts.get("sql_plan", ""),
                attempt_history=format_attempt_history(attempts[-3:]),
                latest_sql=sql_to_run,
                latest_error=err,
                attempt_index=attempt_idx,
            ), max_tokens=PROMPT_B_MAX_TOKENS)
            fixed = parse_prompt_b_output(b_raw)
            dbg("SQL FROM PROMPT B", fixed or "(empty)")
            # An empty/truncated repair is itself a generation failure, not
            # a reason to resend the previous failed statement to the database.
            sql_to_run = fixed
            generation_truncated = getattr(b_raw, "finish_reason", None) == "length"

        return _pipeline_result("unknown_failure", narrative="Execution failed.", sql=sql_to_run,
                                attempts=attempts, prompt_a_raw=a_raw, prompt_a_parts=a_parts,
                                error="Unknown failure")
    except Exception as e:
        return _pipeline_result("pipeline_exception", narrative="Pipeline exception occurred.", sql=sql_to_run,
                                attempts=attempts, prompt_a_raw=a_raw, prompt_a_parts=a_parts, error=str(e))


# =========================================================
# STATELESS ENTRY (thinking layer)
# =========================================================
def run(question: str) -> Dict[str, Any]:
    """Normalize → Prompt A → VeloDB (+ Prompt B fixes) → Prompt C. No agent, no session.

    Same result shape as text2sql_thinking.run: stage, narrative, visualization, sql,
    rows, cols, error (+ question, normalized_query, seconds). Never raises.
    """
    started = time.time()
    raw_question = (question or "").strip()
    if not raw_question:
        out = _pipeline_result("pipeline_exception", narrative="No question given.", error="Empty question")
    else:
        asked = strip_hs_contract(raw_question)
        normalized = normalize_user_message(asked)
        # never let the normalizer drop explicit HS codes
        if not set(extract_explicit_hs_codes(asked)).issubset(set(extract_explicit_hs_codes(normalized))):
            normalized = asked
        normalized += raw_question[len(asked):]             # the codes from the HS layer, as they are
        out = execute_prompt_pipeline(normalized)
        out["normalized_query"] = normalized
    data_status, data_status_reason = classify_comtrade_data_status(out)
    out["data_status"] = data_status
    out["data_status_reason"] = data_status_reason
    out["question"] = raw_question
    out["seconds"] = round(time.time() - started, 2)
    return out


# =========================================================
# STATEFUL ENTRY (COMTRADE route)
# =========================================================
def _locked(sid: str, fn):
    """Lock the shared session, run fn(session, sec), save it back."""
    try:
        with SESSION_STORE.lock(sid):
            session = SESSION_STORE.load(sid)
            if session is None:
                return _error("Invalid session_id")
            try:
                return fn(session, section(session))
            finally:
                SESSION_STORE.save(sid, session)
    except SessionBusy:
        return _error("This session is still working on a previous request")


def send(sid: str, message: str, source: Optional[str] = None,
         hs_contract: Optional[str] = None) -> Dict[str, Any]:
    """One user turn on the COMTRADE route (same contract as text2sql chat).

    hs_contract: contract text from the HS layer (hs_layer.comtrade_contract). A
    clarification answer sent without one keeps the contract of the question it answers.
    """
    return _locked(sid, lambda session, sec: _chat_impl(sid, session, sec, message, source, hs_contract))


def confirm(sid: str, decision: str) -> Dict[str, Any]:
    """Run ("proceed") or drop ("cancel") the query waiting for confirmation."""
    return _locked(sid, lambda session, sec: _confirm_impl(sid, session, sec, (decision or "").strip().lower()))


def _peek(sid: str) -> Dict[str, Any]:
    session = SESSION_STORE.load(sid) if sid else None
    return (session or {}).get(SESSION_KEY) or {}


def clarification_pending(sid: str) -> bool:
    """True when the comtrade Trade Agent asked the user a question."""
    return _peek(sid).get("state") == STATE_AWAITING_CLARIFICATION


def confirmation_pending(sid: str) -> bool:
    return _peek(sid).get("state") == STATE_AWAITING_CONFIRMATION


def last_trace(sid: str) -> Optional[Dict[str, Any]]:
    return _peek(sid).get("last_trace")


def reset(sid: str) -> None:
    """Drop the comtrade section of a session (text2sql's part is untouched)."""
    def apply(session, sec):
        session[SESSION_KEY] = new_comtrade_state()
        return {}
    _locked(sid, apply)


# =========================================================
# COUNTRY GATE (before Proceed)
# =========================================================
COUNTRY_REPLY_MAX_WORDS = 5     # a longer unmatched reply is treated as a new question


def _country_gate(sid: str, sec: Dict[str, Any], query_text: str, shown_query: str,
                  messages: List[Dict[str, Any]], tail: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Run the pre-check once, before Proceed. A country that is not in ref_country (and not
    picked earlier in this session) → ask "did you mean"; otherwise save the contract and
    wait for confirmation. tail = message appended after the confirm card (follow-ups)."""
    contract, trace = comtrade_ref.precheck(query_text, run_sql, call_llm, user_picks=sec.get("country_picks"))
    dbg("PRE-CHECK (gate)", {k: v for k, v in trace.items() if k not in ("extracted",)})
    unresolved = trace.get("unresolved") or []
    if unresolved:
        item = unresolved[0]
        sec["pending_country"] = {"query": query_text, "shown_query": shown_query, **item}
        sec["pending_entity"] = None
        sec["pending_clarification"] = None
        sec["state"] = STATE_AWAITING_CLARIFICATION
        question = comtrade_ref.country_question(item)
        messages.append(msg_clarification(question, data={"options": item.get("candidates") or [],
                                                          "kind": "country_pick"}))
        append_turn(sec, "assistant", f"Clarification: {question}")
        return _response(sid, sec, messages)

    sec["pending_country"] = None
    sec["pending_entity"] = {"contract": contract, "trace": trace}
    sec["pending_query_text"] = query_text
    sec["state"] = STATE_AWAITING_CONFIRMATION
    messages.append(msg_confirm(shown_query))
    if tail:
        messages.append(tail)
    return _response(sid, sec, messages)


def _country_reply(sid: str, sec: Dict[str, Any], reply: str) -> Optional[Dict[str, Any]]:
    """Answer to an open country question. Returns the next response, or None when the reply
    is a new question (the pending pick is dropped and the normal flow continues)."""
    pending = sec["pending_country"]
    data, _ = comtrade_ref.load_reference(run_sql)
    index = comtrade_ref.country_index(data) if data else {}
    pick = comtrade_ref.resolve_pick(reply, pending.get("candidates") or [], index)

    if pick:
        append_turn(sec, "user", reply)
        sec.setdefault("country_picks", {})[comtrade_ref.norm_name(pending["as_written"])] = pick
        sec["pending_country"] = None
        note = f"Got it: {pending['as_written']} = {pick}."
        append_turn(sec, "assistant", note)
        return _country_gate(sid, sec, pending["query"], pending["shown_query"], [msg_answer(note)])

    if len(reply.split()) <= COUNTRY_REPLY_MAX_WORDS:
        append_turn(sec, "user", reply)
        retry = {**pending,
                 "candidates": comtrade_ref.suggest_countries(reply, index) or pending.get("candidates") or []}
        sec["pending_country"] = retry
        question = comtrade_ref.country_question({"as_written": pending["as_written"],
                                                  "candidates": retry["candidates"]})
        append_turn(sec, "assistant", f"Clarification: {question}")
        return _response(sid, sec, [msg_clarification(question, data={"options": retry["candidates"],
                                                                         "kind": "country_pick"})])

    sec["pending_country"] = None
    sec["state"] = STATE_IDLE
    return None


def _chat_impl(sid: str, session: Dict[str, Any], sec: Dict[str, Any],
               message: str, source: Optional[str], hs_contract: Optional[str] = None) -> Dict[str, Any]:
    raw_message = strip_hs_contract(message)
    if not raw_message:
        return _error("Empty message")
    if hs_contract is not None:
        sec["active_hs_contract"] = hs_contract
    elif sec["state"] != STATE_AWAITING_CLARIFICATION:
        sec["active_hs_contract"] = ""
    contract = sec.get("active_hs_contract") or ""

    if source == "split_task":
        clear_pending(sec)
        sec["state"] = STATE_READY

    # A clicked follow-up is already an executable question.
    if source in {"followup", "resolved_dependency"}:
        append_turn(sec, "user", raw_message)
        clear_pending(sec)
        return _country_gate(sid, sec, with_hs_contract(raw_message, contract), raw_message, [])

    # An open "did you mean <country>" question: a pick resumes the query; anything else
    # that is clearly a new question drops the pick and continues below.
    if sec["state"] == STATE_AWAITING_CLARIFICATION and sec.get("pending_country"):
        handled = _country_reply(sid, sec, raw_message)
        if handled is not None:
            return handled

    current_explicit_hs = extract_explicit_hs_codes(raw_message)
    normalized = normalize_user_message(raw_message)
    append_turn(sec, "user", normalized)

    clarification_resume, original_query, agent_message = _clarification_resume_context(sec, normalized)
    if clarification_resume:
        current_explicit_hs = dedupe_preserve(extract_explicit_hs_codes(original_query) + current_explicit_hs)
    else:
        agent_message = normalized

    if sec["state"] == STATE_AWAITING_CONFIRMATION:
        low = normalized.lower().strip()
        if low in {"yes", "y", "ok", "okay", "proceed", "run"}:
            return _confirm_impl(sid, session, sec, "proceed")
        if low in {"no", "n", "cancel", "stop"}:
            return _confirm_impl(sid, session, sec, "cancel")

    agent_out = safe_call_trade_agent(session, sec, agent_message)
    dbg("TRADE AGENT", agent_out)
    action = str(agent_out.get("action") or "").upper().strip()
    assistant_text = str(agent_out.get("assistant_text") or "").strip() or "Okay."
    clarification_q = agent_out.get("clarification_question")
    final_query_text = agent_out.get("final_query_text")
    followups = agent_out.get("followups") if isinstance(agent_out.get("followups"), list) else []

    # Only CONFIRM_QUERY may carry a query; only ASK_CLARIFICATION a question.
    if action != "CONFIRM_QUERY":
        final_query_text = None
    if action != "ASK_CLARIFICATION":
        clarification_q = None

    # A product-specific request must never become a total merchandise query.
    required_codes = contract_hs_codes(with_hs_contract(agent_message, contract))
    named_products = agent_out.get("product_terms") or ([agent_out.get("product_term")] if agent_out.get("product_term") else [])
    if not required_codes and action == "CONFIRM_QUERY" and (named_products or product_reference(agent_message)):
        action = "ASK_CLARIFICATION"
        final_query_text = None
        clarification_q = "Which HS code should I use for this product?"
        assistant_text = "I need the product's HS code to analyze its market demand accurately."

    # A clarification answer fills one slot of the original query; keep the original verbatim.
    if clarification_resume and (required_codes or not (named_products or product_reference(original_query))):
        action = "CONFIRM_QUERY"
        final_query_text = agent_message
        clarification_q = None
        assistant_text = "Got it. I'll run that with your clarification."
        clear_pending(sec)
        dbg("TRADE AGENT GUARD", "clarification answer merged with original query")

    # Never let a rewrite drop the user's explicit HS codes.
    if current_explicit_hs and final_query_text:
        if not set(current_explicit_hs).issubset(set(extract_explicit_hs_codes(final_query_text))):
            final_query_text = agent_message if clarification_resume else raw_message

    if final_query_text and required_codes and contract:
        final_query_text = agent_message if clarification_resume else raw_message

    if final_query_text and _explicit_years(agent_message) and (
            _explicit_years(agent_message) != _explicit_years(final_query_text)):
        final_query_text = agent_message

    messages: List[Dict[str, Any]] = [msg_answer(assistant_text)]
    append_turn(sec, "assistant", assistant_text)

    followups = dedupe_preserve([q for q in followups if isinstance(q, str)])
    if len(followups) < 3:
        followups = safe_fallback_followups(sec)
    store_followups(sec, followups)

    if action == "ASK_CLARIFICATION":
        sec["state"] = STATE_AWAITING_CLARIFICATION
        clarification_q = (str(clarification_q or "").strip()
                           or "Which country, HS code and flow (imports or exports) should I use?")
        sec["pending_clarification"] = clarification_q
        sec["pending_clarification_query"] = normalized
        sec["pending_query_text"] = normalized
        messages.append(msg_clarification(clarification_q))
        messages.append(msg_followup(followups, title="Suggested next steps:"))
        append_turn(sec, "assistant", f"Clarification: {clarification_q}")
        return _response(sid, sec, messages)

    if action == "CONFIRM_QUERY":
        if not final_query_text:
            sec["state"] = STATE_AWAITING_CLARIFICATION
            clarification_q = "Please rephrase as a concrete country-level trade question you want to run."
            sec["pending_clarification"] = clarification_q
            sec["pending_clarification_query"] = normalized
            messages.append(msg_clarification(clarification_q))
            messages.append(msg_followup(followups, title="Suggested questions:"))
            append_turn(sec, "assistant", f"Clarification: {clarification_q}")
            return _response(sid, sec, messages)
        sec["pending_clarification"] = None
        sec["pending_clarification_query"] = None
        return _country_gate(sid, sec, with_hs_contract(final_query_text, contract), final_query_text,
                             messages, msg_followup(followups, title="Next best questions:"))

    sec["state"] = STATE_READY
    store_general_trade_qa_history(sec, normalized, assistant_text)
    messages.append(msg_followup(followups, title="Suggested questions:"))
    return _response(sid, sec, messages)


def _confirm_impl(sid: str, session: Dict[str, Any], sec: Dict[str, Any], decision: str) -> Dict[str, Any]:
    if sec["state"] != STATE_AWAITING_CONFIRMATION:
        return _error("No pending query to confirm")
    if decision not in {"proceed", "cancel"}:
        return _error("decision must be proceed|cancel")

    final_query_text = str(sec.get("pending_query_text") or "").strip()
    shown_query = strip_hs_contract(final_query_text)
    pre_checked = sec.get("pending_entity")
    clear_pending(sec)

    if decision == "cancel" or not final_query_text:
        sec["state"] = STATE_IDLE
        assistant_text = "Cancelled. Ask another trade question anytime."
        append_turn(sec, "assistant", assistant_text)
        followups = safe_fallback_followups(sec)
        store_followups(sec, followups)
        return _response(sid, sec, [msg_answer(assistant_text), msg_followup(followups)])

    result = execute_prompt_pipeline(final_query_text, pre_checked=pre_checked)
    trace = {
        "route": "COMTRADE",
        "executed_question": shown_query,
        "prompt_a_parts": result.get("prompt_a_parts") or {},
        "prompt_a_raw": result.get("prompt_a_raw") or "",
        "prompt_c_raw": result.get("prompt_c_raw") or "",
        "sql": result.get("sql") or "",
        "verified_hs_codes": contract_hs_codes(final_query_text) if result.get("stage") == "success" else [],
        "verified_market_rows": (result.get("rows") or [])[:RESULT_ROWS_TRACE_LIMIT],
        "rows_preview": (result.get("rows") or [])[:RESULT_ROWS_TRACE_LIMIT],
        "rows": (result.get("rows") or [])[:RESULT_ROWS_TRACE_LIMIT],
        "visualization": result.get("visualization") or default_visualization(result.get("rows") or [],
                                                                               result.get("cols") or []),
        "meta": {
            "stage": result.get("stage"),
            "source": "comtrade",
            "data_status": classify_comtrade_data_status(result)[0],
            "data_status_reason": classify_comtrade_data_status(result)[1],
        },
        "pre_check": result.get("pre_check"),
    }
    if result.get("error"):
        trace["error"] = result["error"]

    sec["last_trace"] = trace
    sec["last_executed_query_text"] = shown_query
    narrative = (result.get("narrative") or "").strip() or "Execution completed."
    sec["last_executed_answer"] = narrative
    sec["state"] = STATE_READY
    append_turn(sec, "assistant", narrative)

    if result.get("stage") != "success":
        return _response(sid, sec, [msg_answer(narrative, data=trace)])

    store_executed_trade_history(sec, shown_query, narrative, {
        "stage": result.get("stage"),
        "cols": result.get("cols"),
        "rows": result.get("rows"),
        "visualization": result.get("visualization"),
        "error": result.get("error"),
    })
    followups = generate_post_execution_followups(session, sec)
    codes = trace.get("verified_hs_codes") or []
    shown = narrative
    if codes and trace["meta"]["data_status"] == "HAS_DATA":
        shown += "\n\n**Data coverage:** Country-level trade statistics for HS " + ", ".join(codes) + " from UN Comtrade; buyer and seller names are not part of these aggregate records."
    messages = [msg_answer(shown, data=trace)]
    if followups:
        messages.append(msg_followup(followups, title="Follow-up questions:"))
    return _response(sid, sec, messages)


# =========================================================
# CLI
# =========================================================
LINE = "─" * 72


def _print_messages(resp: Dict[str, Any], show_plan: bool) -> None:
    if resp.get("error"):
        print(f"Error: {resp['error']}")
        return
    for m in resp.get("messages") or []:
        kind = m.get("type")
        if kind == "followup":
            items = m.get("data", {}).get("items") or []
            if items:
                print(f"\n{m.get('content')}\n" + "\n".join(f"  - {q}" for q in items))
        elif kind == "confirm":
            print(f"\nQuery to run: {m['data']['resolved_query']}")
        else:
            print(f"\n{m.get('content')}")
            data = m.get("data") or {}
            if data.get("sql"):
                if show_plan:
                    parts = data.get("prompt_a_parts") or {}
                    print(f"\n{LINE}\nPLAN\n{LINE}\n{parts.get('interpretation_summary')}\n\n{parts.get('sql_plan')}")
                print(f"\n{LINE}\nSQL\n{LINE}\n{data['sql']}\nRows: {len(data.get('rows') or [])}")


def main() -> None:
    ap = argparse.ArgumentParser(description="comtrade text2sql tester")
    ap.add_argument("-q", "--question", help="ask one question and exit")
    ap.add_argument("--run", action="store_true", help="stateless pipeline (the thinking layer's path)")
    ap.add_argument("--plan", action="store_true", help="also print the interpretation and SQL plan")
    ap.add_argument("--rows", type=int, default=10, help="rows to print with --run")
    ap.add_argument("--json", help="save the last full result to this file")
    args = ap.parse_args()

    def save(obj):
        if args.json:
            with open(args.json, "w", encoding="utf-8") as f:
                json.dump(obj, f, indent=2, ensure_ascii=False, default=str)
            print(f"\nSaved to {args.json}")

    if args.run:
        if not args.question:
            ap.error("--run needs -q")
        out = run(args.question)
        print(f"\nStage: {out['stage']}  ({out['seconds']}s)")
        if args.plan:
            parts = out.get("prompt_a_parts") or {}
            print(f"\n{LINE}\nPLAN\n{LINE}\n{parts.get('interpretation_summary')}\n\n{parts.get('sql_plan')}")
        print(f"\n{LINE}\nSQL\n{LINE}\n{out.get('sql')}")
        for row in (out.get("rows") or [])[:args.rows]:
            print(json.dumps(row, ensure_ascii=False, default=str))
        print(f"\n{LINE}\nANSWER\n{LINE}\n{out.get('narrative')}")
        if out.get("error"):
            print(f"\nError: {out['error']}")
        save(out)
        return

    sid = f"comtrade-cli-{uuid.uuid4().hex}"
    SESSION_STORE.save(sid, {})

    def turn(q: str):
        resp = send(sid, q)
        if resp.get("state") == STATE_AWAITING_CONFIRMATION:   # the app auto-proceeds; so does the CLI
            _print_messages(resp, args.plan)
            resp = confirm(sid, "proceed")
        _print_messages(resp, args.plan)
        save(resp)

    try:
        if args.question:
            turn(args.question)
            return
        print("comtrade — type a question, or 'exit' to quit.")
        while True:
            try:
                q = input("\nQuestion: ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if q.lower() in {"exit", "quit", "q"}:
                break
            if q:
                turn(q)
    finally:
        SESSION_STORE.delete(sid)


if __name__ == "__main__":
    main()
