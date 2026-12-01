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

where the variations are all one-edit spellings of <PRODUCT> (delete, insert,
replace, adjacent swap) that pass the same length window and n-gram threshold.

The original SQL is never modified in place: callers keep showing / repairing the
original SQL and only pass the optimized text to the DB. If anything goes wrong,
the original SQL is returned unchanged.
"""

import re
from functools import lru_cache
from typing import List, Tuple

# ==================================================
# CONFIGURATION
# ==================================================

ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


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
# GENERATE PRODUCT VARIATIONS
# ==================================================

@lru_cache(maxsize=1024)
def generate_variations(
    product: str,
    threshold: float = 0.80,
    ngram_size: int = 2,
    min_length: int = None,
    max_length: int = None,
) -> Tuple[Tuple[str, float], ...]:
    """Return (word, score) pairs sorted by score desc, then word."""
    product = product.upper().strip()
    candidates = {product}

    # Delete one character
    for i in range(len(product)):
        candidates.add(product[:i] + product[i + 1:])

    # Insert one character
    for i in range(len(product) + 1):
        for char in ALPHABET:
            candidates.add(product[:i] + char + product[i:])

    # Replace one character
    for i in range(len(product)):
        for char in ALPHABET:
            candidates.add(product[:i] + char + product[i + 1:])

    # Swap adjacent characters
    for i in range(len(product) - 1):
        candidates.add(product[:i] + product[i + 1] + product[i] + product[i + 2:])

    # Dynamic length filter
    if min_length is None:
        min_length = max(1, len(product) - 2)
    if max_length is None:
        max_length = len(product) + 2

    matches: List[Tuple[str, float]] = []
    for word in candidates:
        if not min_length <= len(word) <= max_length:
            continue
        score = ngram_similarity(word, product, ngram_size)
        if score >= threshold:
            matches.append((word, score))

    return tuple(sorted(matches, key=lambda x: (-x[1], x[0])))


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

def optimize_sql(sql: str) -> Tuple[str, int]:
    """Return (optimized_sql, replacement_count). Raises on unexpected errors."""
    if not sql:
        return sql, 0

    replacement_count = 0

    def replace_chunk(match: re.Match) -> str:
        nonlocal replacement_count

        product = match.group("product").replace("''", "'")
        variations = generate_variations(
            product=product,
            threshold=float(match.group("threshold")),
            ngram_size=int(match.group("ngram_size")),
            min_length=int(match.group("min_length")),
            max_length=int(match.group("max_length")),
        )
        if not variations:
            return match.group(0)

        matching_words = " ".join(word for word, _score in variations).replace("'", "''")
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