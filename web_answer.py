# web_answer.py
"""
One question to the AI that searches the web, for both web tools (summarizer/web_search.py and
trade_decision/thinking/thinking_webtool.py).

    ask(body, question, headers, seconds)  ->  {"answer", "citations", "error"}, never raises
    about(text, question)                  ->  the text, whose line about the rate names the question. For an answer
                                               with more than one part
    keep_note(text, sources)               ->  the text with the lines about the rate that stand in the sources,
                                               also when the AI that wrote the text dropped or changed them

A duty or a rule is asked twice at the same moment: once with only the sites of official offices, once
with every site that isn't blocked (web_sites.py). The official answer counts. When the other one gives
another rate, or when no office had an answer, the user reads one line about it: "About the rate: ...".
Every other question is asked once, and so is the meaning of a word ("What is a tariff?").

The user never sees links (Panav, 27 December 2026), so the answer names the office and the date in words.
"""

import datetime
import re
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from typing import Any, Dict, List, Optional

import requests

from web_sites import blocked, is_a_concept, kind_of, official_sites, without_blocked_sites

URL = "https://openrouter.ai/api/v1/chat/completions"
WAIT_FOR_THE_OFFICE = 12            # seconds. A search takes 2 to 5
WAIT_TO_COMPARE = 5                 # seconds for the other search, once the office has answered

_ALWAYS = """

TODAY IS {today}. Old rates, rules and prices are often still on the web: use what is in force today, and give the
date of everything that can change.
SOURCES IN WORDS: say in the sentence which office or publication a fact comes from, for example "according to the
US International Trade Commission (tariff schedule of July 2026)". Never on a line of its own and never as "(source: ...)".
Never write a link, a web address or a number in square brackets, and never speak of "search results" or "provided sources".
NEVER GIVE TRADE FIGURES: no import or export totals, no market shares, no lists of buyers, suppliers or shipments. The
user's system has its own records for them."""

_ENDING = """
LAST LINE: end with one line of its own, "RESULT: found", or "RESULT: not found" when the pages you read don't answer the question."""

_DUTY = """
DUTIES: name the HS code that you used. Then give, each with the date since when it applies:
1. the normal rate of the importing country for every origin,
2. a lower rate under a trade agreement for this origin, when there is one,
3. every extra duty that is in force today for this origin or these goods (anti-dumping, countervailing, safeguard, emergency or other extra
   tariffs). Leave out a duty that has ended or was taken back. When the newest page about it is more than three months old, say its date
   and that the duty may have changed since.
Only what the pages say. When they don't give a rate, say so; never guess it.
LAST LINE: end with one line of its own. "RESULT: <the total rate that an importer pays today, in percent>", for example "RESULT: 12.5%".
"RESULT: no single rate" when you answered the question but it isn't about one rate. "RESULT: not found" when the pages you read
don't answer it."""

# "RESULT: 20%" wherever it stands, "Result: 20%" only as a line of its own: "Result: the duty is ..." belongs to the answer.
_RESULT_RE = re.compile(r"[ \t]*\**\bRESULTS?\W{0,3}:[ \t*]*([^\n]*)|(?m:^)[ \t*>#-]*(?i:results?)\W{0,3}:[ \t*]*"
                        r"((?i:(?:not |nothing )?found|no single rate|free|\d[\d.]*[ \t]*%)[^\n]{0,40})(?m:$)")
_NOTHING_RE = re.compile(r"\bnot (?:found|available|given|stated)\b|\bno rate\b|\bunknown\b|\bn/?a\b|^none$", re.IGNORECASE)
_FREE_RE = re.compile(r"\W*(?:duty[- ])?(?:free|nil|zero|exempt)\b", re.IGNORECASE)
_PERCENT = r"(\d+(?:\.\d+)?)\s*(?:%|per ?cent)"
_MARK_RE = re.compile(r"\s*(?:\[\d+(?:\s*[,–-]\s*\d+)*\])+")
_ADDRESS_RE = re.compile(r"[,;]?\s*\(?(?:https?://[^\s()]+|\b(?:[\w-]+\.)+(?:com|org|net|gov|int|eu|io|go|gob)(?:\.\w\w)?\b(?:/[^\s()]*)?)\)?", re.IGNORECASE)
_SOURCE_RE = re.compile(r"\s*\((?:sources?|references?)\s*:\s*((?:[^()]|\([^()]*\))*)\)", re.IGNORECASE)
_SOURCE_LINE_RE = re.compile(r"(?m)^[ \t>*-]*(?:sources?|references?)\**\s*:\**[ \t]*(\S.*)$", re.IGNORECASE)
_NOTE = "\n\n**About the {what}:** {text} Please check it with the customs office or your customs broker before you use it."
_ABOUT_RE = re.compile(r"(?m)^(\*\*About the (?:rate|rule):\*\*) ")


def _addresses(payload: Dict[str, Any], choice: Dict[str, Any]) -> List[str]:
    """The pages that were read. They come in different places, depending on the route."""
    found = []
    for part in (payload, choice):
        for name in ("citations", "search_results"):
            found += [item if isinstance(item, str) else (item or {}).get("url") for item in part.get(name) or []]
    found += [((item or {}).get("url_citation") or {}).get("url") for item in (choice.get("message") or {}).get("annotations") or []]
    return list(dict.fromkeys(str(url).strip() for url in found if url))


