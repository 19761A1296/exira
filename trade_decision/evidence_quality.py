"""Result-level safeguards shared by shipment and country trade executors."""
from decimal import Decimal
import math
from typing import Any

def _number(value: Any):
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None

def correct_insufficient_history(rows):
    """Never relabel other metrics or infer stability. SQL provides window threshold."""
    corrected = []
    for row in rows:
        item = dict(row)
        keys = {str(k).lower(): k for k in item}
        periods = _number(item.get(keys.get("periods")))
        minimum = _number(item.get(keys.get("minimum_periods")))
        if minimum is None:
            window = _number(item.get(keys.get("resolved_period_count")))
            minimum = max(3, math.ceil(window / 2)) if window is not None else 3
        absent_fit = any(k in keys and item[keys[k]] is None for k in ("slope", "r2"))
        if periods is not None and (periods < max(3, minimum) or absent_fit):
            for k in ("trend_classification", "demand_classification", "trend_class", "demand_class", "trend_direction"):
                if k in keys:
                    item[keys[k]] = "INSUFFICIENT HISTORY"
        corrected.append(item)
    return corrected

def verified_destination_footprint(rows):
    """Use full rows, not Prompt C's limited preview. A count is required."""
    if not rows:
        return None
    countries = set()
    expected = set()
    for row in rows:
        lower = {str(k).lower(): v for k, v in row.items()}
        if "company_destination_country" not in lower or "destination_count" not in lower:
            return None
        country = str(lower["company_destination_country"] or "").strip()
        count = _number(lower["destination_count"])
        if not country or country.lower() in {"null", "unknown", "n/a", "none"} or count is None or count < 1 or not count.is_integer():
            return None
        countries.add(country.upper())
        expected.add(int(count))
    if expected != {len(countries)}:
        return None
    return sorted(countries)

# Structured cross-executor evidence. Treat database rows, not generated narrative,
# as authoritative. A ranked HS category is not necessarily a single SKU.
import re

_ID_REF = re.compile(r"\b(?:sq|q)\d+\b", re.I)
_PRODUCT_REF = re.compile(
    r"\b(?:the |that |this |same |selected |identified |primary |top |leading |most significant |my |our )"
    r"(?:export |import |exported |imported )?product(?: category| line)?\b|"
    r"\bproduct (?:identified|selected|returned|found)\b", re.I)
_DISCOVERY = re.compile(
    r"\b(?:primary|top|leading|most significant|highest.value|main|most.exported|most.imported)\b"
    r".{0,95}\b(?:product|hs code|hs category)\b|"
    r"\b(?:product|hs code|hs category)\b.{0,95}\b(?:highest|most|largest)\b", re.I)
_FOOTPRINT = re.compile(r"\b(?:current(?:ly)?|existing|complete|verified|all)\b.{0,100}\b(?:export|destination|market|countries)\w*\b|\bdestination countries\b", re.I)
_NEW_MARKET = re.compile(r"\b(?:recommend|suggest|consider|opportunit\w*)\b.{0,180}\b(?:new|not currently|does not|unserved|not yet|not already)\b|\bnew export market", re.I)

def product_discovery(question):
    return bool(_DISCOVERY.search(question or "") and not _ID_REF.search(question or "")
                and not re.search(r"\b(?:seasonal|seasonality|trend|demand|growth|destinations?|buyers?|suppliers?|markets?)\b", question or "", re.I))

def product_reference(question):
    return bool(_PRODUCT_REF.search(question or ""))

def referenced_ids(question):
    return list(dict.fromkeys(x.lower() for x in _ID_REF.findall(question or "")))

def new_market_intent(question):
    return bool(_NEW_MARKET.search(question or ""))

def destination_intent(question):
    return bool(_FOOTPRINT.search(question or ""))

