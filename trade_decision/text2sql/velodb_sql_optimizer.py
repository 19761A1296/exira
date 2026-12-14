"""
velodb_sql_optimizer.py

Execution-time SQL optimizer for VeloDB.

Input : SQL written by Text2SQL (Prompt A / Prompt B / local repair).
Output: SQL that is actually sent to the database.

It replaces the per-row token fuzzy predicate

    ARRAY_COUNT(tok -> (CHAR_LENGTH(tok) BETWEEN <min> AND <max>
                        AND NGRAM_SEARCH(tok, '<PRODUCT>', <n>) >= <threshold>),
                SPLIT_BY_STRING(<column>, ' ')) > 0

with an inverted-index lookup

    (<column> MATCH_ANY '<variation1> <variation2> ...')

where the variations are one-edit spellings of <PRODUCT> (delete, insert,
replace, adjacent swap) that pass the same length window and n-gram threshold.

Capping (new)
-------------
A long product name can produce 300-1000+ variations, most with the SAME
n-gram score, so "top N by score" would keep arbitrary ones (0RICE, 1RICE...).
Instead every variation gets a *typo-likelihood cost* from the kind of edit
that produced it, and only the most likely ones are kept:

    cheapest  adjacent swap (RCIE), dropped letter (RIC), doubled/undoubled
              letter (RIICE, CHILI), plural S (RICES)
              vowel swap (RECE), keyboard-neighbour key (RUCE)
    costly    other substitutions / insertions
    penalised edits on the first letter, inserting before the word
              (RICE -> PRICE), any digit (RICE1)

The exact product spelling is always kept. Cap size: VELODB_FUZZY_MAX_VARIATIONS
(default 20; 0 = no cap, i.e. the old behaviour).

Unlikely edits are dropped (VELODB_FUZZY_MAX_COST, default 2.0), so short
words get a short list instead of being padded with junk.

VELODB_FUZZY_RANK_ALL_EDITS=1 ranks every one-edit spelling instead of only
those passing the n-gram threshold (catches TUMERIC, RCIE). Off by default.

Optional: pass `known_tokens` (a set of words that really occur in the column,
e.g. loaded from a token-vocabulary table) to select_variations() to keep only
variations that exist in the data.

The original SQL is never modified in place: callers keep showing / repairing the
original SQL and only pass the optimized text to the DB. If anything goes wrong,
the original SQL is returned unchanged.
"""

import os
import re
from functools import lru_cache
from typing import Dict, FrozenSet, List, Optional, Tuple

# ==================================================
# CONFIGURATION
# ==================================================

ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
VOWELS = set("AEIOU")

# Max variations sent in MATCH_ANY (exact word included). 0 = unlimited.
MAX_VARIATIONS = int(os.getenv("VELODB_FUZZY_MAX_VARIATIONS", "20"))

# Drop variations whose typo cost is above this (random inserted / replaced
# letters cost 2.5-3.0+). Set to 0 to disable and always fill up to the cap.
MAX_COST = float(os.getenv("VELODB_FUZZY_MAX_COST", "2.0"))

# Default: keep the original rule (variation must pass NGRAM threshold).
# 1 = rank ALL one-edit spellings in the length window, ignoring the n-gram
# threshold. Catches mid-word typos like TUMERIC / RCIE that bigram scoring
# rejects. Every candidate is still exactly one edit from the product.
RANK_ALL_EDITS = os.getenv("VELODB_FUZZY_RANK_ALL_EDITS", "0").strip() == "1"

# QWERTY neighbours — a wrong key is usually next to the right one.
_KEYBOARD_ROWS = ["QWERTYUIOP", "ASDFGHJKL", "ZXCVBNM"]
_NEIGHBOURS: Dict[str, set] = {}
for _r, _row in enumerate(_KEYBOARD_ROWS):
    for _c, _ch in enumerate(_row):
        near = set()
        for _dr in (-1, 0, 1):
            rr = _r + _dr
            if 0 <= rr < len(_KEYBOARD_ROWS):
                for _dc in (-1, 0, 1):
                    cc = _c + _dc
                    if 0 <= cc < len(_KEYBOARD_ROWS[rr]) and (_dr or _dc):
                        near.add(_KEYBOARD_ROWS[rr][cc])
        _NEIGHBOURS[_ch] = near

