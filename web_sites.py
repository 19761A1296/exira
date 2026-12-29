# web_sites.py
"""
Which websites a web answer may come from.

Why
    The web search could read any site. Without a list it read sites that sell trade data, and the
    duty on the same goods came back as 0%, 12.5% and 20%, depending on the site it happened to read.

How it is used
    web_answer.py calls without_blocked_sites() for every search: the first 20 blocked sites are never read, and an
    answer that read one of the others is thrown away. Our own
    records and UN Comtrade are better than what these sites sell.

    kind_of(question)          "duty", "rules", "freight", "news" or "" when it is none of these
    only_the_web(question)     True: our own records have nothing to add to the answer
    asks_for_a_duty(question)  True: nothing else than what a duty is, so never a question for our records
    official_sites(question)   for a duty or a rule: the offices of the countries in the question, and
                               the world's tariff sites. [] for every other question
    countries_in(text)         the countries that a text names
    blocked(url)               the blocked site that this address belongs to, or ""

To change
    A new trade-data site goes into BLOCKED: the first 20 are never searched, the rest is found when the
    answer comes back. "gov.in" stands for every site that ends in it.
"""

import re
from typing import Any, Dict, Iterable, List
from urllib.parse import urlsplit

MAX_SITES = 20                      # the search takes no more in one question

BLOCKED = (
    "volza.com", "seair.co.in", "zauba.com", "cybex.in", "eximpedia.app", "importgenius.com", "panjiva.com",
    "trademo.com", "tradeint.com", "datamyne.com", "importyeti.com", "exportgenius.in", "infodriveindia.com",
    "tendata.com", "52wmb.com", "tradeimex.in", "eximtradedata.com", "indexbox.io", "gtaic.ai", "importkey.com",
    "eximagent.ai", "marketinsidedata.com", "abrams.wiki", "tradeatlas.com", "thetradevision.com", "shipnerd.com",
    "importdoor.com", "trade.nosis.io", "tradedata.pro", "exportersindia.com",
)

_WORLD = {
    "duty": ("macmap.org", "wto.org", "trade.gov"),
    "rules": ("trade.gov", "wto.org", "iccwbo.org", "ippc.int", "fao.org"),
}
_COUNTRIES = (                      # how a question names the country, a name that counts in capitals only, the sites of its offices
    (r"united states|(?<!south )(?<!latin )(?<!central )american?|usa|u\.s\.(?:a\.)?|(?<=the )us|(?<!\w )us(?= )", "US",
     ("usitc.gov", "cbp.gov", "ustr.gov", "federalregister.gov", "whitehouse.gov", "fda.gov", "usda.gov", "cpsc.gov", "epa.gov", "commerce.gov")),
    (r"europe(?:an(?: union)?)?|austria\w*|belgi\w+|bulgaria\w*|croatia\w*|cyprus|czech\w*|denmark|danish|estonia\w*|finland|finnish|"
     r"france|french|german\w*|greece|greek|hungar\w+|ireland|irish|ital\w+|latvia\w*|lithuania\w*|luxemb\w+|malta|netherlands|holland|dutch|"
     r"poland|polish|portug\w+|romania\w*|slovak\w*|sloveni\w+|spain|spanish|swed\w+|eu", "", ("europa.eu",)),
    (r"united kingdom|(?:great )?britain|british|england|scotland|wales|uk|u\.k\.", "", ("gov.uk",)),
    (r"india|indian", "", ("gov.in", "nic.in")),
    (r"viet\s?nam(?:ese)?", "", ("gov.vn", "wtocenter.vn")),
    (r"china|chinese", "", ("gov.cn",)),
    (r"hong kong", "", ("gov.hk",)),
    (r"taiwan\w*", "", ("gov.tw",)),
    (r"japan\w*", "", ("go.jp",)),
    (r"(?:south )?korean?", "", ("go.kr",)),
    (r"canad\w+", "", ("canada.ca", "gc.ca")),
    (r"mexic\w+", "", ("gob.mx",)),
    (r"brazil\w*", "", ("gov.br",)),
    (r"argentin\w+", "", ("gob.ar",)),
    (r"chile\w*", "", ("gob.cl", "aduana.cl")),
    (r"peru\w*", "", ("gob.pe",)),
    (r"colombia\w*", "", ("gov.co",)),
    (r"ecuador\w*", "", ("gob.ec",)),
    (r"(?:united arab )?emirates|dubai|abu dhabi|uae", "", ("gov.ae", "u.ae", "dubaicustoms.gov.ae")),
    (r"saudi(?: arabia\w*)?|ksa", "", ("gov.sa",)),
    (r"qatar\w*", "", ("gov.qa",)),
    (r"kuwait\w*", "", ("gov.kw",)),
    (r"oman\w*", "", ("gov.om",)),
    (r"bahrain\w*", "", ("gov.bh",)),
    (r"israel\w*", "", ("gov.il",)),
    (r"t[uü]rk\w+", "", ("gov.tr",)),
    (r"russian?", "", ("gov.ru", "customs.ru", "eaeunion.org")),
    (r"kazakh\w*", "", ("gov.kz", "eaeunion.org")),
    (r"ukrain\w+", "", ("gov.ua",)),
    (r"switzerland|swiss", "", ("admin.ch",)),
    (r"norw\w+", "", ("toll.no", "regjeringen.no")),
    (r"australian?", "", ("gov.au",)),
    (r"new zealand", "", ("govt.nz",)),
    (r"singapor\w+", "", ("gov.sg",)),
    (r"malaysian?", "", ("gov.my",)),
    (r"indonesian?", "", ("go.id",)),
    (r"thai(?:land)?", "", ("go.th",)),
    (r"philippin\w+|filipino", "", ("gov.ph",)),
    (r"cambodian?", "", ("gov.kh",)),
    (r"bangladesh\w*", "", ("gov.bd",)),
    (r"pakistan\w*", "", ("gov.pk",)),
    (r"sri lankan?", "", ("gov.lk",)),
    (r"nepal\w*", "", ("gov.np",)),
    (r"south african?", "", ("gov.za", "sars.gov.za")),
    (r"nigerian?", "", ("gov.ng",)),
    (r"kenyan?", "", ("go.ke",)),
    (r"tanzanian?", "", ("go.tz",)),
    (r"ugandan?", "", ("go.ug",)),
    (r"ethiopian?", "", ("gov.et",)),
    (r"ghana\w*", "", ("gov.gh",)),
    (r"ivory coast|c[oô]te d.ivoire", "", ("gouv.ci",)),
    (r"egypt\w*", "", ("gov.eg",)),
    (r"morocc\w+", "", ("gov.ma",)),
)