def prepare_dependencies(subqueries):
    """Repair reference edges even when an older decider omitted depends_on.
    Only one unambiguous discovery source can fill an implicit product reference."""
    prior = {}
    sources = []
    for sq in subqueries:
        key = sq["subquery_id"]
        query = sq.get("query", "")
        refs = referenced_ids(query)
        deps = list(dict.fromkeys(list(sq.get("depends_on") or []) + refs))
        if (product_reference(query) or any(r in sources for r in refs)) and not product_discovery(query):
            candidates = [r for r in deps if r in sources]
            if not candidates and len(sources) == 1:
                candidates = sources[:]
            if len(candidates) == 1:
                sq["product_from"] = candidates[0]
                deps = list(dict.fromkeys(deps + candidates))
            elif sources and (candidates or len(sources)>1):
                sq["product_dependency_unresolved"] = True
        sq["depends_on"] = deps
        if product_discovery(query) and sq.get("execution_route") == "TEXT2SQL":
            sources.append(key)
        if sq.get("execution_route") == "THINKING" and new_market_intent(query):
            # Demand + observed company footprint must be required evidence.
            footprint = [k for k,v in prior.items() if v.get("execution_route") == "TEXT2SQL"
                         and destination_intent(v.get("query","")) and not product_discovery(v.get("query",""))]
            demand = [k for k,v in prior.items() if v.get("execution_route") == "COMTRADE"
                      and re.search(r"\b(?:demand|imports?)\b", v.get("query",""), re.I)]
            sq["depends_on"] = list(dict.fromkeys(deps + footprint + demand))
        prior[key] = sq
    return subqueries

def _valid_hs(value):
    value = str(value or "").strip()
    return value if re.fullmatch(r"(?:\d{2}|\d{4}|\d{6,16})", value) else None

def selected_product(rows):
    if len(rows or []) != 1 or not isinstance(rows[0], dict):
        return None
    row = {str(k).lower():v for k,v in rows[0].items()}
    hs = _valid_hs(row.get("hs_code") or row.get("selected_hs_code"))
    value = _number(row.get("total_value_usd"))
    count = _number(row.get("shipment_count"))
    if not hs or count is None or count < 1 or not count.is_integer() or value is None:
        return None
    return {"shipment_hs_code": hs, "comtrade_hs_code": hs[:6],
            "representative_description": str(row.get("representative_description") or row.get("product_description_norm") or "").strip(),
            "total_value_usd": value, "shipment_count": int(count)}

def result_product(result):
    if not result.get("ok"):
        return None
    data = result.get("data") or {}
    return data.get("selected_product") or selected_product(data.get("rows") or [])

def bind_product(task, product):
    """Always retain full shipment scope; Comtrade sees the corresponding 2/4/6 digit code."""
    hs = _valid_hs(product.get("shipment_hs_code"))
    if not hs:
        raise ValueError("No verified product HS code")
    original = str(task.get("resolved_query") or task.get("query") or task.get("text") or "")
    # Remove only explicit product-reference phrases. The explicit scope sentence
    # makes any remaining natural-language reference unambiguous.
    def rewrite(code):
        q = re.sub(r"\b(?:the )?(?:primary export |primary import |top export |top import )?product(?: category)?\s*\(?\s*(?:identified|selected|returned|found)\s+(?:in|by|from)\s+(?:sq|q)\d+\)?", f"goods under HS code {code}", original, flags=re.I)
        q = re.sub(r"\s*\(\s*(?:identified|selected|returned|found)\s+(?:in|by|from)\s+(?:sq|q)\d+\s*\)", "", q, flags=re.I)
        q = re.sub(r"\b(?:the same|the selected|the identified|this|that|my|our) product(?: category)?\b", f"goods under HS code {code}", q, flags=re.I)
        return q.rstrip() + f" Use only HS code {code} for the product being analyzed; do not use profile products or all merchandise."
    shipment_query = rewrite(hs)
    code = hs[:6] if task.get("trade_executor") == "COMTRADE" else hs
    task.update(query=rewrite(code), text=rewrite(code), resolved_query=rewrite(code),
                shipment_query=shipment_query, bound_product=dict(product),
                hs_scope={"products": [], "hs_only": [hs]})
    return task

