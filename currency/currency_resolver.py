from __future__ import annotations

import copy
import json
import os
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, Iterable, List, Tuple

import requests
from dotenv import load_dotenv

load_dotenv()

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
CURRENCY_SONAR_MODEL = os.getenv(
    "CURRENCY_SONAR_MODEL",
    "perplexity/sonar",
)
CURRENCY_RESOLVER_MAX_TOKENS = int(os.getenv("CURRENCY_RESOLVER_MAX_TOKENS", "1200"))
CURRENCY_RESOLVER_TIMEOUT = int(os.getenv("CURRENCY_RESOLVER_TIMEOUT", "45"))

# Fast local gate: Sonar is called only when the user's request plausibly contains
# a currency. This list is intentionally broad; Sonar does the semantic/ISO resolution.
_CURRENCY_HINT_RE = re.compile(
    r"(?ix)(?:"
    r"[$€£¥₹₩₽₺₴₫₱฿₦₲₵₡₭₮₸₼₾₿]"
    r"|\b(?:USD|EUR|GBP|INR|JPY|CNY|RMB|KRW|AUD|CAD|NZD|SGD|HKD|AED|SAR|QAR|KWD|BHD|OMR|JOD|IQD|"
    r"PKR|LKR|NPR|BDT|THB|MYR|IDR|PHP|VND|TRY|RUB|UAH|PLN|CZK|HUF|RON|BGN|CHF|SEK|NOK|DKK|ISK|"
    r"ZAR|EGP|NGN|KES|GHS|MAD|DZD|TND|LYD|ETB|TZS|UGX|RWF|XAF|XOF|BRL|MXN|ARS|CLP|COP|PEN|UYU|"
    r"BOB|PYG|VES|CRC|GTQ|HNL|NIO|DOP|JMD|TTD|BBD|BSD|BZD|GYD|SRD|ILS|GEL|AMD|AZN|KZT|UZS|KGS|"
    r"TJS|TMT|MNT|AFN|IRR|YER|LBP|SYP|MUR|SCR|BWP|NAD|ZMW|MWK|MZN|AOA)\b"
    r"|\b(?:rs\.?|rupees?|dollars?|euros?|pounds?|yen|yuan|renminbi|won|dirhams?|riyals?|rials?|dinars?|"
    r"francs?|pesos?|krona|kronor|krone|kroner|shillings?|baht|lira|rand|reais|real|rubles?|roubles?|"
    r"zloty|forints?|lei|leu|lev|taka|kip|manat|tenge|som|dram|lari|hryvnia|pula|quetzal|cordoba|"
    r"gourde|birr|kwacha|kwanza|metical|dalasi|leone|lilangeni|nakfa|ouguiya|ariary|florin|balboa|"
    r"paanga|tala|vatu|pataca|riel|guarani|boliviano|sol)\b"
    r")"
)

_THREE_DECIMAL = {"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"}
_ZERO_DECIMAL = {"BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF"}

_STATIC_ALIASES = {
    "USD": ["$", "US$", "USD", "US DOLLAR", "US DOLLARS", "DOLLAR", "DOLLARS"],
    "INR": ["₹", "INR", "RS", "RS.", "RUPEE", "RUPEES", "INDIAN RUPEE", "INDIAN RUPEES"],
    "EUR": ["€", "EUR", "EURO", "EUROS"],
    "GBP": ["£", "GBP", "POUND", "POUNDS", "BRITISH POUND", "BRITISH POUNDS"],
    "JPY": ["¥", "JPY", "YEN", "JAPANESE YEN"],
    "CNY": ["CNY", "RMB", "YUAN", "RENMINBI", "CHINESE YUAN"],
    "AED": ["AED", "DIRHAM", "DIRHAMS", "UAE DIRHAM", "UAE DIRHAMS"],
    "SAR": ["SAR", "SAUDI RIYAL", "SAUDI RIYALS", "RIYAL", "RIYALS"],
    "KWD": ["KWD", "KUWAITI DINAR", "KUWAITI DINARS"],
    "BHD": ["BHD", "BAHRAINI DINAR", "BAHRAINI DINARS"],
    "JOD": ["JOD", "JORDANIAN DINAR", "JORDANIAN DINARS"],
    "OMR": ["OMR", "OMANI RIAL", "OMANI RIALS"],
    "PKR": ["PKR", "PAKISTANI RUPEE", "PAKISTANI RUPEES"],
    "LKR": ["LKR", "SRI LANKAN RUPEE", "SRI LANKAN RUPEES"],
    "NPR": ["NPR", "NEPALESE RUPEE", "NEPALESE RUPEES"],
}


