# hs_layer/product_codes.py
"""
The checked product table: a product word always gives the same HS codes.

Why
    The AI chose the codes of a product anew in every chat, and it didn't always choose the same: "spices" was
    0904 and 0910 once and only 0910 the next time. Raw cashew was mixed with shelled cashew, stainless pipes got
    the codes of ordinary steel. Wrong codes mean wrong buyers and wrong totals.

What happens now
    hs_layer/product_codes.json holds the products that exporters and importers ask about, written once and
    checked against the official HS titles and a year of shipment records. It is read before any AI is asked.
    Only the whole name counts: "rice cooker" is not "rice". A word that isn't in the table is resolved as before
    (the ladder in hs_resolver.py), and its name is printed, so that it can be added.

    A word with several meanings ("nuts") is settled by the question (its words, its other products), then by the
    meaning it had earlier in the chat, then by the other products of the chat, then by the user's own products.
    When nothing says it, the usual meaning is taken: the first one in the file. The user reads which meaning was
    taken and is never asked. "quiet": true in the file: the usual meaning is taken without a word ("apple", the fruit).
    "hints" beside a meaning: more words that point to it, not shown to the user.

One product in the file
    name, words     what people call it. Capitals, plurals, accents and hyphens make no difference
    own             codes that hold this product: every record counts
    shared          codes that also hold other goods: only records whose description has the words in "say"
    say             all of them are needed, "STAINLESS|INOX" is one of the two
    part            only without own codes: which part of the trade under the shared codes is this product (records of
                    June to August 2026). Below ENOUGH_FOR_THE_UN, UN figures would mostly be about other goods,
                    so shipment records answer
    kinds           codes with very different prices, for price questions
    apart           what a user may think is included, but isn't

Env
    HS_CHECKED_LIST   (default: 1)    0 = every product is resolved by the AI, as before
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

CHECKED_LIST = (os.getenv("HS_CHECKED_LIST") or "1").strip() != "0"
TABLE_PATH = Path(__file__).resolve().parent / "product_codes.json"
SHOWN_CODES = 4                         # so many codes are named to the user, then "and 3 more"
ENOUGH_FOR_THE_UN = 0.25                # of the records or the value, whichever is more: many descriptions don't name the product
_LETTERS = str.maketrans({"đ": "d", "Đ": "D", "ı": "i", "ß": "ss", "ø": "o", "Ø": "O", "ł": "l", "Ł": "L"})
# How near two codes are: the same heading, the same chapter, or both food (chapters 1 to 24).
_NEARNESS = (lambda code: code[:4] if len(code) > 3 else None, lambda code: code[:2], lambda code: code[:2] <= "24" or None)
# Words of any question. They stand in the table too ("nuts with shell", "beverage cans"), but say nothing about the product.
_IN_ANY_QUESTION = frozenset("""
    ALL AND FOR FROM WITH OTHER TOGETHER KIND TYPE SOURCE DATA LEVEL PRODUCT MATERIAL SERVICE SOLUTION SET SECTION TABLE
    CAN LEADS LEAVE FACE HAND WATCH MONITOR DISPLAY EXTRACT COVER CONTROL DRIVE CUT TAP MIX SPREAD WORK MAKEUP BALANCE BIT
    COMPOUND PRESSURE GENERATION FLOW FLAT GROUND CORE SCALE DATE POSITION LIFE LIVE LONG OLD READY ROUND HOT SELF WELL
    AIR SEA SHIP SHIPPING CARGO CONTAINER BULK BOARD OFFICE PLANT TRAVEL CHINA FRENCH INDONESIAN""".split())
# "Indian basmati" is basmati: the country stays in the question. Names like "french fries" stand in the table as a whole.
_ORIGIN_RE = re.compile(r"\b(?:african|american|argentine|argentinian|australian|bangladeshi|brazilian|british|canadian|chilean|chinese|"
                        r"colombian|dutch|ecuadorian|egyptian|ethiopian|french|german|indian|indonesian|iranian|italian|japanese|kenyan|"
                        r"korean|malaysian|mexican|moroccan|pakistani|peruvian|philippine|polish|russian|spanish|sri lankan|swiss|"
                        r"taiwanese|tanzanian|thai|turkish|ukrainian|vietnamese)\b", re.IGNORECASE)
_HS_CODE_RE = re.compile(r"\bHSN?\s*(?:codes?)?\s*:?\s*\d[\d.]*", re.IGNORECASE)


def plain_name(text: str) -> str:
    """"Açúcar", "Men's T-shirts", "S.S. pipes & tubes" -> "ACUCAR", "MEN T SHIRT", "SS PIPE AND TUBE"."""
    from hs_layer.hs_resolver import product_name          # that module reads this one
    plain = unicodedata.normalize("NFKD", (text or "").translate(_LETTERS))
    plain = re.sub(r"\b(?:\w\.){2,}", lambda short: short[0].replace(".", ""), "".join(c for c in plain if not unicodedata.combining(c)))
    return product_name(re.sub(r"[-/]", " ", re.sub(r"['\u2019](?=s\b)", "", plain, flags=re.IGNORECASE)).replace("&", " and "))


def _load() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str], Dict[str, List[Dict[str, str]]]]:
    """({name: product}, {word: name}, {word with several meanings: [{"label", "line"}]})"""
    try:
        table = json.loads(TABLE_PATH.read_text(encoding="utf-8")) if CHECKED_LIST else {}
        lines = {p["name"]: p for p in table.get("products") or []}
        words = {plain_name(word): name for name, p in lines.items() for word in [name, *p["words"]]}
        several = {plain_name(a["word"]): [{**m, "quiet": bool(a.get("quiet"))} for m in a["meanings"] if m["line"] in lines]
                   for a in table.get("ask") or []}
        return lines, words, several
    except Exception as exc:            # without the table, every product is resolved as before
        print(f"[HS_LAYER] no checked product table: {type(exc).__name__}: {exc}")
        return {}, {}, {}


_table: Optional[Tuple[Dict[str, Any], Dict[str, str], Dict[str, Any]]] = None


def table() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str], Dict[str, List[Dict[str, str]]]]:
    global _table
    if _table is None:
        _table = _load()
    return _table


def _ways_to_say(term: str) -> List[str]:
    """The term as it is, then without a short form in brackets ("stainless steel (SS) pipes"), an HS code or an origin,
    then with "kernels of cashew", "kernels, cashew" and "kernels (cashew)" turned round."""
    plain = re.sub(r"\(\s*\)", " ", _HS_CODE_RE.sub(" ", re.sub(r"\([A-Z0-9.&]{1,6}\)", " ", term or "")))
    turned = re.fullmatch(r"\s*(.+?)(?:\s+of\s+|\s*[,(]\s*)(.+?)\)?\s*", plain, re.IGNORECASE)
    ways = [term, plain, _ORIGIN_RE.sub(" ", plain)] + ([f"{turned[2]} {turned[1]}"] if turned else [])
    return list(dict.fromkeys(map(plain_name, ways)))


def meanings(term: str) -> List[Dict[str, str]]:
    """The meanings of a word that names different products, [] for any other word."""
    several = table()[2]
    return next((several[name] for name in _ways_to_say(term) if name in several), [])


def codes_of(names: Sequence[str]) -> List[str]:
    """All codes of these products."""
    lines = table()[0]
    return list(dict.fromkeys(code for name in names for code in lines[name]["own"] + lines[name]["shared"]))


def short_codes(found: Sequence[str]) -> str:
    """"HS 0801, 0802". A long list is cut, and says so."""
    left = len(found) - SHOWN_CODES
    return f"HS {', '.join(found[:SHOWN_CODES])}" + (f" and {left} more" if left > 0 else "")


def _line_of(term: str) -> Optional[str]:
    words = table()[1]
    return next((words[name] for name in _ways_to_say(term) if name in words), None)


def _meaning_by_codes(several: List[Dict[str, str]], around: Sequence[str]) -> Optional[Dict[str, str]]:
    """The one meaning that is near to these codes: beside bolts, nuts are steel nuts."""
    for kind in _NEARNESS:
        near = {kind(code) for code in around} - {None}
        fits = [m for m in several if near & {kind(code) for code in codes_of([m["line"]])}]
        if fits:
            return fits[0] if len(fits) == 1 else None
    return None


def _meaning_by_word(several: List[Dict[str, str]], names: Sequence[str], question: str) -> Optional[Dict[str, str]]:
    """The one meaning whose own word stands in the question: "glasses for drinking" are drinking glasses.
    names: the products of the question, whose own words say nothing here."""
    own = [set(plain_name(f"{m['label']} {m.get('hints', '')}").split()) for m in several]
    said = {word for word in plain_name(question).split() if len(word) > 2} - _IN_ANY_QUESTION - set(plain_name(" ".join(names)).split())
    fits = [m for i, m in enumerate(several) if said & (own[i] - set().union(*own[:i], *own[i + 1:]))]
    return fits[0] if len(fits) == 1 else None


def find(term: str, question: str, others: Sequence[str] = (), before: Sequence[str] = (),
         chat: Sequence[str] = (), business: Sequence[str] = ()) -> Optional[Dict[str, Any]]:
    """None: the table doesn't have this word. Else {"lines": names of the products, "why": for the log,
    "told": what the user must read}. When nothing says which meaning, it is the usual one.
    others: the other products of the question. before: the lines that this word had earlier in the chat.
    chat, business: the codes of the products that this chat was about, and of the user's own products."""
    line = _line_of(term)
    if line:
        return {"lines": [line], "why": "in the checked product table", "told": ""}
    several = meanings(term)
    if not several:
        return None
    beside = [line for line in map(_line_of, others) if line]
    guess, why = _meaning_by_word(several, [term, *others], question) or _meaning_by_codes(several, codes_of(beside)), "the question"
    if not guess and before and all(name in table()[0] for name in before):
        return {"lines": list(before), "why": "as earlier in this chat", "told": ""}
    if not guess:
        guess, why = _meaning_by_codes(several, chat), "this chat"
    if not guess:
        guess, why = _meaning_by_codes(several, business), "the user's business"
    if not guess:
        guess = several[0]
        told = "" if guess["quiet"] else as_read(term, guess["label"], codes_of([guess["line"]]), [m["label"] for m in several[1:]])
        return {"lines": [guess["line"]], "why": f"no hint, so the usual meaning: {guess['label']}", "told": told}
    if guess is several[0] and guess["quiet"]:
        return {"lines": [guess["line"]], "why": f"{why} points to {guess['label']}", "told": ""}
    others_of_it = [m["label"] for m in several if m is not guess]
    return {"lines": [guess["line"]], "why": f"{why} points to {guess['label']}",
            "told": as_read(term, guess["label"], codes_of([guess["line"]]), others_of_it)}


