# trade_decision/text2sql/product_filter.py
"""
The filter of a product stands in the query exactly as it was chosen, with all its codes.

Why
    The AI had to copy the filter into the SQL. "Transformers" has seven codes, "garments" with fabrics more than
    twenty, and nothing checked whether one was left out. A lost code means lost buyers and too small totals.
    Copying a long filter also takes the AI several seconds.

What happens now
    named(question)        the text for the AI: a long filter is only called {{PRODUCT_1}}
    filled(sql, question)  puts the filter back in its place, under the name that the query gives the table there
    missing(sql, question) the error text for Prompt B when a part of the filter isn't in the SQL, before every query
    left_out(sql, question) what the user reads when the repair didn't bring it back either
    The filters are read from the contract that text2sql_tool.build_product_scopes_context adds to the question.
"""

from __future__ import annotations

import re
from typing import List, Tuple

PAIR_LINE = "Authoritative product-specific pair (preserve these semantics exactly):"
SHORT_FILTER = 120                      # letters: one or two codes are copied without mistakes
_BLOCK_RE = re.compile(rf"(?m)^Product: (.+)\n(?:.+\n)*?{re.escape(PAIR_LINE)}\n(.+)$")
_NAME_RE = re.compile(r"['\"`]?\{+\s*PRODUCT_(\d+)\s*\}+['\"`]?", re.IGNORECASE)
_CODE_RE = re.compile(r"'(\d+)%?'")
_WORDS_RE = re.compile(r"product_description_norm\s+(?:MATCH_ANY|LIKE)\s+'%?([^'%]*)%?'", re.IGNORECASE)
_COMMENT_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_TEXT_OR_COMMENT_RE = re.compile(rf"'(?:[^'\\]|\\.|'')*'|{_COMMENT_RE.pattern}", re.DOTALL)
_READ_RE = re.compile(r"\b(?:FROM|JOIN)\s*(?:\(|\s([`\w.]+)(?:\s+(?:AS\s+)?(?!(?:WHERE|GROUP|ORDER|HAVING|LIMIT|UNION|INTERSECT|EXCEPT|JOIN|INNER|"
                      r"LEFT|RIGHT|FULL|CROSS|ON|USING|LATERAL)\b)([`\w]+))?)", re.IGNORECASE)
_NEXT_QUERY_RE = re.compile(r"\b(?:UNION|INTERSECT|EXCEPT)\b", re.IGNORECASE)
_HOW_TO_WRITE = ("{names} stand{s} for the complete filter of the product (table alias td). In the SQL write {names} itself, without quotes, in "
                 "every place where this filter belongs. It is a condition like any other: WHERE {first} AND ..., CASE WHEN {first} "
                 "THEN .... The system puts the filter there. Never write its codes or its words yourself.")


def _filters(question: str) -> List[Tuple[str, str]]:
    """(product, filter) of each product, in the order of the contract."""
    return _BLOCK_RE.findall(question or "")


def named(question: str) -> str:
    names = []
    for n, (_, long_filter) in enumerate(_filters(question), 1):
        if len(long_filter) > SHORT_FILTER:
            names.append(f"{{{{PRODUCT_{n}}}}}")
            question = question.replace(long_filter, names[-1])
    if not names:
        return question
    return f"{question}\n\n{_HOW_TO_WRITE.format(names=' and '.join(names), s='s' * (len(names) == 1), first=names[0])}"


def _table_name_at(sql: str, at: int) -> str:
    """The name of the table that a condition at this place is about, "td." or "": in the smallest brackets around it that
    read a table, the shipments if they are read there."""
    plain = _TEXT_OR_COMMENT_RE.sub(lambda text: " " * len(text[0]), sql)
    around, opened = [(0, len(plain))], []
    for i, letter in enumerate(plain):
        if letter == "(":
            opened.append(i)
        elif letter == ")" and opened:
            around.append((opened.pop(), i))
    for start, end in sorted((a for a in around if a[0] <= at < a[1]), key=lambda a: a[1] - a[0]):
        inner = [a for a in around if start < a[0] and a[1] < end]
        level = "".join(" " if any(a < i <= b for a, b in inner) else plain[i] for i in range(start + bool(start), end))
        here = at - start - bool(start)
        ends = [m.start() for m in _NEXT_QUERY_RE.finditer(level)]
        first, last = max([e for e in ends if e <= here], default=0), min([e for e in ends if e > here], default=len(level))
        reads = sorted(_READ_RE.finditer(level, first, last), key=lambda read: "imports_exports" not in (read[1] or "").lower())
        if reads:
            return f"{reads[0][2]}." if reads[0][2] else ""
    return "td."


def filled(sql: str, question: str) -> str:
    filters, whole = _filters(question), sql or ""
    def fill(name: re.Match) -> str:
        n = int(name[1])
        return filters[n - 1][1].replace("td.", _table_name_at(whole, name.start())) if 0 < n <= len(filters) else name[0]
    return _NAME_RE.sub(fill, whole)


def _lost(sql: str, question: str) -> List[Tuple[int, str, str, List[str], bool]]:
    """(number, product, filter, codes that are not in the SQL, whether its words are not in it) of each product with a gap."""
    sql = _COMMENT_RE.sub(" ", sql or "")
    codes = set(_CODE_RE.findall(sql))                  # LIKE '080132%', or LEFT(td.hs_code, 6) IN ('080132')
    said = set(re.findall(r"\w+", " ".join(re.findall(r"'([^']*)'", sql)).upper()))
    gaps = []
    for n, (product, whole) in enumerate(_filters(question), 1):
        lost = [code for code in dict.fromkeys(_CODE_RE.findall(whole)) if code not in codes]
        no_words = any(not said & set(text.upper().split()) for text in _WORDS_RE.findall(whole))
        if lost or no_words:
            gaps.append((n, product, whole, lost, no_words))
    return gaps


def missing(sql: str, question: str) -> str:
    """"" when every code and every word of every product is in the SQL."""
    unknown = _NAME_RE.search(_COMMENT_RE.sub(" ", sql or ""))
    if unknown:
        return f"{unknown[0]} is not one of the product filters of this question. Use only those that the contract names."
    for n, product, whole, lost, no_words in _lost(sql, question):
        use = f"{{{{PRODUCT_{n}}}}}" if len(whole) > SHORT_FILTER else whole
        what = ", ".join(lost + ["the words to search for in product_description_norm"] * no_words)
        return (f"The filter of {product} is not complete: {what} {'is' if len(lost) + no_words == 1 and lost else 'are'} missing. "
                f"Write {use} in every place where the SQL filters by {product}, and change nothing else.")
    return ""


def left_out(sql: str, question: str) -> str:
    """One line for the user about each filter that is still not complete."""
    lines = []
    for _, product, _, lost, no_words in _lost(sql, question):
        if lost:
            lines.append(f"These figures leave out a part of {product.lower()}: HS {', '.join(lost)}.")
        if no_words:
            lines.append(f"These figures can also hold other goods than {product.lower()}, because some of its HS codes are shared with them.")
    return " ".join(lines)