# A conservative SQL scope check. Tokenize literals/comments first, inspect each
# SELECT that reads a physical fact table, and require an exact unconditional
# conjunct on that table's HS column. Reject unsupported Boolean shapes rather
# than letting a false proof admit unscoped data. No new dependency.
_SQL_TOKEN = re.compile(r"/\*[\s\S]*?\*/|--[^\n]*|#[^\n]*|'(?:''|\\.|[^'])*'|`[^`]*`|\"(?:\"\"|[^\"])*\"|[A-Za-z_][A-Za-z_0-9$]*|\d+|<>|!=|<=|>=|[^\s]")
def _tokens(sql):
    return [t.lower() if not t.startswith("'") else t for t in _SQL_TOKEN.findall(sql or "")
            if not t.startswith(("/*","--","#"))]

def _strip_parens(tokens):
    while len(tokens) >= 2 and tokens[0] == "(" and tokens[-1] == ")":
        depth = 0
        for i,t in enumerate(tokens):
            depth += (t=="(")-(t==")")
            if depth == 0:
                break
        if i != len(tokens)-1:
            break
        tokens = tokens[1:-1]
    return tokens

def _conjuncts(tokens):
    tokens = _strip_parens(tokens)
    depth = 0; start = 0; parts = []
    between = False
    for i,t in enumerate(tokens):
        if t=="(": depth += 1
        elif t==")": depth -= 1
        elif depth == 0:
            if t in ("or","xor"): return []
            if t=="between": between=True
            elif t=="and":
                if between: between=False
                else: parts.append(tokens[start:i]); start=i+1
    if not parts: return [tokens]
    parts.append(tokens[start:])
    return [p for item in parts for p in _conjuncts(item)]

def sql_structure_error(sql):
    """Cheap preflight for obviously incomplete or multi-statement SQL.

    This is not a dialect parser; VeloDB still validates SQL syntax. Check common
    truncation shapes before passing an incomplete model response to the DB.
    Quoted literals and comments are tokenized, so their parentheses and
    semicolons do not count as SQL structure.
    """
    if any(t.startswith("/*!") for t in _SQL_TOKEN.findall(sql or "")):
        return "executable SQL comments are not supported"
    toks = _tokens(sql)
    if toks and toks[-1] == ";":
        toks = toks[:-1]
    if not toks:
        return "empty SQL"
    if ";" in toks:
        return "multiple statements or an unexpected statement terminator"
    if toks[0] not in {"select", "with"}:
        return "expected a SELECT or WITH ... SELECT statement"
    depth = 0
    outer_select = False
    for t in toks:
        if t in {"'", '"', "`"}:
            return "unterminated quoted literal or identifier"
        if t == "(":
            depth += 1
        elif t == ")":
            depth -= 1
            if depth < 0:
                return "unmatched closing parenthesis"
        elif t == "select" and depth == 0:
            outer_select = True
    if depth:
        return "unclosed parenthesis (SQL may be truncated)"
    if not outer_select:
        return "WITH clause has no final SELECT (SQL may be truncated)"
    if toks[-1] in {
        "select", "from", "where", "and", "or", "xor", "as", "on", "join",
        "group", "order", "by", "having", "limit", "union", "intersect",
        "except", "all", "distinct", "when", "then", "else", "between",
        "in", "not", ",", ".", "=", "<", ">", "<=", ">=", "<>", "!=", "+", "-", "/",
    }:
        return "dangling SQL token at end: " + toks[-1]
    return ""


