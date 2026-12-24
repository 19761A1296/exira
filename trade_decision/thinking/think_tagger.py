# trade_decision/thinking/think_tagger.py
"""
think_tagger: decides where ONE sub-question goes.

    sub-question  ──►  LLM (one call)  ──►  "text2sql"  (shipment database, text2sql_thinking)
                                       ├─►  "comtrade"  (UN Comtrade country-level data, comtrade.run)
                                       └─►  "web"       (thinking_webtool)

    from trade_decision.thinking.think_tagger import tag
    tag("Current EU import duty on green coffee, HS 0901 11")
    # {"tool": "web", "reason": "...", "fallback": False}

Never raises. If the LLM call fails or returns something unreadable, it falls
back to "text2sql" and sets fallback=True so the trace shows it.
"""

import os
from typing import Any, Dict

from trade_decision.thinking.text2sql_thinking.text2sql_thinking_tool import call_gemini, dbg, extract_json_object
from trade_decision.thinking.text2sql_thinking import PROMPT_A_SKELETON_BIBLE_THINKING
from trade_decision.comtrade import COMTRADE_SKELETON_BIBLE

TOOL_TEXT2SQL = "text2sql"
TOOL_COMTRADE = "comtrade"
TOOL_WEB = "web"
VALID_TOOLS = {TOOL_TEXT2SQL, TOOL_COMTRADE, TOOL_WEB}
DEFAULT_TOOL = TOOL_TEXT2SQL

TAGGER_MAX_TOKENS = int(os.getenv("THINK_TAGGER_MAX_TOKENS", "1500"))


THINK_TAGGER_PROMPT = """You route one sub-question of a trade analysis to exactly one tool.

TOOLS

text2sql
Answers from Exira's own trade shipment database (import/export shipment records).
Use it for anything that can be counted, summed, ranked or computed from shipment records:
trade value, quantity, shipment count, buyers, sellers/suppliers, ports, countries, cities,
products, HS codes, observed unit prices, growth, new or stopped buyers/suppliers, and
formulas built from these (shares, concentration, HHI, ratios, rates, averages).
Its capability map:
<<<SKELETON
{skeleton}
SKELETON>>>

comtrade
Answers from UN Comtrade official country-level goods trade statistics (HS 2/4/6 digits,
yearly and monthly; availability is determined by querying the database). Use it for figures about COUNTRIES only: a country's total
imports or exports of an HS code, trade between two countries, top importing / exporting
countries, a country's export markets or supplier countries, world trade totals and
shares, country-level unit values, trend, demand, seasonality, concentration on few
countries, mirror data, mode of transport. It has no companies, buyers, sellers, ports
or shipments.
Its capability map:
<<<COMTRADE_SKELETON
{comtrade_skeleton}
COMTRADE_SKELETON>>>

web
Answers from the internet. Use it for facts that are in neither database: tariffs, duties,
trade agreements, sanctions, regulations, certifications, production, consumption, GDP,
population, commodity or freight prices, exchange rates, company background (what a
company does, ownership, size), news and events, HS classification help.

RULES
- If the sub-question asks for numbers about shipments, buyers, suppliers as firms, ports or
  observed shipment values/prices, choose text2sql, even if it mentions a country by name.
- For country/market totals, rankings, global import demand, aggregate origin-country
  export destinations, product market seasonality or national flows, choose comtrade
  FIRST irrespective of the period. "My product" or a company named only to identify
  the product does not imply a company filter. Actual company destinations are text2sql.
  Do not substitute the firm’s exports for market demand.
- If it needs information that neither database can contain, choose web.
- If it needs both, choose the tool for the main thing being asked.
- Choose exactly one tool.

SUB-QUESTION
{sub_question}

OUTPUT
Return only JSON, no other text:
{"tool": "text2sql" | "comtrade" | "web", "reason": "<one short sentence>"}"""


def build_prompt(sub_question: str) -> str:
    return (THINK_TAGGER_PROMPT
            .replace("{skeleton}", PROMPT_A_SKELETON_BIBLE_THINKING)
            .replace("{comtrade_skeleton}", COMTRADE_SKELETON_BIBLE)
            .replace("{sub_question}", sub_question))


def tag(sub_question: str) -> Dict[str, Any]:
    """Return {"tool": "text2sql"|"comtrade"|"web", "reason": str, "fallback": bool}."""
    sub_question = (sub_question or "").strip()
    if not sub_question:
        return {"tool": DEFAULT_TOOL, "reason": "empty sub-question", "fallback": True}

    try:
        raw = call_gemini(build_prompt(sub_question), max_tokens=TAGGER_MAX_TOKENS, temperature=0.0)
        data = extract_json_object(raw)
        tool = str(data.get("tool", "")).strip().lower()
        if tool in {"sql", "text2sql_thinking", "database", "db"}:
            tool = TOOL_TEXT2SQL
        if tool in {"un comtrade", "un_comtrade", "country", "country_data"}:
            tool = TOOL_COMTRADE
        if tool not in VALID_TOOLS:
            raise ValueError(f"unknown tool {tool!r}")
        out = {"tool": tool, "reason": str(data.get("reason", "")).strip(), "fallback": False}
    except Exception as exc:
        out = {"tool": DEFAULT_TOOL, "reason": f"tagger fallback ({type(exc).__name__}: {exc})",
               "fallback": True}

    dbg("THINK_TAGGER", f"{out['tool']}  ← {sub_question}\n{out['reason']}")
    return out