def as_read(term: str, meaning: str, codes: Sequence[str], others: Sequence[str]) -> str:
    """What the user reads when the bot chose a meaning."""
    return f"I read \u201c{term}\u201d as {meaning} ({short_codes(codes)}). If you meant {' or '.join(others)}, please say so."


def as_products(term: str, names: List[str]) -> List[Dict[str, Any]]:
    """The products of these lines, as the HS layer passes them on. One line keeps the user's own word."""
    out = []
    for name in names:
        product = table()[0][name]
        out.append({"term": term if len(names) == 1 else name, "asked": term, "codes": codes_of([name]), "source": "Checked product table",
                    "meaning": name, "judged": True, "line": name, "set_apart": list(product["say"]),
                    "shared_codes": list(product["shared"]), "statistics_codes": list(product["own"] or product["shared"])})
    return out


def named_in(text: str, names: Dict[str, List[int]]) -> List[int]:
    """The numbers behind those names that stand in the text. The longest name counts, also when it is another product of
    the table: "rice bran oil" doesn't name rice, and "basmati rice" is not all rice."""
    words, found = plain_name(text).split(), []
    known = table()[1]
    longest = max((len(name.split()) for name in [*names, *known]), default=0)
    at = 0
    while at < len(words):
        pieces = [" ".join(words[at:at + n]) for n in range(min(longest, len(words) - at), 0, -1)]
        name = next((piece for piece in pieces if piece in names or piece in known), "")
        found += names.get(name, [])
        at += len(name.split()) or 1
    return list(dict.fromkeys(found))


