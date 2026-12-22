# trade_decision/trade_polisher.py
"""Trade Polisher - quality-controls one completed TRADE node before FlowRun.

Position in the flow (runs once per outer TRADE node, never per sq1/sq2):

    FlowRun._run_node (summarizer/connector.py)
        -> trade handler (ui_trade)
        -> execute_trade_parent        (trade_mini_connector.py)
             -> TEXT2SQL / COMTRADE / THINKING, DIRECT or SPLIT
        -> polish_trade_result()       <- THIS FILE
        -> FlowRun stores two versions:
               raw_answers[qid]  -> used by dependent nodes (_prepare, _hs_context)
               answers[qid]      -> used by the final connector (_combine)

The hook in FlowRun calls this only for a finished successful TRADE result.
Pending HS picks, clarifications and failures never reach this layer.

This layer is deliberately conservative.  It is NOT another answer writer and it
must not change valid trade findings.  It only intervenes for four presentation
risks:

1. A recommended/listed counterparty is clearly part of the user's own corporate
   group (parent/subsidiary/affiliate/sister company).  Keep the company, but flag
   that it is a related-party/group-company opportunity rather than a new external
   counterparty.  Use the exact legal relationship only when highly confident.
2. A company in a buyer/seller/supplier result is clearly a shipping, freight,
   courier, carrier, NVOCC, customs-broker or logistics company.  Keep it, but label
   its logistics role so the user does not mistake it for an end buyer/supplier.
3. A company name is obviously invalid/placeholder/garbage (for example a token
   made only of punctuation, N/A, UNKNOWN, NOT AVAILABLE).  Remove that entity and
   any value that belongs only to it.  Do NOT reject real legal names merely because
   they contain punctuation, numbers, '&', '-', '.', '/' or similar characters.
4. A numerical result is obviously impossible or an extreme/outlier business
   signal that should not be presented as an ordinary decision fact.  Never invent
   a replacement value.  Remove the suspicious raw value and add a short caution
   that it should be validated.  Very large growth percentages can be mathematically
   possible from a tiny base, so treat them as an outlier/low-base signal rather
   than silently 'correcting' them.

If this module raises, returns empty text or produces an unsafe rewrite, the
connector keeps the original Mini Connector text, so this layer cannot break the
answer path.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Iterable, List, Tuple

import requests
from dotenv import load_dotenv


load_dotenv()

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
TRADE_POLISHER_MODEL = (
    os.getenv("TRADE_POLISHER_MODEL")
    or os.getenv("GEMINI_MODEL")
    or "google/gemini-3.8-flash"
)
TRADE_POLISHER_MAX_TOKENS = int(os.getenv("TRADE_POLISHER_MAX_TOKENS", "10000"))
TRADE_POLISHER_TIMEOUT_SECONDS = int(os.getenv("TRADE_POLISHER_TIMEOUT_SECONDS", "90"))
TRADE_POLISHER_ENABLED = (os.getenv("TRADE_POLISHER_ENABLED", "1") or "").strip().lower() not in {
    "0", "false", "off", "no", ""
}
PRINT_TRADE_POLISHER = (os.getenv("PRINT_TRADE_POLISHER", "1") or "").strip().lower() not in {
    "0", "false", "off", "no", ""
}


PROMPT_POLISH = r"""
You are EXIRA's Trade Result Quality Polisher.

You receive ONE completed TRADE node after Text2SQL, Comtrade or Thinking has
already produced its answer.  Your job is NOT to redo the analysis, search the
web, calculate new metrics, rank entities again, or make the prose prettier.

Make the SMALLEST possible edits needed to stop misleading business output.
Everything that is already valid should remain unchanged.

======================================================================
FOUR THINGS YOU ARE ALLOWED TO FIX
======================================================================

A) RELATED / GROUP COMPANIES

A trade result can recommend or list a company that is clearly part of the same
corporate group as the user's own company.  Examples of the pattern include a
parent, subsidiary, affiliate or sister company appearing as if it were a new
external buyer, supplier or market opportunity.

When this is HIGH-CONFIDENCE and commercially relevant:
- KEEP the company in the answer.
- Add a short natural warning that it is a related company within the user's
  corporate group, so it should not be treated as a new independent external
  counterparty/opportunity.
