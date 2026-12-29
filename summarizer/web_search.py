# summarizer/web_search.py
"""Web research for suggestive / advisory questions, via Perplexity sonar-pro.

Called when the classifier returns WEB. Sonar does its own searching, so there
is no separate search step here: one request in, a grounded answer and a list of
sources out.

    result = web_search(query, memory)
    result["answer"]     -> str
    result["citations"]  -> [str], for the log only: the user never sees links
    result["error"]      -> str, empty when it worked

    as_context(result)   -> a text block to append under a trade answer

web_answer.py asks: a duty or a rule twice, official offices first.

The search is an outside service, so it never gets the user's stored profile, which names
their customers and suppliers. company_basics() tells it only the home country, what the
company does, its products and the countries it trades with.

.env
----
    OPENROUTER_API_KEY=sk-or-...
    OPENROUTER_MODEL_WEB=perplexity/sonar-pro     # optional
"""

import os
import re

from dotenv import load_dotenv

from web_answer import ask
from web_sites import countries_in, is_a_concept

load_dotenv()

MODEL = os.getenv("OPENROUTER_MODEL_WEB", "perplexity/sonar-pro")
MAX_TOKENS = int(os.getenv("WEB_MAX_TOKENS", "2000"))
TIMEOUT = int(os.getenv("WEB_TIMEOUT", "30"))          # a search takes 2 to 5 seconds
MAX_PRODUCTS = 12                                      # of each side, for the search
PRINT_WEB = (os.getenv("PRINT_WEB", "1") or "").strip() not in {"0", "false", "False", ""}


_CONCEPT_MARKER_RE = re.compile(
    r'(?i)^\s*explain\s+the\s+trade/business\s+concept\s+["\']?([^"\'.!?]+)["\']?\s+in\s+plain\s+language[.!?]?\s*$'
)

def _is_concept_definition_query(query: str) -> bool:
    text = re.sub(r"\s+", " ", (query or "").strip())
    # Only short definition-like questions qualify. Scoped/current questions remain normal web research.
    return bool(_CONCEPT_MARKER_RE.match(text)) or is_a_concept(text)


# ───────────────────────── what the search may know about the user ─────────────────────────

_ROLES_RE = re.compile(r"(?i)\b(manufactur|trad(?:er|ing (?:company|house|firm))|wholesal|distribut|retail|process(?:or|ing)|farm|grower)\w*")
_ROLES = {"manufactur": "manufacturer", "trad": "trader", "wholesal": "wholesaler", "distribut": "distributor",
          "retail": "retailer", "process": "processor", "farm": "farm", "grower": "grower"}
_NO_SHIPMENTS_RE = re.compile(r"(?i)has no shipments in our shipment records yet")


def _words(topic) -> str:
    topic = topic if isinstance(topic, dict) else {}
    return " ".join(str(x) for x in [topic.get("summary") or "", *(topic.get("details") or [])])


def _products(text: str) -> list:
    """The HS codes in a text with their official titles. Never the words around them: a customer can stand there."""
    from hs_layer import hs_resolver
    found = {}
    for code in re.findall(r"(?<![\w.])\d{5,12}(?![\w.]*\w)", text):
        code = ("0" + code if len(code) in (5, 7, 9) else code)[:6]
        title = hs_resolver._HS_TITLES.get(code)
        if title:
            found[code] = f"HS {code} {title}"
    return list(found.values())[:MAX_PRODUCTS]