# Words of a question that are also a product in the table: a top (garment), turkey meat, chile peppers, china (porcelain).
_ALSO_A_PLACE = frozenset("TOP TURKEY CHILE CHINA PORT JORDAN GUINEA GUERNSEY JERSEY JAPAN PANAMA".split())


def may_name_a_product(text: str) -> bool:
    """Does a product name of the table stand in this text? Only a hint: the AI decides what the products are."""
    words, several = plain_name(_HS_CODE_RE.sub(" ", text or "")).split(), table()[2]
    known = table()[1]
    longest = max((len(name.split()) for name in [*known, *several]), default=0)
    skip = _IN_ANY_QUESTION | _ALSO_A_PLACE
    return any((piece in known or piece in several) and piece not in skip
               for at in range(len(words)) for n in range(1, longest + 1) if at + n <= len(words)
               for piece in [" ".join(words[at:at + n])])


def names_of(line: Optional[str]) -> List[str]:
    """What people call the product of this line."""
    product = table()[0].get(line)
    return [product["name"], *product["words"]] if product else []


def too_small_a_part(line: Optional[str]) -> bool:
    """The product has no code of its own, and most of the trade under its codes is other goods."""
    product = table()[0].get(line) or {}
    return bool(product) and not product["own"] and (product.get("part") or 0) < ENOUGH_FOR_THE_UN


def note_for_prices(line: Optional[str], searched: Sequence[str]) -> str:
    """The kinds of a product, among the codes that are searched, whose prices can't be put in one average."""
    kinds = (table()[0].get(line) or {}).get("kinds") or {}
    here = [f"HS {code} = {kind}" for code, kind in kinds.items() if any(c.startswith(code) or code.startswith(c) for c in searched)]
    return "; ".join(here) if len(here) > 1 else ""