# The current user turn has absolute precedence for currency selection.
# A bare $ / USD / dollar request is deterministic: the DB already executes in USD,
# so no FX lookup or presentation conversion is needed.
_USD_SIGNAL_RE = re.compile(
    r"(?ix)(?:US\$|\$|\bUSD\b|\bUS\s+DOLLARS?\b|\bDOLLARS?\b)"
)


def _has_currency_hint(text: str) -> bool:
    return bool(_CURRENCY_HINT_RE.search(str(text or "")))


def _is_explicit_usd_only(text: str) -> bool:
    """True when this text explicitly uses USD and no other currency hint."""
    raw = str(text or "")
    if not _USD_SIGNAL_RE.search(raw):
        return False
    scrubbed = _USD_SIGNAL_RE.sub(" ", raw)
    return not _CURRENCY_HINT_RE.search(scrubbed)


def resolve_request_currency_context(
    current_message: str,
    resolved_query: str = "",
    memory: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """Resolve currency with CURRENT USER TURN precedence.

    If the current user message explicitly contains a currency, use only that turn
    to select presentation currency. Analyzer-added historical wording must never
    override an explicit currency in the current turn. If the current turn has no
    currency, fall back to the self-contained resolved query so a refinement like
    'make it 600/kg' can legitimately inherit the prior currency.
    """
    current = str(current_message or "").strip()
    resolved = str(resolved_query or "").strip()

    if _has_currency_hint(current):
        source = current
        origin = "CURRENT_USER_MESSAGE"
    else:
        source = resolved or current
        origin = "RESOLVED_QUERY_FALLBACK" if resolved else "CURRENT_USER_MESSAGE"

    ctx = resolve_currency_context(source, memory)
    if isinstance(ctx, dict):
        ctx = dict(ctx)
        ctx["currency_source_origin"] = origin
    return ctx


def _inactive(reason: str = "No non-USD currency conversion requested.") -> Dict[str, Any]:
    return {
        "active": False,
        "status": "no_conversion",
        "database_currency": "USD",
        "presentation_currency": "USD",
        "presentation_symbol": "$",
        "presentation_name": "US Dollar",
        "currencies": [],
        "reason": reason,
        "provider": CURRENCY_SONAR_MODEL,
    }


def _extract_json(text: str) -> Dict[str, Any]:
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            data = json.loads(raw[start:end + 1])
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def _call_sonar(prompt: str) -> Dict[str, Any]:
    key = (os.getenv("OPENROUTER_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY is not configured")

    body = {
        "model": CURRENCY_SONAR_MODEL,
        "temperature": 0,
        "max_tokens": CURRENCY_RESOLVER_MAX_TOKENS,
        "messages": [{"role": "user", "content": prompt}],
    }
    response = requests.post(
        OPENROUTER_URL,
        headers={"Authorization": f"Bearer {key}"},
        json=body,
        timeout=CURRENCY_RESOLVER_TIMEOUT,
    )
    if not response.ok:
        detail = ""
        try:
            detail = response.text.strip()
        except Exception:
            pass
        if len(detail) > 1200:
            detail = detail[:1200] + "..."
        raise RuntimeError(
            f"OpenRouter HTTP {response.status_code}"
            + (f": {detail}" if detail else "")
        )
    payload = response.json()
    if payload.get("error"):
        raise RuntimeError(str((payload.get("error") or {}).get("message") or payload["error"]))
    content = (((payload.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
    data = _extract_json(content)
    if not data:
        raise RuntimeError("Currency Sonar returned no usable JSON")
    return data


def _memory_hint(memory: Dict[str, Any] | None) -> str:
    if not isinstance(memory, dict):
        return "(none)"
    pieces = []
    for key in ("user_product_info", "persona"):
        value = memory.get(key)
        if value:
            pieces.append(f"{key}: {str(value)[:1800]}")
    return "\n".join(pieces) or "(none)"


def _resolver_prompt(text: str, memory: Dict[str, Any] | None) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return f"""You are EX-IRA's currency resolver for a trade-intelligence system.

DATABASE MONETARY CURRENCY: USD
CURRENT UTC DATE: {today}

USER QUERY:
{text}

LIMITED USER/COMPANY CONTEXT FOR DISAMBIGUATION ONLY:
{_memory_hint(memory)}

TASK
1. Detect monetary currencies the user actually uses or explicitly requests for presentation.
2. Resolve each detected currency to ISO 4217.
3. For every NON-USD currency that matters, retrieve the latest available current exchange rate expressed exactly as:
   rate_to_usd = USD received for 1 unit of that currency.
4. Choose presentation_currency:
   - If the user explicitly asks to show/report/return results in a currency, use that currency.
   - Otherwise, when exactly one non-USD currency is used for a monetary threshold/value, use that currency.
   - If several non-USD currencies are used and no presentation currency is clear, return status "ambiguous".
5. This layer is CURRENCY ONLY. Do NOT convert, reinterpret or discuss units such as kg, tonne, litre, piece, meter, etc.
6. Do NOT rewrite the trade query and do NOT calculate converted amounts. Python will do the arithmetic.
7. "Rs" with no conflicting country/currency evidence should resolve to INR. If context explicitly indicates Pakistan/Sri Lanka/Nepal, use PKR/LKR/NPR as appropriate.
8. A generic word such as "dinar" with no country/ISO/context is ambiguous. A qualified term such as "Kuwaiti dinar" is KWD.
9. If the query uses only USD and does not request another presentation currency, return "no_conversion".

Return ONLY JSON with this shape:
{{
  "status": "ok|no_conversion|ambiguous",
  "presentation_currency": "INR",
  "presentation_symbol": "₹",
  "presentation_name": "Indian Rupee",
  "currencies": [
    {{
      "iso": "INR",
      "symbol": "₹",
      "name": "Indian Rupee",
      "aliases": ["Rs", "₹", "INR", "rupees"],
      "rate_to_usd": 0.01076,
      "as_of": "2026-11-30T00:00:00Z"
    }}
  ],
  "reason": "short explanation"
}}

For no_conversion, currencies may be empty. For ambiguous, do not invent a rate.
"""


def _valid_rate(value: Any) -> Decimal | None:
    try:
        rate = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if rate <= 0 or rate > Decimal("1000000"):
        return None
    return rate


def resolve_currency_context(text: str, memory: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """Resolve one frozen currency contract for the whole user request.

    No network call occurs unless the request plausibly contains a currency.
    The returned rate(s) are immutable request context: downstream code must not
    fetch a second rate for the same request.
    """
    raw = (text or "").strip()
    if not raw or not _CURRENCY_HINT_RE.search(raw):
        return _inactive()

    # USD is already the database currency. Explicit USD-only requests must not
    # inherit or reactivate a non-USD presentation currency from an earlier turn.
    if _is_explicit_usd_only(raw):
        return _inactive("Current currency request is USD; no conversion required.")

    try:
        data = _call_sonar(_resolver_prompt(raw, memory))
    except Exception as exc:
        return {
            **_inactive(f"Currency resolution failed: {type(exc).__name__}: {exc}"),
            "status": "error",
        }

    status = str(data.get("status") or "").strip().lower()
    if status == "no_conversion":
        return _inactive(str(data.get("reason") or "USD-only request."))
    if status == "ambiguous":
        return {
            **_inactive(str(data.get("reason") or "Currency is ambiguous.")),
            "status": "ambiguous",
            "ambiguity": str(data.get("reason") or "Currency is ambiguous."),
        }
    if status != "ok":
        return {
            **_inactive("Currency resolver returned an unsupported status."),
            "status": "error",
        }

    currencies: List[Dict[str, Any]] = []
    for item in data.get("currencies") or []:
        if not isinstance(item, dict):
            continue
        iso = str(item.get("iso") or "").upper().strip()
        if not re.fullmatch(r"[A-Z]{3}", iso) or iso == "USD":
            continue
        rate = _valid_rate(item.get("rate_to_usd"))
        if rate is None:
            continue
        aliases = [str(a).strip() for a in (item.get("aliases") or []) if str(a).strip()]
        aliases.extend(_STATIC_ALIASES.get(iso, []))
        aliases.extend([iso, str(item.get("symbol") or "").strip(), str(item.get("name") or "").strip()])
        aliases = list(dict.fromkeys(a for a in aliases if a))
        currencies.append({
            "iso": iso,
            "symbol": str(item.get("symbol") or iso).strip(),
            "name": str(item.get("name") or iso).strip(),
            "aliases": aliases,
            "rate_to_usd": str(rate),
            "as_of": str(item.get("as_of") or "").strip(),
        })

    presentation = str(data.get("presentation_currency") or "").upper().strip()
    by_iso = {c["iso"]: c for c in currencies}
    if presentation == "USD":
        return _inactive(str(data.get("reason") or "Presentation currency is USD."))
    if presentation not in by_iso:
        if len(currencies) == 1:
            presentation = currencies[0]["iso"]
        else:
            return {
                **_inactive("No unambiguous presentation currency/rate was returned."),
                "status": "ambiguous",
                "ambiguity": "Please specify the currency using its name or ISO code.",
            }

    p = by_iso[presentation]
    return {
        "active": True,
        "status": "ok",
        "database_currency": "USD",
        "presentation_currency": presentation,
        "presentation_symbol": str(data.get("presentation_symbol") or p["symbol"] or presentation),
        "presentation_name": str(data.get("presentation_name") or p["name"] or presentation),
        "currencies": currencies,
        "reason": str(data.get("reason") or "").strip(),
        "provider": CURRENCY_SONAR_MODEL,
        "resolved_at": datetime.now(timezone.utc).isoformat(),
        "original_question": raw,
    }


def _alias_pattern(alias: str) -> str:
    esc = re.escape(alias.strip())
    if alias and alias[0].isalnum() and alias[-1].isalnum():
        return rf"(?<![A-Za-z0-9]){esc}(?![A-Za-z0-9])"
    return esc


def _number_pattern() -> str:
    return r"[-+]?\d[\d,]*(?:\.\d+)?"


def _execution_usd(amount: Decimal) -> str:
    absolute = abs(amount)
    places = 6 if absolute < Decimal("0.01") else 4
    q = Decimal("1").scaleb(-places)
    out = format(amount.quantize(q, rounding=ROUND_HALF_UP), "f")
    out = out.rstrip("0").rstrip(".") if "." in out else out
    return out or "0"


def _convert_amount_to_usd(amount_text: str, rate: Decimal) -> str:
    amount = Decimal(amount_text.replace(",", ""))
    return _execution_usd(amount * rate)


def rewrite_query_to_usd(text: str, context: Dict[str, Any] | None) -> str:
    """Replace only monetary currency+amount expressions with USD equivalents.

    Anything after the amount (for example /kg or per tonne) is untouched.
    """
    if not context or not context.get("active"):
        return text

    out = str(text or "")
    number = _number_pattern()

    for cur in context.get("currencies") or []:
        iso = str(cur.get("iso") or "").upper()
        rate = _valid_rate(cur.get("rate_to_usd"))
        if not iso or rate is None:
            continue
        aliases = sorted(
            {a for a in (cur.get("aliases") or []) if str(a).strip()},
            key=lambda x: len(str(x)),
            reverse=True,
        )
        for alias in aliases:
            ap = _alias_pattern(str(alias))

            # Prefix form: Rs 500, ₹500, INR 500
            prefix = re.compile(rf"(?i)({ap})\s*({number})")
            def repl_prefix(m):
                try:
                    converted = _convert_amount_to_usd(m.group(2), rate)
                except Exception:
                    return m.group(0)
                return f"USD {converted}"
            out = prefix.sub(repl_prefix, out)

            # Suffix form: 500 INR, 500 rupees
            suffix = re.compile(rf"(?i)({number})\s*({ap})")
            def repl_suffix(m):
                try:
                    converted = _convert_amount_to_usd(m.group(1), rate)
                except Exception:
                    return m.group(0)
                return f"USD {converted}"
            out = suffix.sub(repl_suffix, out)

    return out


def _presentation_rate(context: Dict[str, Any]) -> Decimal | None:
    iso = str(context.get("presentation_currency") or "").upper()
    for cur in context.get("currencies") or []:
        if str(cur.get("iso") or "").upper() == iso:
            return _valid_rate(cur.get("rate_to_usd"))
    return None


def _minor_places(iso: str) -> int:
    if iso in _ZERO_DECIMAL:
        return 0
    if iso in _THREE_DECIMAL:
        return 3
    return 2


def _format_user_amount(amount: Decimal, context: Dict[str, Any]) -> str:
    iso = str(context.get("presentation_currency") or "").upper()
    places = _minor_places(iso)
    q = Decimal("1").scaleb(-places)
    amount = amount.quantize(q, rounding=ROUND_HALF_UP)
    return f"{amount:,.{places}f}"


def _convert_usd_number(number_text: str, multiplier: str, context: Dict[str, Any]) -> str:
    rate = _presentation_rate(context)
    if rate is None:
        return number_text
    usd = Decimal(number_text.replace(",", ""))
    user_amount = usd / rate
    # Keep magnitude words in the same magnitude: $1.2 million -> ₹111.52 million.
    return _format_user_amount(user_amount, context)


def convert_text_from_usd(text: str, context: Dict[str, Any] | None) -> str:
    """Convert USD monetary values in user-facing prose to the frozen presentation currency.

    Unit suffixes are deliberately outside the regex and therefore remain unchanged.
    """
    if not context or not context.get("active"):
        return text

    symbol = str(context.get("presentation_symbol") or context.get("presentation_currency") or "")
    iso = str(context.get("presentation_currency") or "").upper()
    number = _number_pattern()
    mult = r"(?:\s*(?:thousand|million|billion|trillion))?"

    # Prefix: USD 6, US$6, $6
    prefix = re.compile(rf"(?i)(?:\bUSD\b\s*|US\$\s*|\$\s*)({number})({mult})")
    def repl_prefix(m):
        try:
            converted = _convert_usd_number(m.group(1), m.group(2), context)
        except Exception:
            return m.group(0)
        return f"{symbol}{converted}{m.group(2) or ''}"
    out = prefix.sub(repl_prefix, str(text or ""))

    # Suffix: 6 USD
    suffix = re.compile(rf"(?i)({number})({mult})\s*\bUSD\b")
    def repl_suffix(m):
        try:
            converted = _convert_usd_number(m.group(1), m.group(2), context)
        except Exception:
            return m.group(0)
        return f"{symbol}{converted}{m.group(2) or ''}"
    out = suffix.sub(repl_suffix, out)

    # Presentation-only labels such as "Value (USD)".
    out = re.sub(r"(?i)\bUSD\b", iso, out)
    return out


def _money_key(key: str) -> bool:
    low = (key or "").lower()
    if any(token in low for token in ("count", "records", "quantity", "coverage", "pct", "percent", "r2", "slope", "intercept", "period")):
        return False
    return (
        "usd" in low
        or "shipment_value" in low
        or "trade_value" in low
        or "market_value" in low
        or "total_value" in low
        or "avg_value" in low
        or "average_value" in low
        or "unit_price" in low
        or "price_per" in low
        or low in {"price", "value"}
    )


def _rename_money_key(key: str, context: Dict[str, Any]) -> str:
    iso = str(context.get("presentation_currency") or "").lower()
    return re.sub(r"(?i)usd", iso, key)


def _convert_numeric_usd(value: Any, context: Dict[str, Any]) -> Any:
    rate = _presentation_rate(context)
    if rate is None:
        return value
    try:
        dec = Decimal(str(value)) / rate
    except Exception:
        return value
    places = _minor_places(str(context.get("presentation_currency") or "").upper())
    q = Decimal("1").scaleb(-places)
    dec = dec.quantize(q, rounding=ROUND_HALF_UP)
    if isinstance(value, int):
        return int(dec) if places == 0 else float(dec)
    if isinstance(value, float):
        return float(dec)
    return dec


def _convert_rows(rows: Any, context: Dict[str, Any]) -> Tuple[Any, Dict[str, str]]:
    if not isinstance(rows, list):
        return rows, {}
    mapping: Dict[str, str] = {}
    converted = []
    for row in rows:
        if not isinstance(row, dict):
            converted.append(row)
            continue
        out = {}
        for key, value in row.items():
            new_key = _rename_money_key(str(key), context) if _money_key(str(key)) else str(key)
            if new_key != str(key):
                mapping[str(key)] = new_key
            out[new_key] = _convert_numeric_usd(value, context) if _money_key(str(key)) and isinstance(value, (int, float, Decimal)) else value
        converted.append(out)
    return converted, mapping


def _convert_visualization(vis: Any, mapping: Dict[str, str], context: Dict[str, Any]) -> Any:
    if not isinstance(vis, dict):
        return vis
    out = copy.deepcopy(vis)
    for key in ("x_column", "y_column", "series_column", "trendline_column"):
        if out.get(key) in mapping:
            out[key] = mapping[out[key]]
    if isinstance(out.get("columns"), list):
        out["columns"] = [mapping.get(c, c) for c in out["columns"]]
    for key in ("title", "reason"):
        if isinstance(out.get(key), str):
            out[key] = convert_text_from_usd(out[key], context)
    return out


def _convert_trace(trace: Any, context: Dict[str, Any]) -> Any:
    if not isinstance(trace, dict):
        return trace
    out = copy.deepcopy(trace)
    mapping: Dict[str, str] = {}
    for rows_key in ("rows", "rows_preview"):
        if rows_key in out:
            out[rows_key], m = _convert_rows(out[rows_key], context)
            mapping.update(m)
    if "cols" in out and isinstance(out["cols"], list):
        out["cols"] = [mapping.get(c, _rename_money_key(c, context) if _money_key(c) else c) for c in out["cols"]]
    if "visualization" in out:
        out["visualization"] = _convert_visualization(out["visualization"], mapping, context)
    for key in ("narrative", "answer", "text", "response"):
        if isinstance(out.get(key), str):
            out[key] = convert_text_from_usd(out[key], context)
    # sql/executed_sql/query are intentionally left untouched: they represent USD execution.
    out["currency_context"] = currency_trace(context)
    return out


def convert_engine_response_for_user(resp: Dict[str, Any], context: Dict[str, Any] | None) -> Dict[str, Any]:
    if not context or not context.get("active") or not isinstance(resp, dict):
        return resp
    out = copy.deepcopy(resp)
    for message in out.get("messages") or []:
        if not isinstance(message, dict):
            continue
        if isinstance(message.get("content"), str):
            message["content"] = convert_text_from_usd(message["content"], context)
        data = message.get("data")
        if isinstance(data, dict):
            if isinstance(data.get("resolved_query"), str):
                data["resolved_query"] = convert_text_from_usd(data["resolved_query"], context)
            message["data"] = _convert_trace(data, context)
    return out


def convert_result_for_user(result: Any, context: Dict[str, Any] | None) -> Any:
    """Convert user-facing Thinking/Mini-Connector output while preserving SQL/query traces."""
    if not context or not context.get("active"):
        return result
    if isinstance(result, str):
        return convert_text_from_usd(result, context)
    if isinstance(result, list):
        return [convert_result_for_user(v, context) for v in result]
    if not isinstance(result, dict):
        return result

    out = copy.deepcopy(result)
    # Convert row-bearing payloads first so visualization columns can follow renamed keys.
    mapping: Dict[str, str] = {}
    if "rows" in out:
        out["rows"], mapping = _convert_rows(out["rows"], context)
    if "cols" in out and isinstance(out["cols"], list):
        out["cols"] = [mapping.get(c, _rename_money_key(c, context) if _money_key(c) else c) for c in out["cols"]]
    if "visualization" in out:
        out["visualization"] = _convert_visualization(out["visualization"], mapping, context)

    for key, value in list(out.items()):
        if key in {"sql", "executed_sql", "query", "scoped_query", "resolved_query", "raw"}:
            continue
        if key in {"rows", "cols", "visualization"}:
            continue
        if isinstance(value, str):
            out[key] = convert_text_from_usd(value, context)
        elif isinstance(value, (dict, list)):
            out[key] = convert_result_for_user(value, context)
    out.setdefault("currency_context", currency_trace(context))
    return out


def currency_trace(context: Dict[str, Any] | None) -> Dict[str, Any]:
    if not isinstance(context, dict):
        return {"active": False}
    return {
        "active": bool(context.get("active")),
        "status": context.get("status"),
        "database_currency": context.get("database_currency", "USD"),
        "presentation_currency": context.get("presentation_currency"),
        "presentation_symbol": context.get("presentation_symbol"),
        "presentation_name": context.get("presentation_name"),
        "provider": context.get("provider"),
        "resolved_at": context.get("resolved_at"),
        "reason": context.get("reason"),
        "currency_source_origin": context.get("currency_source_origin"),
        "currencies": [
            {
                "iso": c.get("iso"),
                "name": c.get("name"),
                "symbol": c.get("symbol"),
                "rate_to_usd": c.get("rate_to_usd"),
                "as_of": c.get("as_of"),
            }
            for c in (context.get("currencies") or [])
        ],
    }
