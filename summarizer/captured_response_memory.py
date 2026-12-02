"""Compact structured memory for answers already produced in the session.

The database already persists each captured answer together with its trace.  This
module turns that trace into a small execution-context record suitable for
Analyzer / memory recall, without exposing raw SQL or large result rows.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional


def _codes(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        raw = [str(x) for x in value]
    else:
        raw = re.split(r"[,;/|]", str(value))
    out: List[str] = []
    for token in raw:
        token = re.sub(r"\D", "", str(token))
        if token and token not in out:
            out.append(token)
    return out


def _append_scope(out: List[Dict[str, Any]], product: str, codes: Iterable[str], source: str = "") -> None:
    clean = []
    for code in codes or []:
        code = re.sub(r"\D", "", str(code))
        if code and code not in clean:
            clean.append(code)
    if not clean:
        return
    product = str(product or "").strip()
    key = (product.lower(), tuple(clean))
    for row in out:
        if (str(row.get("product") or "").lower(), tuple(row.get("hs_codes") or [])) == key:
            return
    out.append({"product": product, "hs_codes": clean, "source": str(source or "").strip()})


def hs_scopes_from_trace(trace: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return product -> HS scopes actually attached to a captured answer trace."""
    trace = trace or {}
    out: List[Dict[str, Any]] = []

    explicit = trace.get("execution_context") or {}
    for scope in explicit.get("hs_scopes") or []:
        if isinstance(scope, dict):
            _append_scope(out, scope.get("product"), scope.get("hs_codes") or scope.get("codes"), scope.get("source"))

    # Final combined trace built by app/chat contains one or more Text2SQL HS traces.
    for hs in trace.get("hs_resolutions") or []:
        if not isinstance(hs, dict):
            continue
        for product in hs.get("products") or []:
            if not isinstance(product, dict):
                continue
            if str(product.get("status") or "").upper() not in {"", "RESOLVED"}:
                continue
            _append_scope(out, product.get("product"), product.get("final_codes"), product.get("source"))

    # Single-node trace fallback.
    hs = trace.get("hs_resolution")
    if isinstance(hs, dict):
        for product in hs.get("products") or []:
            if isinstance(product, dict):
                _append_scope(out, product.get("product"), product.get("final_codes"), product.get("source"))

    # HS-recall answers themselves can carry a simple scope snapshot.
    scope = trace.get("scope")
    if isinstance(scope, dict):
        _append_scope(out, scope.get("product"), scope.get("codes") or scope.get("hs_code"), "current scope")

    return out


def build_execution_context(trace: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Small factual context describing how a captured answer was produced."""
    trace = trace or {}
    ctx: Dict[str, Any] = {}
    scopes = hs_scopes_from_trace(trace)
    if scopes:
        ctx["hs_scopes"] = scopes
    if trace.get("currency"):
        c = trace.get("currency") or {}
        ctx["currency"] = {
            k: c.get(k) for k in (
                "database_currency", "presentation_currency", "source_currency",
                "fx_rate_to_usd", "rate_timestamp", "provider"
            ) if c.get(k) is not None
        }
    if trace.get("route"):
        ctx["route"] = trace.get("route")
    return ctx


def stamp_execution_context(trace: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    trace = dict(trace or {})
    ctx = build_execution_context(trace)
    if ctx:
        trace["execution_context"] = ctx
    return trace


def compact_captured_responses(
    answers: Iterable[Dict[str, Any]] | None,
    limit: int = 6,
    answer_chars: int = 1200,
) -> List[Dict[str, Any]]:
    """Recent answer memory for prompts: prose + compact authoritative execution context."""
    rows = [a for a in (answers or []) if isinstance(a, dict)]
    out: List[Dict[str, Any]] = []
    for item in rows[-limit:]:
        q = str(item.get("question") or "").strip()
        a = str(item.get("answer") or "").strip()
        if not q and not a:
            continue
        row: Dict[str, Any] = {"question": q, "answer": a[:answer_chars]}
        ctx = build_execution_context(item.get("trace") if isinstance(item.get("trace"), dict) else {})
        if ctx:
            row["execution_context"] = ctx
        out.append(row)
    return out


def latest_hs_scopes(answers: Iterable[Dict[str, Any]] | None) -> List[Dict[str, Any]]:
    """Newest captured answer with a recorded HS execution scope."""
    for item in reversed(list(answers or [])):
        if not isinstance(item, dict):
            continue
        scopes = hs_scopes_from_trace(item.get("trace") if isinstance(item.get("trace"), dict) else {})
        if scopes:
            return scopes
    return []