_KINDS = (
    ("duty", r"(?<!heavy.)dut(?:y|ies)|tariffs?|tax(?:es)?|lev(?:y|ies)|anti-?\s?dumping|countervailing|cess|excise|surcharges?|GST|VAT|MFN|"
             r"section (?:201|232|301)"),
    ("rules", r"certificat\w+|licen[cs]\w+|permits?|paper(?:s|work)|documents?|documentation|requirements?|regulat\w+|compl(?:y|iance)|"
              r"label\w*|sanction\w*|embargo\w*|bann?(?:ed|s)?|prohibit\w*|restrict\w+|quotas?|rules?|standards?|phytosanitary|FDA|HACCP|CE mark\w*|"
              r"FTAs?|trade agreements?|procedures?|how (?:do|can) (?:i|we) (?:export|import|ship|clear)|what do (?:i|we) need"),
    ("freight", r"freight|(?:container|shipping|vessel) (?:rates?|costs?|prices?|lines?|routes?)|transit times?|port congestion|"
                r"trans-?s?hipment|what does a (?:\d+\W*f(?:ee|oo)?t )?container"),
    ("news", r"news|latest developments?|disruptions?|strikes?"),
)
# These need our own records, also next to a duty: "Which of my suppliers are hit by the new tariffs?"
_OUR_RECORDS_RE = re.compile(r"\b(?:buyers?|suppliers?|sellers?|customers?|competitors?|shipments?|my (?:business|company|trade)|which of (?:my|our)|"
                             r"(?:which|what|best|new|my|our)(?: \w+)? markets?)\b", re.IGNORECASE)
_TRADE_WORDS_RE = re.compile(r"\b(?:import\w*|export\w*|ship(?:s|ped|ping)?|sourc\w+|sell\w*|expand\w*|enter|best|products?|markets?|buy(?:s|ing)?|bought|"
                             r"compan(?:y|ies)|volumes?|trends?|prices?|compare|top \d+|how much .* c[ao]me|HTS)\b", re.IGNORECASE)