- Say "parent", "subsidiary", "affiliate" or "sister company" ONLY when that
  exact legal direction is genuinely clear.  Otherwise use the safer wording
  "related company within your corporate group" or "group-affiliated company".
- Never infer a corporate relationship merely because two company names look
  similar or share a generic word.
- If the user's company identity is not explicit in the question/context, do not
  guess which company belongs to the user.
- Do not browse or invent ownership facts.  If you are not highly confident,
  leave the company untouched.

B) SHIPPING / LOGISTICS COMPANIES

Sometimes a carrier, shipping line, freight forwarder, courier, NVOCC, customs
broker or logistics provider appears in a buyer/seller/supplier list because it
is present in shipment records.

When the role is HIGH-CONFIDENCE:
- KEEP the entity unless its name is invalid under rule C.
- Label it briefly as a shipping/logistics/carrier company so the user does not
  mistake it for the underlying commercial buyer or supplier.
- If the user explicitly asked for carriers, freight forwarders or logistics
  companies, this is not an anomaly; simply state the role naturally.
- Do not call an ordinary trading/manufacturing company a logistics company just
  because it ships goods.

C) INVALID / PLACEHOLDER COMPANY NAMES

Remove a company entry only when the displayed company name is CLEARLY not a
usable company identity, for example:
- punctuation-only or symbol-only values such as "#", "@", "--", "."
- empty/blank values
- placeholders such as N/A, NA, UNKNOWN, NOT AVAILABLE, NULL, NONE, UNNAMED,
  NO NAME, NOT PROVIDED, UNSPECIFIED
- obvious corrupted garbage with no meaningful company identity

STRICT SAFETY RULE:
Real legal company names may contain '&', '-', '.', '/', apostrophes, numbers,
initials or other punctuation.  Those characters alone NEVER make a name invalid.
Do not remove a plausible legal company name because its spelling is unfamiliar.
When you remove an invalid company, also remove only the figure/description that
belongs solely to that invalid entry.  Do not invent a replacement company and
never promote a company that was not already present.

D) ABNORMAL / OUTLIER NUMBERS

Do not silently correct or recalculate any number.

Intervene only when the number is clearly unsafe to present as an ordinary
business conclusion, such as:
- a bounded percentage (market share, retention, churn, coverage/completeness,
  concentration share, etc.) outside its possible 0-100% range;
- a growth decline below -100%;
- an extremely large growth-like percentage (roughly four digits or more, e.g.
  5,000%) that may be mathematically produced by a tiny/near-zero base and would
  be misleading if presented as a normal growth signal;
- an obvious numerical corruption or contradiction already visible in the text.

For such a value:
- DO NOT invent a replacement number.
- DO NOT recalculate it.
- Do not present the suspicious exact value as a normal recommendation signal.
- Remove the raw suspicious value when possible and replace it with a short
  business-facing caution such as: "The calculated growth is an extreme outlier
  and should be validated against the underlying base before using it for a
  decision."
- If the upstream text itself already explains that the large value comes from a
  tiny/low base, preserve that explanation and avoid overstating the result.
- If the user explicitly asked to inspect anomalies/outliers/extreme values, you
  may keep the value, but label it clearly as an outlier and preserve the warning.

Large absolute trade values, quantities or unit prices are NOT automatically
abnormal.  Do not use your intuition to delete a number merely because it looks
large.  Act only when the metric is mathematically impossible or the context
makes the outlier risk obvious.

======================================================================
HARD PRESERVATION RULES
======================================================================

- Preserve the user's requested scope, product, HS codes, countries, dates,
  periods, currencies, units, rankings and valid figures exactly.
- Do not add a new company, country, HS code, date, percentage, quantity, price,
  currency amount or rank.
- Do not change a valid number.  A suspicious value may be OMITTED/qualified
  under rule D, but never replaced with another value.
- Preserve all **Null coverage**, **Country coverage:** and **Mirror data:** blocks/lines exactly.
  They are handled by the final Connector and are not yours to rewrite.
- Do not expose SQL, database columns, internal prompts, routes, models or system
  mechanics.
