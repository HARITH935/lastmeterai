"""
Questions that mention weather.

The rules that pick a database query know nothing of weather, and the intent
classifier knows only a few wordings, so "how many orders failed because of
rain?" counted every failed order. AI Chat and the dashboard assistant both use
the wording rules here, so they agree on what a question means.

What the database holds about weather:
- the weather, and the AI's prediction, at the time of each decision;
- the reason saved when an order failed or was postponed.
It doesn't hold what the weather was during a delivery.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date, timedelta

from app.rag import analytics
from app.rag.analytics import Plan
from app.rag.records import Lookup, asks_for_advice

_WEATHER = (
    r"(?:wh?eath?er|climate|rain(?:s|y|e|ed|fall|n?ing|storms?)?|drizzl\w*|downpours?|storm\w*|"
    r"thunderstorms?|monsoons?|flood\w*|water[\s-]?logg\w*|cyclones?|sunny|clear (?:days?|sky|skies))"
)
_NOUN = r"(?:orders?|deliver(?:y|ies)|packages?|parcels?)"
# The orders themselves, not "delivery success" or "order rate".
_ORDERS = rf"{_NOUN}\b(?!\s+(?:success\w*|perform\w*|rates?|impacts?|effects?|loss(?:es)?|stats|statistics|figures|numbers)\b)"
_BEFORE = r"(?:(?:the|a|an|it|it's|its|is|was|were|there|there's|bad|heavy|light|clear)\s+)*"

_WEATHER_RE = re.compile(rf"\b{_WEATHER}\b", re.I)
_EFFECT_RE = re.compile(
    r"\b(?:affect\w*|effect\w*|impact\w*|influenc\w*|hurt\w*|worse|bad for|less|lower|fewer|"
    r"success\w*|perform\w*|rates?|percent\w*|compar\w*|vs|versus|difference|"
    r"stats|statistics|figures|numbers|weather report|"
    r"how (?:do|did|are|were|have) we (?:do|doing|done))\b|%", re.I
)
_MONEY_RE = re.compile(r"\b(?:revenue|money|loss(?:es)?|lose|losing|costs?|how much\b.*\blost)\b", re.I)
# Asks for a rule or for what to do, which the SOPs answer.
_RULE_RE = re.compile(
    r"\b(?:rules?|poli?c(?:y|ies)|sops?|procedures?|guidelines?|thresholds?|approv\w*|allow(?:ed)?|permitted)\b", re.I
)
_ACTION_RE = re.compile(
    r"\b(?:what (?:to|(?:do|must) (?:i|we|you)) do|what happens|"
    r"how (?:do|can|to) (?:i|we|you|handle|deal)(?! do))\b"
    r"|\b(?:deferr?|reassign)\w*", re.I
)
_FUTURE_RE = re.compile(r"\b(?:will|would|going to|might)\b", re.I)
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

# How the weather is tied to what is counted: "because of rain", "failed",
# "in the rain", "rain orders".
_BECAUSE_RE = re.compile(
    rf"\b(?:because|due\s+to|caus\w+|\w+(?:ed|it)\s+by\s+{_BEFORE}{_WEATHER}|(?:from|to)\s+{_BEFORE}{_WEATHER})\b", re.I
)
_FAILED_RE = re.compile(
    r"\b(?:fail\w*|postpon\w*|cancel\w*|delay\w*|reschedul\w*|undelivered|"
    r"(?:not|never|\w+n'?t)\s+(?:(?:be|been|get|being)\s+)?delivered)\b", re.I
)
_HARMED_RE = re.compile(r"\b(?:affect\w*|impact\w*|hit|hurt|lost|lose|disrupt\w*|stopped|stuck|missed)\b", re.I)
_DURING_RE = re.compile(rf"\b(?:in|during|when|while|on|under|through)\s+{_BEFORE}{_WEATHER}\b", re.I)
_BESIDE_RE = re.compile(rf"\b{_WEATHER}[\s-]+(?:\w+\s+)?(?:{_NOUN}|no[-\s]?gos?|decisions?)\b", re.I)

CAUSE = "cause"  # held to what the weather caused, rather than to one of KINDS
KINDS = {        # to the weather when the AI decided, as analytics_service sorts it
    "rain": ("rain", {"light_rain", "heavy_rain"}),
    "heavy_rain": ("heavy rain", {"heavy_rain"}),
    "light_rain": ("light rain", {"light_rain"}),
    "clear": ("clear weather", {"clear"}),
}
_CLEAR_RE = re.compile(
    rf"\b(?:sunny|clear (?:weather|days?|sky|skies)|(?:no(?![-\s]?gos?\b)|not|without|non)[\s-]+(?:\w+\s+)?{_WEATHER})\b", re.I
)
_HEAVY_RE = re.compile(rf"\bheavy\s+{_WEATHER}|\b(?:storm|thunder|downpour|flood|cyclone)", re.I)
_LIGHT_RE = re.compile(rf"\blight\s+{_WEATHER}|\bdrizzl", re.I)

UNRECORDED = (
    "I can't tell that, because the app doesn't save what the weather was during a delivery. It does save bad "
    "weather as the reason an order failed or was postponed, so you can ask \"which orders were postponed "
    "because of rain?\""
)
OVERLOOKED = "This doesn't take the weather into account."


def mentioned(text: str | None) -> bool:
    return bool(text and _WEATHER_RE.search(text))


def is_reason(reason: str | None) -> bool:
    """Whether a saved reason is about weather. People type these freely, so they
    are matched by word: the failure-reason classifier takes wordings it has never
    seen, like "phone switched off", for weather."""
    return mentioned(reason)


def saved_reasons() -> list[str]:
    from app.extensions import db
    from app.models import Order

    return [r for (r,) in db.session.query(Order.failure_reason).distinct() if is_reason(r)]


# ── what a question means ────────────────────────────────────────────────────

def asks_for_rule(question: str) -> bool:
    """A weather question that names a rule: "what is the rule for heavy rain?"."""
    return mentioned(question) and bool(_RULE_RE.search(question))


def asks_for_numbers(question: str, filters: dict) -> bool:
    """Asks how weather affects success or revenue, which the AI's predictions answer."""
    question = _CAN_SEE_RE.sub("show", question)
    money = _MONEY_RE.search(question)
    return bool(
        mentioned(question)
        and (money or _EFFECT_RE.search(question))
        and (money or not (_FAILED_RE.search(question) and _BECAUSE_RE.search(question)))
        and not filters.get("order_number")
        and not _RULE_RE.search(question)
        and not _ACTION_RE.search(question)
        and not _ELSEWHERE_RE.search(question)
        and not asks_for_advice(question)
        and not analytics.is_policy_question(question)
    )