# "import duty", "to export", "on my product": here the word is about the duty, not about trade that has taken place.
_NOT_TRADE_RE = re.compile(r"\b(?:import|export|customs)\s+(?=dut|tariff|tax|lev)|\b(?:to|i|we)\s+(?:import|export|ship|sell)\b|\b(?:im|ex)porting\b|"
                           r"(?<!of )\bmy products?\b", re.IGNORECASE)
_PERSONAL_RE = re.compile(r"\b(?:my|our|you|number)\b", re.IGNORECASE)         # "What is my GST number?"
_CONCEPT_RE = re.compile(r"^\W*(?:(?:by the way|btw|okay|ok|so|well|generally|in general)\W+)*(?:what (?:is|are)(?! the (?!meaning))|what's(?! the (?!meaning))|"
                         r"what does (?=.*\b(?:mean|stand for)\b)|define|explain|meaning of)", re.IGNORECASE)
_ABOUT_SOMETHING_RE = re.compile(r"\b(?:on|into|from|to|for|of|under)\s+(?!(?:trade|record|origin|lading|credit|exchange)\b)\w|\bin\s+(?!(?:the )?(?:international|global|world|foreign|trad|business|shipping|logistics|"
                                 r"general|simple|plain|export|import)\w*)\w|\d|\b(?:current|latest|today|now|my|our)\b", re.IGNORECASE)
_KINDS_RE = tuple((kind, re.compile(rf"\b(?:{words})\b", re.IGNORECASE)) for kind, words in _KINDS)
# "Tell us the duty" names no country.
_COUNTRIES_RE = tuple((re.compile(rf"\b(?:(?i:{names}){capitals and '|' + capitals})(?!\w)"), sites) for names, capitals, sites in _COUNTRIES)


def kind_of(question: str) -> str:
    return next((kind for kind, words in _KINDS_RE if words.search(question or "")), "")


def is_a_concept(question: str) -> bool:
    """"What is a tariff?", but not "What is the tariff on rice?" or "What are EU tariffs?"."""
    question = re.sub(r"\([^()]*\)", " ", question or "")           # FOB (Free On Board)
    return bool(_CONCEPT_RE.search(question)) and len(question.split()) <= 12 and not _ABOUT_SOMETHING_RE.search(question) \
        and not any(names.search(question) for names, _ in _COUNTRIES_RE)


def only_the_web(question: str) -> bool:
    """Our records can't help here: a word that has to be explained, a duty, a rule, freight, news, or no word about trade."""
    question = question or ""
    if is_a_concept(question):
        return True
    return not _OUR_RECORDS_RE.search(question) and bool(kind_of(question) or not _TRADE_WORDS_RE.search(question))


def asks_for_a_duty(question: str) -> bool:
    rest = _NOT_TRADE_RE.sub(" ", question or "")
    return kind_of(question) == "duty" and not any(words.search(rest) for words in (_OUR_RECORDS_RE, _TRADE_WORDS_RE, _PERSONAL_RE))


def countries_in(text: str) -> List[str]:
    """The countries that a text names, as it writes them. Never the words around them."""
    found = [(m.start(), m.group().upper() if len(m.group()) < 4 else m.group().title()) for names, _ in _COUNTRIES_RE for m in names.finditer(text or "")]
    return list(dict.fromkeys(name for _, name in sorted(found)))


def official_sites(question: str) -> List[str]:
    kind = kind_of(question)
    if kind not in _WORLD:
        return []
    sites = [site for names, own in _COUNTRIES_RE if names.search(question) for site in own]
    return list(dict.fromkeys([*sites[:MAX_SITES - len(_WORLD[kind])], *_WORLD[kind]]))


def blocked(url: str) -> str:
    """The blocked site that this address belongs to, or ""."""
    try:
        host = urlsplit(url if "//" in str(url) else f"//{url}").hostname or ""
    except ValueError:                  # a broken address
        return ""
    return next((site for site in BLOCKED if host == site or host.endswith("." + site)), "")


def without_blocked_sites(body: Dict[str, Any], first: Iterable[str] = ()) -> Dict[str, Any]:
    """The request of an AI that searches the web, told to leave out the blocked sites. Every other request as it is.
    first: the sites that have to be among them."""
    if not str(body.get("model", "")).startswith("perplexity/") or ("search_domain_filter" in body and not first):
        return body
    return {**body, "search_domain_filter": [f"-{site}" for site in dict.fromkeys([*first, *BLOCKED])][:MAX_SITES]}