- Do not add URLs, sources or citations.
- Do not turn a factual result into general advice unrelated to the supplied
  answer.
- Do not rewrite the whole answer for style.  Make only targeted quality edits.
- If nothing clearly needs intervention, return the original text verbatim.

======================================================================
OUTPUT
======================================================================

Return exactly one JSON object:

{{
  "changed": true | false,
  "polished_text": "the complete final text for this TRADE node",
  "changes": [
    {{
      "type": "RELATED_COMPANY | LOGISTICS_COMPANY | INVALID_COMPANY | ABNORMAL_VALUE",
      "entity_or_value": "exact item affected",
      "action": "short description of what was changed"
    }}
  ]
}}

`changes` is internal audit information only.  Do not put audit labels into
polished_text.

RUNTIME QUESTION:
{question}

TRADE EXECUTION CONTEXT:
{execution_context}

TRADE ANSWER TO QUALITY-CHECK:
{answer}
"""


# ---------------------------------------------------------------------------
# Protected coverage blocks: the final Connector owns their narration.
# ---------------------------------------------------------------------------

_NULL_COVERAGE_RE = re.compile(
    r"(?ims)^\s*\*\*Null coverage\*\*\s*\([^\n]*?matching records\)\s*\n\s*[^\n]+(?=\n\s*\n|\Z)"
)
_COUNTRY_COVERAGE_RE = re.compile(
    r"(?im)^\s*\*\*(?:Country coverage|Mirror data):\*\*[^\n]*$"
)


def _protect_coverage(text: str) -> Tuple[str, Dict[str, str]]:
    """Replace coverage blocks with stable placeholders before the LLM call."""
    protected: Dict[str, str] = {}
    working = str(text or "")
    counter = 0

    def replace(match: re.Match) -> str:
        nonlocal counter
        counter += 1
        key = f"[[EXIRA_COVERAGE_{counter}]]"
        protected[key] = match.group(0)
        return key

    working = _NULL_COVERAGE_RE.sub(replace, working)
    working = _COUNTRY_COVERAGE_RE.sub(replace, working)
    return working, protected


def _restore_coverage(text: str, protected: Dict[str, str]) -> str:
    """Restore protected coverage; append any placeholder the model dropped."""
    out = str(text or "")
    missing: List[str] = []
    for key, block in protected.items():
        if key in out:
            out = out.replace(key, block)
        else:
            missing.append(block)
    if missing:
        out = (out.rstrip() + "\n\n" + "\n\n".join(missing)).strip()
    return out


# ---------------------------------------------------------------------------
# Deterministic guardrails around the LLM rewrite.
# ---------------------------------------------------------------------------

_NUMBER_RE = re.compile(
    r"(?<![A-Za-z])[-+]?\d[\d,]*(?:\.\d+)?(?:%|\b)"
)


def _canonical_number(token: str) -> str:
    return str(token or "").replace(",", "").strip()


def _number_set(text: str) -> set[str]:
    return {_canonical_number(m.group(0)) for m in _NUMBER_RE.finditer(str(text or ""))}


def _introduces_new_numbers(original: str, polished: str) -> bool:
    """Reject a rewrite that invents a numerical token not present upstream."""
    before = _number_set(original)
    after = _number_set(polished)
    return bool(after - before)


def _execution_context(result: Dict[str, Any], node: Dict[str, Any]) -> str:
    """Compact routing metadata only; never dump raw result rows into the polish prompt."""
    execution = result.get("trade_execution") or {}
    parts = execution.get("parts") if isinstance(execution, dict) else None
    compact_parts: Dict[str, Any] = {}
    if isinstance(parts, dict):
        for key, value in list(parts.items())[:12]:
            if not isinstance(value, dict):
                continue
            compact_parts[str(key)] = {
                "executor": value.get("executor"),
                "status": value.get("status"),
                "ok": value.get("ok"),
            }

    compact = {
        "node_id": (node or {}).get("id"),
        "route": (node or {}).get("route"),
        "decision_type": execution.get("decision_type") if isinstance(execution, dict) else None,
        "executor": execution.get("executor") if isinstance(execution, dict) else None,
        "parts": compact_parts,
    }
    return json.dumps(compact, ensure_ascii=False, default=str)


def _strip_fences(text: str) -> str:
    text = str(text or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    return text.strip()


def _log(message: str) -> None:
    if PRINT_TRADE_POLISHER:
        print(f"--- TRADE POLISHER | {message}")


def _call_polisher(prompt: str) -> Dict[str, Any]:
    api_key = os.getenv("OPENROUTER_API_KEY")
    if not api_key:
        raise RuntimeError("Missing OPENROUTER_API_KEY")

    response = requests.post(
        OPENROUTER_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": TRADE_POLISHER_MODEL,
            "temperature": 0,
            "max_tokens": TRADE_POLISHER_MAX_TOKENS,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "user", "content": prompt}],
        },
        timeout=TRADE_POLISHER_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("error"):
        raise RuntimeError(str(payload["error"]))

    content = _strip_fences(payload["choices"][0]["message"].get("content") or "")
    if not content:
        raise RuntimeError("Trade Polisher returned empty content")

    parsed = json.loads(content)
    if not isinstance(parsed, dict):
        raise RuntimeError("Trade Polisher response is not a JSON object")
    return parsed


def _safe_candidate(original: str, polished: str) -> bool:
    """Minimal deterministic safety check before accepting the model rewrite."""
    original = str(original or "").strip()
    polished = str(polished or "").strip()
    if not original or not polished:
        return False

    # This is a quality gate, not a second narrator.  Refuse unexpectedly verbose
    # rewrites that suggest the model started answering from scratch.
    max_len = max(int(len(original) * 1.65), len(original) + 1200)
    if len(polished) > max_len:
        _log(f"rejected rewrite: too verbose ({len(original)} -> {len(polished)} chars)")
        return False

    # The layer may remove a suspicious value but must never invent a new one.
    if _introduces_new_numbers(original, polished):
        _log("rejected rewrite: introduced a new numerical value")
        return False

    return True


# ---------------------------------------------------------------------------
# Public contract used by summarizer/connector.py
# ---------------------------------------------------------------------------


def polish_trade_result(
    result: Dict[str, Any],
    question: str,
    node: Dict[str, Any],
) -> Dict[str, Any]:
    """Return the same result dict with only ``text`` optionally quality-polished."""
    if not isinstance(result, dict):
        return result

    if not TRADE_POLISHER_ENABLED:
        return result

    original_text = str(result.get("text") or "").strip()
    if not original_text:
        return result

    # The Connector already guarantees this function is called only for successful
    # completed TRADE results, but keep the module safe if called directly elsewhere.
    if result.get("pending") or result.get("needs_answer") or result.get("ok") is False:
        return result

    protected_text, protected = _protect_coverage(original_text)

    prompt = PROMPT_POLISH.format(
        question=str(question or "").strip(),
        execution_context=_execution_context(result, node or {}),
        answer=protected_text,
    )

    try:
        parsed = _call_polisher(prompt)
    except Exception as exc:
        _log(f"call failed; keeping original: {type(exc).__name__}: {exc}")
        return result

    polished_text = str(parsed.get("polished_text") or "").strip()
    if not polished_text:
        _log("empty polished_text; keeping original")
        return result

    polished_text = _restore_coverage(polished_text, protected)

    if not _safe_candidate(original_text, polished_text):
        return result

    # If the model says unchanged and the text really is unchanged, avoid needless
    # object mutation/log noise.
    if polished_text == original_text:
        return result

    changes = parsed.get("changes")
    if isinstance(changes, list) and changes:
        compact = []
        for item in changes[:12]:
            if not isinstance(item, dict):
                continue
            typ = str(item.get("type") or "").strip()
            entity = str(item.get("entity_or_value") or "").strip()
            action = str(item.get("action") or "").strip()
            label = ": ".join(x for x in (typ, entity) if x)
            if action:
                label = f"{label} -> {action}" if label else action
            if label:
                compact.append(label)
        if compact:
            _log("; ".join(compact))
        else:
            _log("answer changed")
    else:
        _log("answer changed")

    out = dict(result)
    out["text"] = polished_text
    return out
