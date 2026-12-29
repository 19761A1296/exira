# hs_layer/product_words.py
"""
Which words of a product must be searched beside its HS code. Decided by code, so that it is the same every time.

Why
    "Bamboo toothbrushes" has HS 960321, and that code holds ALL toothbrushes. So the word BAMBOO must stand in the
    query. The AI was asked whether it must, and it said yes in one run and no in the next: the same question listed
    importers of bamboo toothbrushes once and importers of any toothbrush the next time. It also shortened the
    product to "toothbrushes" now and then.

Rule (only for products that are not a line of the checked table, which has its own words)
    1. Typed code of a product that IS in the table: the table says whether the code is only this product.
    2. The official title of the code names the product itself ("Brushes; toothbrushes") but not another word of it
       (BAMBOO): that word is needed. It names all of them: the code alone is enough.
    3. The title doesn't name the product (HS 0801 for KAJU), or only a word such as FRESH or ELECTRIC is missing:
       the AI decides, once. Its first answer is kept for every chat (judged_codes.py, 7 days).

Public API
    settle(product, store)              -> the product with set_apart / shared_codes settled
    whole_names(terms, question)        -> the terms, with a word that the AI left out put back
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from hs_layer import hs_resolver, judged_codes, product_codes

# Words that titles and records often leave out. A missing one proves nothing.
_WEAK = frozenset("""
    FRESH RAW WHOLE NATURAL DRY NEW USED ELECTRIC ELECTRICAL ELECTRONIC INDUSTRIAL COMMERCIAL AUTOMATIC DOMESTIC HOUSEHOLD
    QUALITY PREMIUM HIGH LOW BEST GOOD GRADE BULK WHOLESALE RETAIL FINISHED COMPLETE GENERAL VARIOUS DIFFERENT MADE BASED
    IMPORTED EXPORTED GLOBAL WORLD TOTAL MAJOR MAIN TOP BIG LARGE SMALL LOCAL PRODUCT PRODUCTS GOODS ITEMS ITEM""".split())
_AFTER_HEAD_RE = re.compile(r"(?i)\s(?:of|made|for|with|from|in)\s")
_BEFORE_RE = r"(?i)\b(?:of|for|sell|sells|buy|buys|import|imports|importing|export|exports|exporting|supply|supplies)\s+((?:[a-z][\w'-]*\s+){1,2})"


def _title(code: str) -> str:
    """The title of a code, or of all codes of a heading."""
    titles = hs_resolver._HS_TITLES
    said = titles.get(code[:6], "") if len(code) >= 6 else " ; ".join(t for c, t in titles.items() if c.startswith(code))
    return hs_resolver._LEFT_OUT_RE.sub(" ", said.upper())


def _says(title: str, word: str) -> bool:
    if hs_resolver._says(title, word):
        return True
    joined = re.sub(r"[\s-]+", "", title)               # "tooth brushes" is TOOTHBRUSHES
    return len(word) >= 7 and any(form in joined for form in hs_resolver._word_forms(word).split())


def _by_table(term: str, code: str) -> Optional[Tuple[bool, List[str]]]:
    """(is this code only this product, the words it needs) for a product of the table, None when the table can't say."""
    line = product_codes._line_of(term)
    if not line:
        return None
    product = product_codes.table()[0][line]
    if any(code.startswith(own) for own in product["own"]):
        return True, []
    if product["say"] and any(code.startswith(c) or c.startswith(code) for c in product["shared"] + product["own"]):
        return False, list(product["say"])
    return None


def _by_title(term: str, code: str) -> Optional[Tuple[bool, List[str]]]:
    words = hs_resolver._product_words(term)
    head = (hs_resolver._product_words(_AFTER_HEAD_RE.split(term)[0]) or words)[-1:]
    title = _title(code)
    if not words or not title or not _says(title, head[0]):
        return None
    missing = [w for w in words if not _says(title, w)]
    needed = [w for w in missing if w not in _WEAK and len(w) > 2]          # SS in "SS cutlery": the title writes it out
    if missing and not needed:
        return None
    return not needed, [w.lower() for w in needed]


def _kept(product: Dict[str, Any], store: Any) -> Dict[str, Any]:
    """The AI's answer, the first one for all chats."""
    about = ("set apart", hs_resolver.product_name(str(product.get("term") or "")), sorted(product["codes"]), hs_resolver._CODES_VERSION)
    earlier = judged_codes.find(store, about)
    if earlier:
        return {**product, **earlier}
    if product.get("set_apart") is not None:
        judged_codes.keep(store, about, {k: product.get(k) for k in ("set_apart", "shared_codes")})
    return product


def settle(product: Dict[str, Any], store: Any = None) -> Dict[str, Any]:
    codes, term = product.get("codes") or [], str(product.get("term") or "")
    if product.get("line") or not codes or any(len(c) < 4 for c in codes):
        return product                      # the table has its own words, and a chapter always needs the product's words
    found = {code: _by_table(term, code) or _by_title(term, code) for code in codes}
    if not any(found.values()):
        return _kept(product, store)
    if not all(found.values()):             # the other codes stay as the AI judged them
        product = _kept(product, store)
    ai_words = product.get("set_apart")
    ai_shared = codes if product.get("shared_codes") is None and ai_words else product.get("shared_codes") or []
    shared = [c for c in codes if (not found[c][0] if found[c] else c in ai_shared)]
    words = [w for c in shared for w in (found[c][1] if found[c] else ai_words or [])]
    out = {**product, "shared_codes": shared, "set_apart": hs_resolver._dedupe(words)}
    line = product_codes._line_of(term)
    if shared and line and all(found[c] == _by_table(term, c) for c in shared):
        out["line"] = line                  # its words are written as in the table: STAINLESS|INOX
    return out


def whole_names(terms: List[str], question: str) -> List[str]:
    """"Importers of bamboo toothbrushes": the AI sometimes names only "toothbrushes". A word directly before the product
    is put back when it is a word of some product name in the table, and no country and no word of any question."""
    known = _name_words()
    out = []
    for term in terms:
        m = re.search(_BEFORE_RE + re.escape(term) + r"(?!\w)", question)
        kept: List[str] = []
        for word in reversed(m[1].split() if m else []):
            plain = product_codes.plain_name(word)
            if (plain not in known or plain in _WEAK | product_codes._IN_ANY_QUESTION | product_codes._ALSO_A_PLACE
                    or product_codes._ORIGIN_RE.fullmatch(word)):
                break
            kept.insert(0, word)
        # Another product of the question is no part of this one's name.
        out.append(term if not kept or any(" ".join(kept).lower() == t.lower() for t in terms) else " ".join([*kept, term]))
    return hs_resolver._dedupe(out)


_words: Optional[frozenset] = None


def _name_words() -> frozenset:
    global _words
    if _words is None:
        _words = frozenset(w for name in product_codes.table()[1] for w in name.split() if len(w) > 2 and w.isalpha())
    return _words