def sql_hs_scope_error(sql, codes, *, comtrade=True):
    """Return a diagnostic when exact HS restriction cannot be proven.

    UNION/UNION ALL in Comtrade is allowed. Every physical fact-table read,
    including those in CTEs, subqueries and each set-operation branch, must
    retain a locally scoped, unconditional exact predicate. CTE-only branches
    (including count sentinels) need not repeat the fact-table predicate.
    Unsupported query shapes fail closed. This proves HS scope only, not all
    SQL semantics, source-count logic or data availability.
    """
    expected = {str(code) for code in (codes or []) if code is not None}
    if not expected:
        return "no expected HS codes"
    structure = sql_structure_error(sql)
    if structure:
        return structure
    toks = _tokens(sql)
    if toks[-1] == ";":
        toks = toks[:-1]
    # Avoid expanding the shipment validation policy in this Comtrade fix.
    # INTERSECT/EXCEPT remain conservative because subtractive set operations
    # require additional semantic analysis.
    if any(t in {"intersect", "except"} for t in toks):
        return "INTERSECT/EXCEPT scope proof is not supported; use scoped CTEs"
    if not comtrade and "union" in toks:
        return "shipment UNION scope proof is not supported"
    for i, token in enumerate(toks):
        if token == "union":
            j = i + 1
            if j < len(toks) and toks[j] in {"all", "distinct"}:
                j += 1
            if j >= len(toks) or toks[j] not in {"select", "("}:
                return "unsupported UNION operand; use a SELECT or parenthesized SELECT"
    depths = []
    depth = 0
    for t in toks:
        depths.append(depth)
        depth += (t == "(") - (t == ")")
    table_names = {"comtrade_yearly", "comtrade_monthly"} if comtrade else {"imports_exports"}
    column = "cmd_code" if comtrade else "hs_code"
    # Locate reads independently of UNION and independent of alias reuse in
    # other SELECTs. Each local WHERE ends before the next UNION branch or
    # before leaving its enclosing query block.
    reads = []
    for i, t in enumerate(toks):
        if i == 0 or t.strip('`"') not in table_names:
            continue
        # Parenthesized table factors without their own SELECT are not
        # provable with this local-WHERE checker. Don't silently miss the read.
        previous = i - 1
        while previous >= 0 and toks[previous] == "(":
            previous -= 1
        if previous < 0 or toks[previous] not in ("from", "join", ".", ","):
            continue
        if t.startswith('"'):
            return "double-quoted fact-table identifiers are not supported; use bare/backtick identifiers"
        d = depths[i]
        select = next((k for k in range(i-1, -1, -1)
                       if depths[k] == d and toks[k] == "select"), None)
        if select is None:
            return "cannot identify SELECT for fact-table read " + t
        reads.append((i, select))
    if not reads:
        return "no recognized fact-table read"
    seen_codes = set()
    reserved = {
        "where", "join", "left", "right", "inner", "outer", "cross", "on",
        "group", "order", "having", "limit", "union", "intersect", "except",
        "qualify", "window", ")", ",", ";",
    }
    for i, select in reads:
        t = toks[i]
        d = depths[i]
        j = i + 1
        if j < len(toks) and toks[j] == "as":
            j += 1
        alias = (toks[j].strip("`") if j < len(toks) and toks[j] not in reserved
                 and re.fullmatch(r"[a-z_][a-z_0-9$]*", toks[j].strip("`"))
                 else t.strip("`"))
        label = t + " AS " + alias
        end = next((k for k in range(i+1, len(toks))
                    if depths[k] < d or (depths[k] == d and toks[k] in (
                        ")", "union", "intersect", "except"))), len(toks))
        w = next((k for k in range(i+1, end)
                  if depths[k] == d and toks[k] == "where"), None)
        if w is None:
            return label + " has no WHERE in its own SELECT/UNION branch"
        stop = next((k for k in range(w+1, end)
                     if depths[k] == d and toks[k] in (
                         "group", "order", "having", "limit", "qualify", "window", ";")), end)
        local_codes = None
        # An unqualified HS column cannot prove scope independently for
        # multiple physical fact reads within the same SELECT.
        allow_unqualified = sum(s == select for _, s in reads) == 1
        for part in _conjuncts(toks[w+1:stop]):
            p = [v.strip("`") for v in _strip_parens(part)]
            if p[:3] == [alias, ".", column]:
                p = p[3:]
            elif allow_unqualified and p[:1] == [column]:
                p = p[1:]
            else:
                continue
            values = None
            if len(p) == 2 and p[0] == "=" and p[1].startswith("'"):
                values = {p[1].strip("'")}
            elif (not comtrade and len(p) == 2 and p[0] == "like"
                  and p[1].startswith("'") and p[1].endswith("%'")):
                values = {p[1].strip("'").removesuffix("%")}
            elif (not comtrade and len(p) == 7 and p[:3] == ["like", "concat", "("]
                  and p[4:] == [",", "'%'", ")"] and p[3].startswith("'")):
                values = {p[3].strip("'")}
            elif len(p) >= 4 and p[:2] == ["in", "("] and p[-1] == ")":
                vals = p[2:-1]
                if len(vals) % 2 == 1 and all(
                    v.startswith("'") and v.endswith("'") if n % 2 == 0 else v == ","
                    for n, v in enumerate(vals)
                ):
                    values = {v.strip("'") for v in vals[::2]}
            if not values or not values <= expected:
                return label + " has an unsupported or out-of-scope " + column + " predicate"
            # Two exact predicates joined with AND restrict to their intersection,
            # not the sum of both code lists.
            local_codes = values if local_codes is None else local_codes & values
            if not local_codes:
                return label + " has contradictory exact HS predicates"
        if not local_codes:
            return label + " lacks a provable unconditional exact " + column + " predicate"
        if comtrade:
            # Check hierarchy length against this particular fact read. Do not
            # allow a contradictory chapter filter to manufacture NO_DATA.
            where_text = " ".join(toks[w+1:stop])
            lengths = re.findall(
                r'(?:char_length|length) \( (?:([\w`"]+) \. )?[`"]?cmd_code[`"]? \) = (\d+)',
                where_text,
            )
            for qualifier, length in lengths:
                if qualifier and qualifier.strip('`"') != alias:
                    continue
                if not qualifier and not allow_unqualified:
                    return label + " has an ambiguous unqualified HS length predicate"
                if {int(length)} != {len(code) for code in local_codes}:
                    return label + " has a contradictory HS hierarchy length"
        seen_codes |= local_codes
    if seen_codes != expected:
        return "exact HS scope incomplete; missing requested code(s): " + ", ".join(sorted(expected - seen_codes))
    return ""