# Edit costs (lower = more likely a real typo / spelling variant).
COST_EXACT = 0.0
COST_SWAP = 1.0            # RICE -> RCIE
COST_UNDOUBLE = 1.0        # CHILLI -> CHILI
COST_DOUBLE = 1.1          # RICE -> RIICE
COST_DELETE = 1.2          # RICE -> RIC
COST_PLURAL_S = 1.3        # RICE -> RICES
COST_VOWEL = 1.5           # RICE -> RECE
COST_KEYBOARD = 1.6        # RICE -> RUCE
COST_REPLACE = 2.5         # any other letter swap
COST_INSERT = 3.0          # any other inserted letter
PENALTY_FIRST_CHAR = 1.0   # first letter is rarely mistyped
PENALTY_PREFIX = 2.0       # inserting before the word makes new words (PRICE)
PENALTY_DIGIT = 5.0        # digits almost never appear in product typos


# ==================================================
# N-GRAM SIMILARITY
# ==================================================

def ngram_similarity(word1: str, word2: str, n: int = 2) -> float:
    word1 = word1.upper()
    word2 = word2.upper()

    if word1 == word2:
        return 1.0

    grams1 = {word1[i:i + n] for i in range(len(word1) - n + 1)}
    grams2 = {word2[i:i + n] for i in range(len(word2) - n + 1)}

    if not grams1 or not grams2:
        return 0.0

    return 2 * len(grams1 & grams2) / (len(grams1) + len(grams2))


# ==================================================
# GENERATE PRODUCT VARIATIONS (with typo cost)
# ==================================================

def _replace_cost(old: str, new: str, i: int) -> float:
    if old in VOWELS and new in VOWELS:
        cost = COST_VOWEL
    elif new in _NEIGHBOURS.get(old, ()):
        cost = COST_KEYBOARD
    else:
        cost = COST_REPLACE
    if i == 0:
        cost += PENALTY_FIRST_CHAR
    if new.isdigit():
        cost += PENALTY_DIGIT
    return cost


def _insert_cost(product: str, i: int, char: str) -> float:
    n = len(product)
    if (i > 0 and product[i - 1] == char) or (i < n and product[i] == char):
        cost = COST_DOUBLE
    elif i == n and char == "S":
        cost = COST_PLURAL_S
    else:
        cost = COST_INSERT
    if i == 0:
        cost += PENALTY_PREFIX
    if char.isdigit():
        cost += PENALTY_DIGIT
    return cost


def _delete_cost(product: str, i: int) -> float:
    doubled = (i > 0 and product[i - 1] == product[i]) or \
              (i + 1 < len(product) and product[i + 1] == product[i])
    cost = COST_UNDOUBLE if doubled else COST_DELETE
    if i == 0:
        cost += PENALTY_FIRST_CHAR
    return cost


def _candidates_with_cost(product: str) -> Dict[str, float]:
    """word -> cheapest edit cost that produces it."""
    best: Dict[str, float] = {product: COST_EXACT}

    def add(word: str, cost: float) -> None:
        if word and cost < best.get(word, float("inf")):
            best[word] = cost

    n = len(product)
    for i in range(n):                                   # delete
        add(product[:i] + product[i + 1:], _delete_cost(product, i))
    for i in range(n + 1):                               # insert
        for ch in ALPHABET:
            add(product[:i] + ch + product[i:], _insert_cost(product, i, ch))
    for i in range(n):                                   # replace
        for ch in ALPHABET:
            if ch != product[i]:
                add(product[:i] + ch + product[i + 1:], _replace_cost(product[i], ch, i))
    for i in range(n - 1):                               # adjacent swap
        if product[i] != product[i + 1]:
            add(product[:i] + product[i + 1] + product[i] + product[i + 2:],
                COST_SWAP + (PENALTY_FIRST_CHAR if i == 0 else 0.0))
    return best


@lru_cache(maxsize=1024)
def generate_variations(
    product: str,
    threshold: float = 0.80,
    ngram_size: int = 2,
    min_length: int = None,
    max_length: int = None,
    use_threshold: bool = True,
) -> Tuple[Tuple[str, float, float], ...]:
    """All variations passing the length window and n-gram threshold.

    Returns (word, ngram_score, typo_cost) sorted most-likely first:
    exact word, then by typo cost, then by n-gram score, then alphabetically.
    """
    product = product.upper().strip()
    if not product:
        return tuple()

    if min_length is None:
        min_length = max(1, len(product) - 2)
    if max_length is None:
        max_length = len(product) + 2

    out: List[Tuple[str, float, float]] = []
    for word, cost in _candidates_with_cost(product).items():
        if not min_length <= len(word) <= max_length:
            continue
        score = ngram_similarity(word, product, ngram_size)
        if score >= threshold or not use_threshold:
            out.append((word, score, cost))

    return tuple(sorted(out, key=lambda x: (x[2], -x[1], x[0])))


