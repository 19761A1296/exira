"""Deterministic recall for HS scopes already used in the current session.

This module exists so follow-up questions such as
"which HS code did you use for that analysis?" never go back through the
Analyzer -> Flow Builder -> Trade stack.  The answer comes from the scope the
engine actually used, then from the per-company HS cache, then from recent
question context.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional

from summarizer.captured_response_memory import latest_hs_scopes


_HS_RECALL_RE = re.compile(
    r"(?is)\bhs(?:\s+codes?)?\b.*\b(?:used|use|using|applied|apply|analysis|answer|result|gave|given|previous|last|that|this|checked|check|included|exclude|excluded)\b"
    r"|\b(?:which|what|tell\s+me|for\s+which|did\s+you|were|was)\b.*\bhs(?:\s+codes?)?\b.*\b(?:analysis|answer|result|used|applied|gave|given|checked|check|included|exclude|excluded)\b"
    r"|\b(?:did\s+you|were|was)\b.*\b(?:check|checked|include|included|use|used|apply|applied)\b.*\b(?:all|these|those|mentioned|four|codes?)\b"
)

_HS_VERIFY_RE = re.compile(
    r"(?is)\b(?:did\s+you|were|was)\b.*\b(?:check|checked|include|included|use|used|apply|applied)\b"
    r"|\b(?:all|which|any)\b.*\bhs(?:\s+codes?)?\b.*\b(?:checked|included|used|applied|excluded)\b"
)

_GENERIC_PRODUCT_WORDS = {
    "product", "products", "analysis", "answer", "result", "scope", "hs", "code", "codes"
}


def is_hs_scope_recall(question: str) -> bool:
    """True only for a backward-looking question about an HS scope already used."""
    q = " ".join((question or "").split()).strip()
    if not q:
        return False
    # Verification follow-ups often say "all of these mentioned HS codes" but
    # sometimes omit the literal HS token ("did you check all of these codes?").
    low = q.lower()
    if "hs" not in low and "code" not in low and not _HS_VERIFY_RE.search(q):
        return False
    return bool(_HS_RECALL_RE.search(q))


def _codes(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        raw = [str(x).strip() for x in value]
    else:
        raw = [x.strip() for x in re.split(r"[,;/|]", str(value))]
    out: List[str] = []
    for token in raw:
        token = re.sub(r"\D", "", token)
        if token and token not in out:
            out.append(token)
    return out


def _row_codes(row: Dict[str, Any]) -> List[str]:
    return _codes(row.get("hs_codes") or row.get("codes") or row.get("selected_hs_codes"))


def _norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _matches_product(text: str, row: Dict[str, Any]) -> bool:
    hay = f" {_norm(text)} "
    for field in ("product", "meaning"):
        candidate = _norm(row.get(field))
        if not candidate or candidate in _GENERIC_PRODUCT_WORDS:
            continue
        if f" {candidate} " in hay:
            return True
        # Cache rows occasionally use a decorated meaning, e.g. "rice (milled)".
        parts = [p for p in candidate.split() if len(p) >= 3]
        if parts and all(f" {p} " in hay for p in parts[:2]):
            return True
    return False


def _select_cache_rows(
    question: str,
    rows: Iterable[Dict[str, Any]],
    recent_questions: Iterable[str] | None,
) -> List[Dict[str, Any]]:
    rows = [r for r in rows if isinstance(r, dict) and _row_codes(r)]
    if not rows:
        return []

    direct = [r for r in rows if _matches_product(question, r)]
    if direct:
        return direct

    # Resolve anaphora ("that analysis") from the newest user question that names
    # one of the cached products.
    for prior in reversed(list(recent_questions or [])):
        matched = [r for r in rows if _matches_product(prior, r)]
        if matched:
            return matched

    # One cached product is unambiguous even when the follow-up does not name it.
    products = {_norm(r.get("product")) for r in rows if _norm(r.get("product"))}
    if len(products) == 1:
        defaults = [r for r in rows if str(r.get("default") or "").lower() == "yes"]
        return defaults or rows

    return []


def _human_codes(codes: List[str]) -> str:
    if not codes:
        return ""
    if len(codes) == 1:
        return codes[0]
    if len(codes) == 2:
        return f"{codes[0]} and {codes[1]}"
    return ", ".join(codes[:-1]) + f", and {codes[-1]}"


def answer_hs_scope_recall(
    question: str,
    current_scope: Optional[Dict[str, Any]] = None,
    hs_cache: Optional[Dict[str, Any]] = None,
    recent_questions: Optional[Iterable[str]] = None,
    captured_responses: Optional[Iterable[Dict[str, Any]]] = None,
) -> Optional[str]:
    """Return a deterministic HS-scope recall answer, or None if not a recall.

    `current_scope` wins because it is the exact active scope the engine most
    recently used.  The cache is the fallback for older product-specific scope.
    """
    if not is_hs_scope_recall(question):
        return None

    verify = bool(_HS_VERIFY_RE.search(" ".join((question or "").split())))

    # The captured answer trace is stronger evidence than today's cache: it says
    # exactly which HS scope produced that particular previous answer.
    captured_scopes = latest_hs_scopes(captured_responses)
    if captured_scopes:
        all_codes: List[str] = []
        products: List[str] = []
        for row in captured_scopes:
            product = str(row.get("product") or "").strip()
            if product and product not in products:
                products.append(product)
            for code in _codes(row.get("hs_codes")):
                if code not in all_codes:
                    all_codes.append(code)
        if all_codes:
            product_text = products[0] if len(products) == 1 else "the previous analysis"
            if verify:
                return (
                    f"Yes. All of those HS codes - {_human_codes(all_codes)} - were included "
                    f"in the scope used for {product_text}. They were evaluated together as one "
                    f"HS scope, not as separate standalone analyses."
                )
            if len(products) == 1:
                return f"That analysis used the HS scope for {products[0]}: HS {_human_codes(all_codes)}."
            return f"That analysis used HS {_human_codes(all_codes)}."

    current_scope = current_scope or {}
    scope_codes = _codes(current_scope.get("codes"))
    if not scope_codes:
        scope_codes = _codes(current_scope.get("hs_code"))
    scope_product = str(current_scope.get("product") or "").strip()

    if scope_codes:
        if verify:
            subject = f" for {scope_product}" if scope_product else ""
            return (
                f"Yes. All of those HS codes - {_human_codes(scope_codes)} - were included in the "
                f"analysis scope{subject}. They were evaluated together as one HS scope, not as "
                f"separate standalone analyses."
            )
        if scope_product:
            return (
                f"That analysis used the HS scope for {scope_product}: "
                f"HS {_human_codes(scope_codes)}."
            )
        return f"That analysis used HS {_human_codes(scope_codes)}."

    cache = hs_cache or {}
    rows = cache.get("rows") if isinstance(cache, dict) else []
    selected = _select_cache_rows(question, rows or [], recent_questions)
    if selected:
        all_codes: List[str] = []
        products: List[str] = []
        for row in selected:
            product = str(row.get("product") or "").strip()
            if product and product not in products:
                products.append(product)
            for code in _row_codes(row):
                if code not in all_codes:
                    all_codes.append(code)
        if all_codes:
            if verify:
                subject = f" for {products[0]}" if len(products) == 1 else ""
                return (
                    f"Yes. All of those HS codes - {_human_codes(all_codes)} - are in the stored "
                    f"HS scope{subject}. They are treated together as one scope unless a query "
                    f"explicitly asks for a per-code breakdown."
                )
            if len(products) == 1:
                return (
                    f"That analysis used the HS scope for {products[0]}: "
                    f"HS {_human_codes(all_codes)}."
                )
            if products:
                return (
                    f"The relevant cached HS scope is HS {_human_codes(all_codes)} "
                    f"for {', '.join(products)}."
                )
            return f"That analysis used HS {_human_codes(all_codes)}."

    # This is still a recall intent, but there is no reliable scope to report.
    # Returning a safe message here is better than creating a new trade flow.
    return (
        "I can see that you're asking about the HS scope used in the earlier analysis, "
        "but that scope is no longer available in this session state. I won't guess it."
    )