def _once(body: Dict[str, Any], headers: Dict[str, str], seconds: float, again: bool = False) -> Dict[str, Any]:
    """One search. "result": what stands on its last line, "" when it is missing."""
    out = {"answer": "", "citations": [], "result": "", "error": ""}
    try:
        reply = requests.post(URL, headers=headers, json=without_blocked_sites(body), timeout=seconds)
        try:
            payload = reply.json()
        except ValueError:
            return {**out, "error": f"non-JSON response ({reply.status_code}): {reply.text[:300]}"}
        if payload.get("error"):
            return {**out, "error": str(payload["error"].get("message", "OpenRouter error"))}
        if reply.status_code >= 400:
            return {**out, "error": f"HTTP {reply.status_code}"}
        choice = (payload.get("choices") or [{}])[0]
        text = str((choice.get("message") or {}).get("content") or "").strip()
        out["citations"] = _addresses(payload, choice)
        if not text:
            return {**out, "error": f"empty reply ({choice.get('finish_reason')})"}
        wrong = list(dict.fromkeys(blocked(url) for url in out["citations"] if blocked(url)))
        if wrong and not again:         # the search takes only 20 names, so this one comes in the place of another
            print(f"[WEB] asked again, it had read {', '.join(wrong)}")
            return _once(without_blocked_sites(body, wrong), headers, seconds, again=True)
        if wrong:
            return {**out, "error": f"not used, it read {', '.join(wrong)}"}
        results = [(found[1] or found[2] or "").strip(" *.") for found in _RESULT_RE.finditer(text)]
        out["result"], text = " / ".join(dict.fromkeys(results)), _RESULT_RE.sub("", text)
        out["answer"] = _in_words(_MARK_RE.sub("", text)).strip()
        return out
    except Exception as exc:
        return {**out, "error": f"{type(exc).__name__}: {exc}"}


def _in_words(text: str) -> str:
    """"(source: US International Trade Commission, usitc.gov)" -> "(according to US International Trade Commission)": a later step
    cuts away what is marked as a source, because it is mostly a link."""
    def office(found: re.Match, words: str) -> str:
        name = _ADDRESS_RE.sub("", found[1]).strip(" ,;*")
        return words.format(name) if re.search(r"[^\W\d]{2}", name) else ""
    text = _SOURCE_RE.sub(lambda found: office(found, " (according to {})"), text)
    return _SOURCE_LINE_RE.sub(lambda found: office(found, "Based on: {}"), text)


def _rate(result: str) -> Optional[float]:
    """The total in percent. None: it is no such rate ("Rs 5 per kg", "5% to 12%"), so it can't be compared. More than one rate
    counts only when the first is the sum of the others, "25% (0% + 25%)": a surcharge can also be 10% of the duty."""
    if _FREE_RE.match(result):
        return 0.0
    if not re.match(rf"\D*{_PERCENT}", result):
        return None
    total, *parts = map(float, re.findall(_PERCENT, result))
    return total if set(parts) <= {total} or abs(total - sum(parts)) < 0.01 else None


def _found(search: Dict[str, Any]) -> bool:
    return bool(search["answer"]) and (_rate(search["result"]) is not None or not _NOTHING_RE.search(search["result"]))


def about(text: str, question: str) -> str:
    return _ABOUT_RE.sub(lambda m: f"{m[1]} “{' '.join(question.split())}” ", text)


_KEPT_RE = re.compile(r"(?mi)^\W*About the (?:rate|rule):[^\n]*$")


def keep_note(text: str, sources: List[Any]) -> str:
    notes = list(dict.fromkeys(note.strip() for source in sources for note in _KEPT_RE.findall(str(source or ""))))
    if not notes:
        return text
    return "\n\n".join([re.sub(r"\n{3,}", "\n\n", _KEPT_RE.sub("", text or "")).strip(), *notes])


def _in_time(search: Future, seconds: Optional[float]) -> Dict[str, Any]:
    try:
        return search.result(timeout=seconds)
    except TimeoutError:
        return {"answer": "", "citations": [], "result": "", "error": "too slow"}


def ask(body: Dict[str, Any], question: str, headers: Dict[str, str], seconds: float) -> Dict[str, Any]:
    kind, sites = ("", []) if is_a_concept(question) else (kind_of(question), official_sites(question))
    ending = _DUTY if kind == "duty" else _ENDING if sites else ""
    system, *rest = body["messages"]
    today = datetime.date.today()
    body = {**body, "messages": [{**system, "content": system["content"] + _ALWAYS.format(today=f"{today.day} {today:%B %Y}") + ending}, *rest]}
    if not sites:
        return _once(body, headers, seconds)

    pool = ThreadPoolExecutor(2)
    offices, everywhere = [pool.submit(_once, {**body, **more}, headers, seconds) for more in ({"search_domain_filter": sites}, {})]
    pool.shutdown(wait=False)
    official = _in_time(offices, WAIT_FOR_THE_OFFICE)
    other = _in_time(everywhere, WAIT_TO_COMPARE if _found(official) else None)
    if not _found(official) and not _found(other):
        official = _in_time(offices, None)
    for name, search in (("official sites", official), ("other sites", other)):
        print(f"[WEB] {name}: {search['error'] or search['result'] or 'no last line'} | {len(search['citations'])} pages")
    what = "rate" if kind == "duty" else "rule"
    if _found(official):
        rates = [_rate(search["result"]) for search in (official, other)] if kind == "duty" and _found(other) else [None]
        note = _NOTE.format(what=what, text=f"Other public sources give a total of {rates[1]:g}%.") if None not in rates and rates[0] != rates[1] else ""
        return {**official, "answer": official["answer"] + note}
    if _found(other):
        return {**other, "answer": other["answer"] + _NOTE.format(what=what, text="I found no official office that confirms this.")}
    return official if official["answer"] else other
