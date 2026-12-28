"""
How weather affects success and revenue.

The intent classifier knows only a few wordings of that, so AI Chat and the
dashboard assistant both use the rules here and agree on what a question means.
The numbers average the AI's predictions by the weather when it decided, which is
saved with each decision. Orders the weather stopped are found by the reason
saved on them instead; see reasons.py.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from app.rag import analytics
from app.rag.records import NOUN, asks_for_advice

WORDS = (
    r"(?:wh?eath?er|climate|rain(?:s|y|e|ed|fall|n?ing|storms?)?|drizzl\w*|downpours?|storm\w*|"
    r"thunderstorms?|monsoons?|flood\w*|water[\s-]?logg\w*|cyclones?|sunny|clear (?:days?|sky|skies))"
)
# The orders themselves, not "delivery success" or "order rate".
_ORDERS = rf"{NOUN}\b(?!\s+(?:success\w*|perform\w*|rates?|impacts?|effects?|loss(?:es)?|stats|statistics|figures|numbers)\b)"
BEFORE = r"(?:(?:the|a|an|it|it's|its|is|was|were|there|there's|bad|heavy|light|clear)\s+)*"

WORDS_RE = re.compile(rf"\b{WORDS}\b", re.I)
_EFFECT_RE = re.compile(
    r"\b(?:affect\w*|effect\w*|impact\w*|influenc\w*|hurt\w*|worse|bad for|less|lower|fewer|"
    r"success\w*|perform\w*|rates?|percent\w*|compar\w*|vs|versus|difference|"
    r"stats|statistics|figures|numbers|weather report|"
    r"how (?:do|did|are|were|have) we (?:do|doing|done))\b|%", re.I
)
_MONEY_RE = re.compile(r"\b(?:revenue|money|loss(?:es)?|lose|losing|costs?|how much\b.*\blost)\b", re.I)
# The averages can't count or list orders, rank areas or people, or explain one
# decision, so these are left to whatever answers them.
_ELSEWHERE_RE = re.compile(
    r"\bhow many\b(?! percent)|\b(?:number of|how often|similar|why|who|whose|risk\w*|scores?|decisions?|decid\w*|"
    r"flagged|no[-\s]?gos?)\b"
    r"|\b(?:which|what|by|per|each|every|top|worst|best)\s+(?:\w+\s+)?(?:areas?|agents?|drivers?|customers?)\b"
    rf"|\b(?:which|what|list|show|give)\s+(?:(?:me|are|all|the|my|our)\s+)*{_ORDERS}"
    rf"|^\s*(?:(?:all|any|my|our|the|today'?s)\s+)*{_ORDERS}",
    re.I,
)
# "Can we see the rain impact?" asks for numbers, not for permission.
_CAN_SEE_RE = re.compile(r"\bcan (?:i|we) (?:see|get|have|view|know|check)\b", re.I)

_BECAUSE_RE = re.compile(
    rf"\b(?:because|due\s+to|caus\w+|\w+(?:ed|it)\s+by\s+{BEFORE}{WORDS}|(?:from|to)\s+{BEFORE}{WORDS})\b", re.I
)

KINDS = {  # the weather when the AI decided, as analytics_service sorts it
    "rain": ("rain", {"light_rain", "heavy_rain"}),
    "heavy_rain": ("heavy rain", {"heavy_rain"}),
    "light_rain": ("light rain", {"light_rain"}),
    "clear": ("clear weather", {"clear"}),
}
_CLEAR_RE = re.compile(
    rf"\b(?:sunny|clear (?:weather|days?|sky|skies)|(?:no(?![-\s]?gos?\b)|not|without|non)[\s-]+(?:\w+\s+)?{WORDS})\b", re.I
)
_HEAVY_RE = re.compile(rf"\bheavy\s+{WORDS}|\b(?:storm|thunder|downpour|flood|cyclone)", re.I)
_LIGHT_RE = re.compile(rf"\blight\s+{WORDS}|\bdrizzl", re.I)


def mentioned(text: str | None) -> bool:
    return bool(text and WORDS_RE.search(text))


# ── what a question means ────────────────────────────────────────────────────

def asks_for_rule(question: str) -> bool:
    """A weather question that names a rule: "what is the rule for heavy rain?"."""
    return mentioned(question) and analytics.names_rule(question)


def asks_for_numbers(question: str, filters: dict) -> bool:
    """Asks how weather affects success or revenue, which the AI's predictions answer."""
    from app.rag import reasons

    question = _CAN_SEE_RE.sub("show", question)
    money = _MONEY_RE.search(question)
    return bool(
        mentioned(question)
        and (money or _EFFECT_RE.search(question))
        and (money or not (analytics.mentions_failure(question) and _BECAUSE_RE.search(question)))
        and not filters.get("order_number")
        and not analytics.asks_what_to_do(question)
        and not _ELSEWHERE_RE.search(question)
        and not asks_for_advice(question)
        and not analytics.is_policy_question(question)
        and not set(reasons.named(question)) - {"weather"}  # "rain or traffic?" compares saved reasons
    )


def kind(question: str) -> str | None:
    """Which of KINDS a question names, if any."""
    if not mentioned(question):
        return None
    found = (("clear", _CLEAR_RE), ("heavy_rain", _HEAVY_RE), ("light_rain", _LIGHT_RE))
    return next((name for name, rx in found if rx.search(question)), "rain")


# ── the AI's predictions by weather ──────────────────────────────────────────

def impact(filters: dict, user) -> dict:
    """The weather numbers for what the question names, within what the asker
    may see. A few days hold too few decisions to compare, so the period is the
    last 7 days, or the last 30 if the dates asked about go further back."""
    from app.rag.retrievers import area_scope
    from app.services.analytics_service import get_weather_impact

    start = filters.get("date_from")
    older = start is not None and date.fromisoformat(start) < date.today() - timedelta(days=7)
    undated = {k: v for k, v in filters.items() if k not in ("date_from", "date_to")}
    return {
        **get_weather_impact(
            "month" if older else "week",
            area=area_scope(user) or filters.get("area"),
            agent_ids=filters.get("agent_ids"),
        ),
        "scope": analytics.scope_text(undated, user).strip() or "in all areas",
    }


def answer(filters: dict, user) -> tuple[str, list[dict]]:
    from app.services.gemini_service import weather_reply

    data = impact(filters, user)
    decisions = sum(day["order_count"] for day in data["daily_correlation"])
    citation = "sql:decisions"
    return (
        f"{weather_reply(data)} [{citation}]",
        [{"citation": citation, "description": f"Live database — {decisions} AI decisions {data['scope']}"}],
    )