def verify_sql_hs(sql, codes, *, comtrade=True):
    """Boolean compatibility wrapper for existing callers, including Mini Connector."""
    return not sql_hs_scope_error(sql, codes, comtrade=comtrade)


def contract_hs_codes(query):
    """Only product-contract lines, not entity codes or dates."""
    query = query or ""
    if "SYSTEM_RESOLVED_PRODUCT_FILTER_CONTRACT" in query:
        block = query.split("SYSTEM_RESOLVED_PRODUCT_FILTER_CONTRACT",1)[1].split("SYSTEM_RESOLVED_",1)[0]
        codes=[]
        for line in block.splitlines():
            if line.startswith("Product:") or line.startswith("HS-only scope"):
                codes.extend(re.findall(r"\b\d{2,16}\b", line.rsplit("HS ",1)[-1] if "HS " in line else ""))
        if codes: return list(dict.fromkeys(c[:6] for c in codes if _valid_hs(c)))
    # Explicit national HS codes should be converted to the corresponding HS6,
    # never chopped at an arbitrary 10-digit parser limit.
    plain=query.split("\n\nSYSTEM_RESOLVED_",1)[0]
    codes=[]
    for match in re.finditer(r"\b(?:HS|HTS|chapters?|headings?|subheadings?|commodity\s*codes?)(?:\s*codes?)?\s*[:#]?\s*(\d{2,16}(?:\s*(?:,|/|and|or|&)\s*\d{2,16})*)", plain,re.I):
        codes.extend(re.findall(r"\d{2,16}",match.group(1)))
    return list(dict.fromkeys(c[:6] for c in codes if _valid_hs(c)))

def seasonality_status(rows):
    """Requires SQL to return pre-eligibility counts; never infer from empty results."""
    if not rows: return "UNKNOWN"
    counts=[_number({str(k).lower():v for k,v in r.items()}.get("scope_record_count")) for r in rows]
    if any(c is None for c in counts): return "UNKNOWN"
    if all(c==0 for c in counts): return "NO_DATA"
    observed=[{str(k).lower():v for k,v in r.items()} for r in rows]
    eligibility=[_number(r.get("eligible_month_count")) for r in observed]
    years=[_number(r.get("observed_year_count")) for r in observed]
    if any(v is not None and v<2 for v in years): return "INSUFFICIENT_HISTORY"
    if all(v is not None for v in eligibility):
        return "INSUFFICIENT_HISTORY" if min(eligibility)<8 else "HAS_DATA"
    return "UNKNOWN"