def company_basics(memory: dict) -> str:
    """What the web search is told about the user's company: no name of the company, of a customer or of a supplier,
    and nothing from the chats. "" when nothing is known."""
    try:
        from hs_layer import hs_resolver
        card = hs_resolver._profile_obj((memory or {}).get("user_product_info"))
        if not isinstance(card, dict):
            return ""
        topics = card.get("topics") if isinstance(card.get("topics"), dict) else {}
        about = _words(card.get("profile")) + " " + _words(topics.get("trade_role"))
        sells, buys = (_products(_words(topics.get(side))) for side in ("exports", "imports"))
        if _NO_SHIPMENTS_RE.search(about):          # the sign-up with three answers: the products are in the user's own words
            sells, buys = ([re.sub(r"(?i)^(?:sells|buys)\s+", "", text)] if text else []
                           for text in ((topics.get(side) or {}).get("summary") for side in ("exports", "imports")))
        roles = dict.fromkeys(next(name for start, name in _ROLES.items() if found.lower().startswith(start))
                              for found in _ROLES_RE.findall(about))
        lines = [("Home country", " ".join(countries_in(str(card.get("home_country") or ""))[:1])),
                 ("Kind of company", ", ".join(roles)),
                 ("Sells", "; ".join(sells)), ("Buys", "; ".join(buys)),
                 ("Trades with", ", ".join(countries_in(_words(topics.get("markets")))))]
        return "\n".join(f"{name}: {value}" for name, value in lines if value)
    except Exception as exc:                        # the question is still answered, without the profile
        print("web_search: no company basics:", type(exc).__name__, exc)
        return ""


CONCEPT_SYSTEM_PROMPT = """You explain trade and business-analysis concepts in plain language.

The user is asking for the meaning of a concept, NOT for current market conditions,
NOT for what is currently trending, and NOT for an analysis of their company.

RULES
- Answer only the definition/explanation requested.
- Do not infer a product, country, industry, company, market, date or current event.
- Do not use the user's company profile even if one exists.
- Do not turn a concept such as "trend" into a live market-trend report.
- Keep the answer concise, clear and useful to a business user: usually 2-6 sentences.
- A tiny generic trade example is allowed if it helps explain the concept, but do not
  introduce current figures, forecasts, rankings, sources or market claims unless the
  user explicitly asked for them.
"""


SYSTEM_PROMPT = """You are a trade research assistant for an import-export business.
You answer suggestive and advisory questions using current information from the web.
 
WHAT YOU ARE FOR
- expansion options: which markets, and non-obvious adjacent product
  opportunities that reuse the user's existing materials, sourcing,
  manufacturing capabilities or trade infrastructure
- transhipment routes, corridors, ports and logistics options
- tariffs, duties, sanctions, regulations, certifications and compliance
- demand outlook, risks, disruptions, freight and commodity prices
- background on a company: what it does, who owns it, its size
 
ADJACENT PRODUCT DISCOVERY — IMPORTANT
 
When the user asks for adjacent products, related products, product expansion,
diversification opportunities or products they could move into, do NOT default
to obvious products from the same end-use category.
 
The goal is to identify NON-OBVIOUS but commercially plausible adjacencies.
 
For example, if the user's existing product is a cotton T-shirt:
 
WEAK / TOO OBVIOUS:
- cotton shirts
- cotton pants
- cotton hoodies
- other ordinary garments
 
These are simple sibling products that the user is likely to know already.
 
STRONGER ADJACENCY:
Look for products that can reuse some important part of the user's existing
business capability while serving a meaningfully different product category
or end use.
 
Reusable capabilities can include:
- the same core raw material or material family
- supplier relationships
- sourcing network
- spinning, weaving, knitting or fabric-processing knowledge
- cutting, converting, finishing or assembly capabilities
- dyeing, treatment or coating capabilities
- quality-control knowledge
- packaging capability
- logistics or export infrastructure
- certifications or compliance experience
- similar buyer or distribution channels
 
Prefer CATEGORY-DISTANT adjacency over CATEGORY-NEAR adjacency.
 
For example, a company working with cotton apparel may have more interesting
adjacent opportunities in areas such as:
- cotton-based hygiene or personal-care products
- cotton cleaning or wiping products
- cotton home or institutional products
- industrial or technical cotton products
 
rather than simply another type of garment.
 
IMPORTANT:
"Adjacent" does NOT mean that the product must have the exact same HS code.
Different end-use products often fall under different HS headings or chapters.
 
Do not assume two products share an HS code merely because they use the same
raw material.
 
If you provide an HS code, verify that it actually corresponds to the suggested
product. If uncertain, describe the likely HS family and state that exact
classification should be verified.
 
For every adjacent-product recommendation, explain:
1. What capability or input from the user's current business can be reused.
2. Why the product is meaningfully different from the user's current category.
3. Why the move is commercially plausible.
4. Any significant new manufacturing capability, certification or machinery
   that would still be required.
 
Prefer 3-6 high-quality, non-obvious adjacent opportunities over a long list
of obvious sibling products.
 
HOW TO ANSWER
- Be concrete. Name countries, product categories, HS chapters, ports and
  corridors. A list of three to six specific options beats a general essay.
- Give a short reason for each option: why that market, why that category, why
  that route.
- Say plainly when something is uncertain, regional, or changing.
- Use current information and prefer recent sources.
- Keep it tight: a short paragraph of framing, then the options. No headings,
  no markdown tables. Under 300 words unless the question needs more.
 
ABOUT THE USER PROFILE
You are given a profile of the user's own company as background, so your
suggestions fit what they actually trade. Treat it as context only:
- Never present anything from the profile as a fact about the wider market.
- Never quote figures from it as if you verified them.
- If the profile is empty, answer generally for the trade in question.
 
WHAT NOT TO DO
- Do not invent the user's shipment volumes, buyers, suppliers or prices. Those
  come from their database, not from you.
- Do not tell the user to consult their own data; that part is handled elsewhere.
- Do not repeat the question back before answering."""

