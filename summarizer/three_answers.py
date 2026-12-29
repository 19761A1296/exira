# summarizer/three_answers.py
"""
The sign-up of a company without shipments and without a website: three short answers instead.

The profile says what the user answered, in the user's words, and that no shipments are known yet. So the steps
after it ask about the products, and not about "my buyers", which would find nothing. No AI and no database.

    QUESTIONS                                   -> what the page asks
    checked(company, products, role, countries) -> the answers to use. ValueError (for the user) when one is missing
    card(answers)                               -> the profile, in the form of user_summary.EMPTY_CARD
"""

from summarizer.user_summary import EMPTY_CARD

QUESTIONS = {
    "products": "What do you sell or buy?",
    "role": "Are you a seller, a buyer or both?",
    "countries": "Which countries do you sell to or buy from, or want to? Leave it empty if you don't know yet.",
}
ROLES = ("Seller", "Buyer", "Both")
NO_SHIPMENTS = "As far as we know, this company has no shipments in our shipment records yet."
MAX_LETTERS = 300           # of one answer
MAX_NAME = 200              # of the company


def checked(company, products, role, countries=""):
    company, products, countries = (" ".join(str(text or "").split()).strip(" .") for text in (company, products, countries))
    if not company:
        raise ValueError("Please write your company name.")
    if len(company) > MAX_NAME:
        raise ValueError(f"Please write a shorter company name, with {MAX_NAME} characters at most.")
    if len(products) < 2:
        raise ValueError("Please say what you sell or buy.")
    if role not in ROLES:
        raise ValueError("Please say if you are a seller, a buyer or both.")
    if max(len(products), len(countries)) > MAX_LETTERS:
        raise ValueError(f"Please write shorter answers, with {MAX_LETTERS} characters at most.")
    return {"company": company, "products": products, "sells": role != "Buyer", "buys": role != "Seller", "countries": countries}


def card(answers):
    verbs = " and ".join(verb for verb, holds in (("sells", answers["sells"]), ("buys", answers["buys"])) if holds)
    named = f"Countries that the user named for it: {answers['countries']}." if answers["countries"] else ""
    said = " ".join(filter(None, [f"The user says about {answers['company']}: it {verbs} {answers['products']}.", named, NO_SHIPMENTS]))

    def topic(words):
        return {"summary": words, "details": []}

    return {**EMPTY_CARD, "company_name": answers["company"], "profile": {"summary": said}, "topics": {
        **{name: topic("") for name in EMPTY_CARD["topics"]},
        "trade_role": topic(f"The company {verbs}."),
        "exports": topic(f"Sells {answers['products']}." if answers["sells"] else ""),
        "imports": topic(f"Buys {answers['products']}." if answers["buys"] else ""),
        "markets": topic(named)}}