def _kind(question: str) -> str:
    for kind, rx in (("clear", _CLEAR_RE), ("heavy_rain", _HEAVY_RE), ("light_rain", _LIGHT_RE)):
        if rx.search(question):
            return kind
    return "rain"


def narrow(plan, question: str, filters: dict):
    """Hold a query to the weather its question names, or say that can't be done.
    A plan returned unchanged leaves the weather out; see overlooked()."""
    if filters.get("order_number") or not mentioned(question):
        return plan
    kind = _kind(question)
    during = _DURING_RE.search(question)
    caused = _BECAUSE_RE.search(question) or (
        kind != "clear" and (_FAILED_RE.search(question) or _HARMED_RE.search(question))
    )
    if plan is None:
        if caused:
            return _stopped_orders(question)
        ranks = during and analytics.ranks(question) and analytics.named_group(question)
        return Plan("unrecorded", "orders", weather=kind) if ranks else None
    if isinstance(plan, Lookup) and plan.kind != "orders":
        return plan

    if isinstance(plan, Plan) and plan.subject == "decisions":
        if (plan.metric == "factors" and not during) or (caused and not plan.group):
            return Plan("factors", "decisions", weather=CAUSE)
        return replace(plan, weather=kind) if caused or during or _BESIDE_RE.search(question) else plan

    if caused or (kind != "clear" and not during and _BESIDE_RE.search(question)):
        status = plan.status if plan.status in ("failed", "postponed") else None
        if isinstance(plan, Lookup):
            return Lookup("orders", status, weather=CAUSE)
        return Plan("count", "orders", status, plan.group, weather=CAUSE)
    if during or (isinstance(plan, Plan) and plan.metric in ("performance", "avg_rating")):
        return Plan("unrecorded", "orders", weather=kind)
    return plan


def _stopped_orders(question: str):
    """The query for a question about orders the weather stopped whose wording no
    general rule knows: "orders delayed by rain", "which area is most affected?"."""
    if (
        analytics.is_policy_question(question) or analytics.mentions_decisions(question)
        or any(rx.search(question) for rx in (_RULE_RE, _ACTION_RE, _FUTURE_RE))
        or re.search(r"\b(?:why|similar|past|previous|history)\b", question, re.I)
    ):
        return None
    status, group = analytics.named_status(question), analytics.named_group(question)
    status = status if status in ("failed", "postponed") else None
    if group:
        return Plan("count", "orders", status, group, weather=CAUSE)
    if re.search(rf"\b{_NOUN}\b", question, re.I):
        return Lookup("orders", status, weather=CAUSE)
    return Plan("count", "orders", status, weather=CAUSE) if _FAILED_RE.search(question) else None


def overlooked(plan, question: str, filters: dict) -> bool:
    """Whether the answer leaves out weather the question mentions, and must say so."""
    return (
        mentioned(question) and not filters.get("order_number")
        and plan.weather is None and getattr(plan, "metric", None) != "weather"
    )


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