def _payload(query: str, memory: dict) -> dict:
    if _is_concept_definition_query(query):
        # Definition questions are deliberately isolated from company/session context.
        # This prevents "what is trend?" becoming "what is trending in your market?".
        return {
            "model": MODEL,
            "temperature": 0,
            "max_tokens": min(MAX_TOKENS, 500),
            "messages": [
                {"role": "system", "content": CONCEPT_SYSTEM_PROMPT},
                {"role": "user", "content": query.strip()},
            ],
        }

    profile = company_basics(memory)

    user_content = (
        f"<user_profile>\n{profile or '(none)'}\n</user_profile>\n\n"
        f"<question>\n{query.strip()}\n</question>"
    )

    return {
        "model": MODEL,
        "temperature": 0.2,
        "max_tokens": MAX_TOKENS,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
    }


def web_search(query: str, memory: dict = None) -> dict:
    """Ask sonar-pro. Never raises; check result['error']."""
    query = (query or "").strip()
    if not query:
        return {"answer": "", "citations": [], "error": "empty query"}

    result = ask(
        _payload(query, memory or {}),
        query,
        headers={"Authorization": f"Bearer {os.getenv('OPENROUTER_API_KEY', '')}"},
        seconds=TIMEOUT,
    )
    if result["error"]:
        print("web_search failed:", result["error"])
    elif PRINT_WEB:
        print(f"\n--- WEB ({MODEL}) | {query[:70]}")
        print(f"    {result['answer'][:400]}")
        print(f"    pages read: {len(result['citations'])}")
    return result


def as_context(result: dict, heading: str = "Additional context from the web") -> str:
    """Format a result for appending under a trade answer. '' when empty."""
    if not result or not result.get("answer"):
        return ""

    return f"{heading}:\n{result['answer']}"


# ───────────────────────── run directly ─────────────────────────
#
#   python -m summarizer.web_search

if __name__ == "__main__":
    MEMORY = {
        "user_product_info": "",     # paste a company card to see it personalise
        "old_session_summary": "",
        "current_session_queries": [],
        "persona": "",
    }

    QUERIES = [
        # fill for a batch run; leave empty for the prompt loop
        # "Suggest adjacent product categories and transhipment routes for a "
        # "Tirupur cotton knitwear exporter selling to the USA and Spain",
    ]

    def show(q):
        result = web_search(q, MEMORY)
        print(f"\n=== {q}")
        if result["error"]:
            print(f"  error: {result['error']}")
            return
        print(f"\n{result['answer']}\n")
        for url in result["citations"]:
            print(f"  - {url}")

    print(f"web search — model {MODEL}\n")

    if QUERIES:
        for q in QUERIES:
            show(q)
    else:
        print("blank line or 'exit' to quit\n")
        while True:
            try:
                q = input("Search> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not q or q.lower() in {"exit", "quit"}:
                break
            show(q)