"""
How weather affects delivery success and revenue.

The intent classifier knows only a few wordings of these questions. The rest
scored under its cut-off, or were taken for a plain success rate and answered
with the rain ignored. AI Chat and the dashboard assistant both use the wording
rules here, so they agree on what counts as one and on the numbers.

The numbers average the AI's own predictions, not delivery results.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from app.rag import analytics

_WEATHER_RE = re.compile(
    r"\b(?:wh?eath?er|rain\w*|drizzl\w*|storm\w*|thunderstorms?|monsoons?|flood\w*|cyclones?|"
    r"sunny|clear (?:days?|sky|skies))\b", re.I
)
_EFFECT_RE = re.compile(
    r"\b(?:affect\w*|effect\w*|impact\w*|influenc\w*|hurt\w*|worse|bad for|less|lower|fewer|"
    r"success\w*|perform\w*|rates?|percent\w*|compar\w*|vs|versus|difference|"
    r"revenue|money|loss(?:es)?|lose|losing|costs?|how much\b.*\blost|"
    r"stats|statistics|figures|numbers|weather report|"
    r"how (?:do|did|are|were|have) we (?:do|doing|done))\b|%", re.I
)
# Asks for a rule or for what to do, which the SOPs answer.
_RULE_RE = re.compile(
    r"\b(?:rules?|poli?c(?:y|ies)|sops?|procedures?|guidelines?|thresholds?|approv\w*|allow(?:ed)?|permitted)\b", re.I
)
_ACTION_RE = re.compile(r"\bwhat (?:to|(?:do|must) (?:i|we|you)) do\b|\b(?:postpon|deferr?|reassign)\w*", re.I)
# The averages can't count or list orders, rank areas or people, or explain one
# decision, so these are left to whatever answers them.
_ELSEWHERE_RE = re.compile(
    r"\bhow many\b(?! percent)|\b(?:number of|how often|similar|why|who|whose|risk\w*|scores?|decisions?|decid\w*|"
    r"flagged|no[-\s]?gos?)\b"
    r"|\b(?:which|what|by|per|each|every|top|worst|best)\s+(?:\w+\s+)?(?:areas?|agents?|drivers?|customers?)\b"
    r"|\b(?:which|what|list|show|give)\s+(?:(?:me|all|the|my|our)\s+)*(?:orders?|deliver(?:y|ies)|packages?|parcels?)\b",
    re.I,
)
# "Can we see the rain impact?" asks for numbers, not for permission.
_CAN_SEE_RE = re.compile(r"\bcan (?:i|we) (?:see|get|have|view|know|check)\b", re.I)


def asks_for_rule(question: str) -> bool:
    """A weather question that names a rule: "what is the rule for heavy rain?"."""
    return bool(_WEATHER_RE.search(question) and _RULE_RE.search(question))


def asks_for_numbers(question: str, filters: dict) -> bool:
    question = _CAN_SEE_RE.sub("show", question)
    return bool(
        _WEATHER_RE.search(question)
        and _EFFECT_RE.search(question)
        and not filters.get("order_number")
        and not _RULE_RE.search(question)
        and not _ACTION_RE.search(question)
        and not _ELSEWHERE_RE.search(question)
        and not analytics.is_policy_question(question)
    )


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