def select_variations(
    product: str,
    threshold: float = 0.80,
    ngram_size: int = 2,
    min_length: int = None,
    max_length: int = None,
    limit: Optional[int] = None,
    known_tokens: Optional[FrozenSet[str]] = None,
    max_cost: Optional[float] = None,
    rank_all_edits: Optional[bool] = None,
) -> List[str]:
    """The words to put in MATCH_ANY.

    - always includes the exact product word (if it passes the length window)
    - known_tokens given -> keep only variations that really occur in the data
    - drop unlikely edits (cost > max_cost, default MAX_COST; 0 = keep all)
    - then keep the `limit` most likely (default MAX_VARIATIONS; 0 = all)
    """
    all_edits = RANK_ALL_EDITS if rank_all_edits is None else rank_all_edits
    ranked = generate_variations(product, threshold, ngram_size, min_length, max_length,
                                 not all_edits)
    exact = product.upper().strip()
    cost_cap = MAX_COST if max_cost is None else max_cost
    words = [w for w, _s, c in ranked if not cost_cap or c <= cost_cap or w == exact]
    if known_tokens is not None:
        words = [w for w in words if w == exact or w in known_tokens]
    cap = MAX_VARIATIONS if limit is None else limit
    if cap and cap > 0:
        words = words[:cap]
    return words


# ==================================================
# REGEX PATTERN TO IDENTIFY SQL CHUNK
# ==================================================

SQL_PATTERN = re.compile(
    r"""
    ARRAY_COUNT\s*\(
        \s*(?P<token>\w+)\s*->\s*\(
            \s*CHAR_LENGTH\s*\(
                \s*(?P=token)\s*
            \)
            \s*BETWEEN\s+
            (?P<min_length>\d+)
            \s+AND\s+
            (?P<max_length>\d+)
            \s+AND\s+
            NGRAM_SEARCH\s*\(
                \s*(?P=token)\s*,
                \s*'(?P<product>(?:''|[^'])*)'\s*,
                \s*(?P<ngram_size>\d+)\s*
            \)
            \s*>=\s*
            (?P<threshold>\d+(?:\.\d+)?)
        \s*\)
        \s*,\s*
        SPLIT_BY_STRING\s*\(
            \s*(?P<column>\w+(?:\.\w+)*)\s*,
            \s*'\s'\s*
        \)
    \s*\)
    \s*>\s*0\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Comments and quoted literals are matched first so that text inside them is
# never rewritten; only real fuzzy chunks (the last alternative) are replaced.
PROTECTED_PATTERN = re.compile(
    r"'(?:''|\\.|[^'\\])*'"
    r'|"(?:\"\"|\\.|[^"\\])*"'
    r"|`(?:``|[^`])*`"
    r"|--[^\n]*"
    r"|/\*[\s\S]*?\*/"
    r"|(?:" + SQL_PATTERN.pattern + r")",
    re.IGNORECASE | re.VERBOSE,
)


# ==================================================
# OPTIMIZE SQL
# ==================================================

def optimize_sql(
    sql: str,
    limit: Optional[int] = None,
    known_tokens: Optional[FrozenSet[str]] = None,
) -> Tuple[str, int]:
    """Return (optimized_sql, replacement_count). Raises on unexpected errors."""
    if not sql:
        return sql, 0

    replacement_count = 0

    def replace_chunk(match: re.Match) -> str:
        nonlocal replacement_count

        product = match.group("product").replace("''", "'")
        words = select_variations(
            product=product,
            threshold=float(match.group("threshold")),
            ngram_size=int(match.group("ngram_size")),
            min_length=int(match.group("min_length")),
            max_length=int(match.group("max_length")),
            limit=limit,
            known_tokens=known_tokens,
        )
        if not words:
            return match.group(0)

        matching_words = " ".join(words).replace("'", "''")
        replacement_count += 1
        return f"({match.group('column')} MATCH_ANY '{matching_words}')"

    def process_match(match: re.Match) -> str:
        if match.group("product") is None:
            return match.group(0)
        return replace_chunk(match)

    optimized_sql = PROTECTED_PATTERN.sub(process_match, sql)
    return optimized_sql, replacement_count


def optimize_velodb_sql(sql: str) -> str:
    """Safe entry point used right before run_sql(). Never raises.

    Returns the optimized SQL, or the original SQL if nothing matched or an
    error occurred.
    """
    try:
        optimized_sql, _count = optimize_sql(sql)
        return optimized_sql or sql
    except Exception:
        return sql


# ==================================================
# MANUAL CHECK
# ==================================================

if __name__ == "__main__":
    import sys

    text = sys.stdin.read()
    out, count = optimize_sql(text)
    print(out)
    print(f"\n-- replacements: {count}", file=sys.stderr)