def market_candidates(dependencies, home_country=None):
    """Return a shortlist from verified country-level imports MINUS observed footprint.
    No LLM ranking or profile-derived exclusions. None means insufficient evidence."""
    market=[]; footprints=[]
    for result in (dependencies or {}).values():
        if not isinstance(result,dict) or not result.get("ok") or not result.get("bound_product"):
            continue
        data=result.get("data") or {}
        if data.get("company_destination_footprint"):
            footprints.append(result)
        elif re.search(r"\b(?:demand|import(?:s|ers?)?)\b", result.get("question",""), re.I):
            market.append(result)
    if len(market)!=1 or len(footprints)!=1:
        return None
    m,f=market[0],footprints[0]
    hs=m["bound_product"]["shipment_hs_code"]
    if f["bound_product"]["shipment_hs_code"]!=hs:
        return None
    def country_key(value):
        key=re.sub(r"[^a-z0-9]","",str(value or "").lower())
        return {
            "usa":"unitedstates","unitedstatesofamerica":"unitedstates",
            "uk":"unitedkingdom","unitedkingdomofgreatbritainandnorthernireland":"unitedkingdom",
            "republicofkorea":"southkorea","korearepublicof":"southkorea",
            "chinahongkongsar":"hongkong","hongkongchina":"hongkong","hongkongsarchina":"hongkong",
            "hongkongsar":"hongkong","russianfederation":"russia",
            "unitedrepublicoftanzania":"tanzania",
        }.get(key,key)
    excluded={country_key(c) for c in f["data"]["company_destination_footprint"]}
    if home_country:
        excluded.add(country_key(home_country))
    rows=m["data"].get("verified_market_rows") or m["data"].get("rows") or []
    if not rows: return None
    out=[]; seen=set()
    for row in rows:
        row={str(k).lower():v for k,v in row.items()}
        country=row.get("reporter_name") or row.get("buyer_country") or row.get("country") or row.get("importing_country")
        value=_number(row.get("total_value_usd",row.get("total_import_value_usd")))
        if not country or value is None or value < 0:
            return None
        key=country_key(country)
        if key in seen: return None
        seen.add(key)
        if key and key not in excluded and key not in {"world","unknown","none","na"} and value>0:
            out.append((str(country),value))
    out.sort(key=lambda pair:pair[1],reverse=True)
    return {"hs":hs, "market_hs":m["bound_product"]["comtrade_hs_code"] if m.get("executor")=="COMTRADE" else hs,
            "candidates":out[:5], "source":m.get("executor"), "existing":f["data"]["company_destination_footprint"],
            "home_country_known":bool(home_country)}

def comtrade_scope_probe(sql):
    """For an empty final result, count only a simple, single verified fact scope.
    Complex queries without a source-count sentinel are indeterminate, not NO_DATA."""
    toks = _tokens(sql)
    if any(t in {"join","union","intersect","except"} for t in toks):
        return ""
    indices = [i for i,t in enumerate(toks) if t.strip("`") in {"comtrade_yearly","comtrade_monthly"}
               and i and toks[i-1] in {"from","."}]
    if len(indices)!=1: return ""
    i=indices[0]; depth=0; depths=[]
    for token in toks:
        depths.append(depth); depth+=(token=="(")-(token==")")
    d=depths[i]
    if toks[i-1]==".":
        start=i-2
        if start<=0 or toks[start-1]!="from": return ""
    else: start=i
    end=next((k for k in range(i+1,len(toks)) if depths[k]<d or (depths[k]==d and toks[k]==")")),len(toks))
    w=next((k for k in range(i+1,end) if depths[k]==d and toks[k]=="where"),None)
    if w is None: return ""
    header=toks[start:w]
    # Source name + optional alias only.
    if len(header) not in {1,2,3,4,5}: return ""
    stop=next((k for k in range(w+1,end) if depths[k]==d and toks[k] in {"group","order","limit","having","qualify","window",";"}),end)
    pred=toks[w+1:stop]
    if not pred or any(t in {"select","exists",";"} for t in pred): return ""
    return re.sub(r"\s+\.\s+", ".", "SELECT COUNT(*) AS scope_record_count FROM " + " ".join(header) + " WHERE " + " ".join(pred))
