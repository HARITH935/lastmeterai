"""
Counts, rates and trends — answered by SQL, not by retrieval.

"How many NO-GOs last week?" can't be answered from the handful of records a
search returns. A question is matched to one of a few fixed queries built with
the ORM; no text from the question ever becomes SQL. The answer is a template
too, so the numbers are exact and cost no Gemini quota.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta

_COUNT_RE = re.compile(r"\b(how many|number of|count|total|how often)\b", re.I)
_RATE_RE = re.compile(r"\b(percent|percentage|rate|ratio|proportion|share)\b|%", re.I)
_AVG_RE = re.compile(r"\b(average|avg)\b.*\brisk\b", re.I)
_TREND_RE = re.compile(r"\b(trends?|over time|per day|by day|each day|daily)\b", re.I)
_SUPERLATIVE_RE = re.compile(r"\b(most|highest|top|fewest|lowest|least|worst|best)\b", re.I)
_FACTOR_RE = re.compile(
    r"\b(most common|main|top|biggest|usual|common)\s+(reasons?|factors?|causes?)\b", re.I
)
_GROUPS = {
    "area": re.compile(r"\b(?:which|what|by|per|each|every|top|worst|best)\s+(?:\w+\s+)?areas?\b", re.I),
    "agent": re.compile(r"\b(?:which|what|by|per|each|every|top|worst|best)\s+(?:\w+\s+)?agents?\b", re.I),
}
_DECISION_RE = re.compile(r"\b(no[-\s]?gos?|decisions?|flagged|risk|GOs?)\b", re.I)
_ORDER_RE = re.compile(r"\b(orders?|deliver(?:y|ies|ed)|packages?)\b", re.I)
_STATUS_RES = {
    "delivered": re.compile(r"\b(delivered|success(?:ful)?)\b", re.I),
    "failed": re.compile(r"\b(failed|failures?)\b", re.I),
    "postponed": re.compile(r"\bpostponed\b", re.I),
    "in_transit": re.compile(r"\bin[-\s]transit\b", re.I),
    "pending": re.compile(r"\bpending\b", re.I),
}
# "How many NO-GOs before I involve a manager?" counts nothing — it asks for a
# threshold in the SOPs. These wordings send a count-shaped question there.
_POLICY_RE = re.compile(
    r"\b(before (?:i|we|you|an?|it|the|escalat\w*|involv\w*)|until|escalat\w*|do i|should|"
    r"can (?:i|we|an?)|allowed|policy|sop|rules?|threshold|required?|needed?|mean|considered)\b",
    re.I,
)
_LOOKUP_RE = re.compile(r"\b(similar|why)\b", re.I)
_RATING_RE = re.compile(r"\b(ratings?|rated|stars?)\b", re.I)

# "Who is the best agent?", "which agents need to improve?" — a ranking with no
# measure named, so delivery success is the measure.
_PERFORMANCE_RE = re.compile(
    r"\b(?:best|worst|top|weakest|strongest|struggling|underperforming)\s+(?:\w+\s+)?"
    r"(?P<who>agents?|drivers?|performers?|areas?)\b"
    r"|\b(?:who|which (?:agents?|drivers?))\b.*\b(?:improv\w*|perform\w*|struggl\w*|(?:is|are) (?:the )?(?:best|worst))\b"
    r"|\b(?:agents?|drivers?)(?:'s?)? performance\b",
    re.I,
)

# Tolerates the usual misspellings ("coustomer", "custmer").
_CUSTOMER_RE = re.compile(r"\bc[ou]{1,2}st[aeou]?m[aeo]?rs?\b", re.I)
_FREQUENT_RE = re.compile(r"\b(?:frequent\w*|regular|repeat|loyal|most|more|top|best|highest)\b", re.I)

# "Who has less delivery?", "who completed more deliveries?" — agents, by orders
# delivered. The first group is present when the smallest is wanted.
_WHO_DELIVERS_RE = re.compile(
    r"\bwho\b.*\b(?:(less|least|fewest|fewer|lowest)|more|most|highest)\b.*\bdeliver", re.I
)

METRICS = frozenset({
    "count", "rate", "avg_risk", "factors", "performance", "payment_total", "avg_rating",
})
STATUSES = frozenset(_STATUS_RES)
GROUPS = frozenset({
    "area", "agent", "customer", "day", "time_window", "package_size", "residence_type",
    "status", "failure_reason",
})

_MAX_ROWS = 10
# Below this many finished orders each, a success rate is mostly luck.
_SMALL_SAMPLE = 10


@dataclass(frozen=True)
class Plan:
    metric: str                 # one of METRICS, "weather" or "unrecorded"
    subject: str                # decisions | orders
    status: str | None = None   # order status, when subject is orders
    group: str | None = None    # one of GROUPS
    ascending: bool = False
    weather: str | None = None  # weather it is held to: weather.CAUSE or one of weather.KINDS


def is_policy_question(query: str) -> bool:
    return bool(_POLICY_RE.search(query))


def mentions_decisions(query: str) -> bool:
    return bool(_DECISION_RE.search(query))


def counts(query: str) -> bool:
    return bool(_COUNT_RE.search(query))


def ranks(query: str) -> bool:
    return bool(_SUPERLATIVE_RE.search(query))


def named_status(query: str) -> str | None:
    return next((s for s, rx in _STATUS_RES.items() if rx.search(query)), None)


def _group(query: str) -> str | None:
    return next((g for g, rx in _GROUPS.items() if rx.search(query)), None)


def named_group(query: str) -> str | None:
    return _group(query) or ("customer" if re.search(r"\b(?:which|what|by|per|each|every)\s+customers?\b", query, re.I) else None)


def parse(query: str, filters: dict) -> Plan | None:
    """The query this question maps to, or None if it isn't a numbers question."""
    if filters.get("order_number"):
        return None

    status = named_status(query)
    performance = _PERFORMANCE_RE.search(query)
    if performance and not (status or _DECISION_RE.search(query) or _COUNT_RE.search(query)):
        by_area = (performance.group("who") or "").lower().startswith("area")
        return Plan("performance", "orders", group="area" if by_area else "agent")

    if _POLICY_RE.search(query) or _LOOKUP_RE.search(query):
        return None

    if _RATING_RE.search(query) and re.search(r"\b(average|avg|overall)\b", query, re.I):
        group = _group(query)
        return Plan("avg_rating", "orders", group=group)

    if _FACTOR_RE.search(query) and _DECISION_RE.search(query):
        return Plan("factors", "decisions")

    about_decisions = bool(_DECISION_RE.search(query)) and not status
    if _CUSTOMER_RE.search(query) and _FREQUENT_RE.search(query):
        return Plan("count", "decisions" if about_decisions else "orders", status, "customer")
    if not (about_decisions or status or _ORDER_RE.search(query)):
        return None

    who = _WHO_DELIVERS_RE.search(query)
    if who and not about_decisions and status in (None, "delivered"):
        return Plan("count", "orders", "delivered", "agent", ascending=bool(who.group(1)))

    group = _group(query)
    superlative = _SUPERLATIVE_RE.search(query)
    if group is None and _TREND_RE.search(query):
        group = "day"

    if _AVG_RE.search(query):
        metric = "avg_risk"
    elif _RATE_RE.search(query):
        metric = "rate"
    elif _COUNT_RE.search(query) or group == "day" or (group and superlative):
        metric = "count"
    else:
        return None

    subject = "decisions" if about_decisions or metric == "avg_risk" else "orders"
    if metric == "rate" and subject == "orders" and status is None:
        return None
    ascending = bool(superlative and superlative.group(1).lower() in {"fewest", "lowest", "least"})
    return Plan(metric, subject, status, group, ascending)


# ── queries ──────────────────────────────────────────────────────────────────

def in_scope(q, filters: dict, user, date_column):
    from app.models import Order
    from app.rag.retrievers import area_scope

    area = area_scope(user) or filters.get("area")
    if area:
        q = q.filter(Order.area == area)
    if "agent_ids" in filters:
        q = q.filter(Order.agent_id.in_(filters["agent_ids"]))
    if filters.get("customer"):
        q = q.filter(Order.customer_name == filters["customer"])
    return within_dates(q, filters, date_column)


def within_dates(q, filters: dict, date_column):
    if filters.get("date_from"):
        start = datetime.combine(datetime.fromisoformat(filters["date_from"]), time.min)
        q = q.filter(date_column >= start)
    if filters.get("date_to"):
        end = datetime.combine(datetime.fromisoformat(filters["date_to"]), time.min)
        q = q.filter(date_column < end + timedelta(days=1))
    return q


def _order_columns() -> tuple:
    from app.models import Order

    return (
        Order.customer_name.label("customer"), Order.time_window,
        Order.package_size, Order.residence_type,
    )


def _decision_rows(filters: dict, user) -> list:
    """Each order's latest decision within the period, so a re-run order counts
    once rather than once per run."""
    from sqlalchemy import func

    from app.extensions import db
    from app.models import Decision, Order, User

    latest = in_scope(
        db.session.query(func.max(Decision.id)).join(Order, Decision.order_id == Order.id),
        filters, user, Decision.created_at,
    ).group_by(Decision.order_id)
    return (
        db.session.query(
            Decision.decision, Decision.risk_score, Decision.shap_values,
            Decision.weather_snapshot, Decision.created_at, Order.area, User.name.label("agent"), *_order_columns(),
        )
        .join(Order, Decision.order_id == Order.id)
        .outerjoin(User, Order.agent_id == User.id)
        .filter(Decision.id.in_(latest))
        .all()
    )


def _order_rows(filters: dict, user) -> list:
    from app.extensions import db
    from app.models import Order, User

    return in_scope(
        db.session.query(
            Order.status, Order.failure_reason, Order.payment_amount, Order.rating,
            Order.created_at, Order.area, User.name.label("agent"), *_order_columns(),
        )
        .outerjoin(User, Order.agent_id == User.id),
        filters, user, Order.created_at,
    ).all()


# ── answers ──────────────────────────────────────────────────────────────────

def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def scope_text(filters: dict, user) -> str:
    from app.rag.retrievers import area_scope

    parts = []
    area = area_scope(user) or filters.get("area")
    if area:
        parts.append(f"in {area}")
    if filters.get("agent_label"):
        parts.append(f"for {filters['agent_label']}")
    if filters.get("customer"):
        parts.append(f"for customer {filters['customer']}")
    return "".join(f" {p}" for p in parts) + dates_text(filters)


def dates_text(filters: dict) -> str:
    start, end = filters.get("date_from"), filters.get("date_to")
    if not start:
        return ""
    return f" on {start}" if start == end else f" from {start} to {end}"


def _measure(plan: Plan, rows: list, is_hit) -> tuple[float, str]:
    """(sortable value, display text) for one group of rows."""
    if plan.metric == "avg_risk":
        value = sum(r.risk_score for r in rows) / len(rows)
        return value, f"{value:.0f} average risk ({_plural(len(rows), 'order')})"
    if plan.metric == "payment_total":
        value = sum(r.payment_amount for r in rows if is_hit(r))
        return value, f"₹{value:,.0f}"
    if plan.metric == "avg_rating":
        value = sum(r.rating for r in rows) / len(rows)
        return value, f"{value:.1f} of 5 stars ({_plural(len(rows), 'rating')})"
    hits = sum(1 for r in rows if is_hit(r))
    if plan.metric == "rate":
        return hits / len(rows), f"{100 * hits / len(rows):.0f}% ({hits} of {len(rows)})"
    return hits, str(hits)


def answer(plan: Plan, filters: dict, user) -> tuple[str, list[dict]]:
    from app.rag import weather

    if plan.metric == "weather":
        return weather.answer(filters, user)
    if plan.metric == "unrecorded":
        return weather.UNRECORDED, []
    scope = scope_text(filters, user)

    if plan.subject == "decisions":
        rows = _decision_rows(filters, user)
        wanted = filters.get("decision")
        if wanted is None and plan.metric in ("rate", "factors"):
            wanted = "NO-GO"
        label = f"{wanted} order" if wanted else "order"
        basis = "Counts each order once, by its latest decision in the period."
        if plan.weather in weather.KINDS:
            words, categories = weather.KINDS[plan.weather]
            rows = [r for r in rows if _weather_at(r) in categories]
            scope = f" in {words}{scope}"
            basis += " The weather is what it was when the AI decided."
        is_hit = (lambda r: r.decision.value == wanted) if wanted else (lambda r: True)
        noun = f"{_plural(len(rows), 'order')} with a decision"
    else:
        rows = _order_rows(filters, user)
        basis = "Orders are dated by when they were created."
        if plan.metric == "rate":
            # Open orders haven't had an outcome yet, so they'd dilute the rate.
            rows = [r for r in rows if r.status.value in ("delivered", "failed")]
            basis += " Only delivered and failed orders count toward a rate."
        if plan.metric == "avg_rating":
            rows = [r for r in rows if r.rating is not None]
        if plan.group == "failure_reason":
            rows = [r for r in rows if r.status.value == "failed"]
            plan = replace(plan, status="failed")
        if plan.group == "customer":
            basis += " Customers are matched by name."
        label = f"{plan.status.replace('_', ' ')} order" if plan.status else "order"
        is_hit = (lambda r: r.status.value == plan.status) if plan.status else (lambda r: True)
        noun = _plural(len(rows), "order")

    sources = [{"citation": f"sql:{plan.subject}", "description": f"Live database — {noun}{scope}"}]
    tag = f"[sql:{plan.subject}]"
    if not rows:
        return f"There are no matching records{scope}. {tag}", sources

    if plan.subject == "orders" and plan.weather:
        text = _stopped_by_weather(plan, rows, scope)
    elif plan.metric == "performance":
        text = _performance(plan, rows, scope)
    elif plan.metric == "factors":
        text = _factors(rows, is_hit, label, scope)
    elif plan.group:
        text = _grouped(plan, rows, is_hit, label, scope)
    elif plan.metric == "payment_total":
        text = f"The total value of {label}s{scope} is {_measure(plan, rows, is_hit)[1]}."
    elif plan.metric == "avg_rating":
        text = f"The average customer rating{scope} is {_measure(plan, rows, is_hit)[1]}."
    elif plan.metric == "avg_risk":
        value, _ = _measure(plan, rows, is_hit)
        text = f"The average risk score{scope} is {value:.0f} out of 100, across {_plural(len(rows), 'order')}."
    elif plan.metric == "rate":
        _, shown = _measure(plan, rows, is_hit)
        text = f"The {label.removesuffix(' order')} rate{scope} is {shown}."
    else:
        hits, _ = _measure(plan, rows, is_hit)
        text = f"{_plural(hits, label)}{scope}"
        text += "." if hits == len(rows) else f", out of {len(rows)} in total."
    return f"{text} {tag}\n\n{basis}", sources


def _grouped(plan: Plan, rows: list, is_hit, label: str, scope: str) -> str:
    groups = defaultdict(list)
    for r in rows:
        key = r.created_at.date().isoformat() if plan.group == "day" else getattr(r, plan.group)
        key = getattr(key, "value", key)  # enum columns
        missing = "unassigned" if plan.group == "agent" else "not recorded"
        groups[key or missing].append(r)
    if plan.group == "agent" and len(groups) > 1:
        groups.pop("unassigned", None)  # not someone who can be ranked
    measured = [(key, *_measure(plan, members, is_hit)) for key, members in groups.items()]

    if plan.group == "day":
        measured.sort(key=lambda m: m[0])
        shown = measured[-_MAX_ROWS:]
        note = f" (latest {_MAX_ROWS} days with records)" if len(measured) > len(shown) else ""
    else:
        measured.sort(key=lambda m: (m[1] if plan.ascending else -m[1], m[0]))
        shown = measured[:_MAX_ROWS]
        note = f" (first {_MAX_ROWS} of {len(measured)})" if len(measured) > len(shown) else ""

    what = {
        "avg_risk": "Average risk score",
        "rate": f"{label.removesuffix(' order')} rate",
        "count": f"{label}s",
        "payment_total": f"total value of {label}s",
        "avg_rating": "average customer rating",
    }[plan.metric]
    lines = "\n".join(f"- {key}: {text}" for key, _, text in shown)
    return f"{what[0].upper()}{what[1:]} by {plan.group.replace('_', ' ')}{scope}{note}:\n{lines}\n"


def _weather_at(row) -> str:
    from app.services.analytics_service import _weather_category

    return _weather_category(row.weather_snapshot)


def _stopped_by_weather(plan: Plan, rows: list, scope: str) -> str:
    """Orders whose saved reason for failing or being postponed is the weather.
    Both are always counted: asking only what failed because of rain would hide
    every order that was postponed for it instead."""
    from app.rag import weather

    statuses = ["postponed", "failed"] if plan.status == "postponed" else ["failed", "postponed"]
    stopped = {s: [r for r in rows if r.status.value == s] for s in statuses}
    because = {s: [r for r in stopped[s] if weather.is_reason(r.failure_reason)] for s in statuses}
    asked = [r for s in statuses if plan.status in (None, s) for r in because[s]]
    if plan.group and asked:
        return _grouped(plan, asked, lambda r: True, f"{plan.status or 'failed or postponed'} order",
                        f" because of bad weather{scope}")

    def share(status: str) -> str:
        hits, total = len(because[status]), len(stopped[status])
        percent = f" ({hits / total:.0%})" if total else ""
        return f"{hits} of {_plural(total, f'{status} order')}{percent}"

    return f"Bad weather, such as rain, is the saved reason for {' and '.join(map(share, statuses))}{scope}."


def _performance(plan: Plan, rows: list, scope: str) -> str:
    """Highest and lowest delivery success, naming everyone tied at each end:
    picking one of five equals would single someone out arbitrarily."""
    groups = defaultdict(list)
    for r in rows:
        name = getattr(r, plan.group)
        if name and r.status.value in ("delivered", "failed"):
            groups[name].append(r)
    if not groups:
        return f"No {plan.group} has a delivered or failed order{scope} yet, so there is nothing to compare."

    delivered = {n: sum(r.status.value == "delivered" for r in g) for n, g in groups.items()}
    by_rate = defaultdict(list)
    for name, members in groups.items():
        by_rate[delivered[name] / len(members)].append(name)

    def names_at(rate: float) -> str:
        return ", ".join(f"{n} ({delivered[n]} of {len(groups[n])})" for n in sorted(by_rate[rate]))

    high, low = max(by_rate), min(by_rate)
    lines = [f"Delivery success by {plan.group}{scope}, as delivered out of finished orders:"]
    if high == low:
        lines.append(f"- All at {high:.0%}: {names_at(high)}")
    else:
        lines.append(f"- Highest, {high:.0%}: {names_at(high)}")
        lines.append(f"- Lowest, {low:.0%}: {names_at(low)}")

    if low < 1:
        reasons = defaultdict(int)
        for name in by_rate[low]:
            for r in groups[name]:
                if r.status.value == "failed":
                    reasons[r.failure_reason or "no reason recorded"] += 1
        top = sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
        lines.append("- Why the lowest group's deliveries failed: " + ", ".join(f"{r} ({n})" for r, n in top))

    if min(len(g) for g in groups.values()) < _SMALL_SAMPLE:
        lines.append(
            f"\nSome have fewer than {_SMALL_SAMPLE} finished orders, too few to judge anyone "
            "fairly. Treat this as a starting point."
        )
    return "\n".join(lines) + "\n"


def _factors(rows: list, is_hit, label: str, scope: str) -> str:
    """How often each factor was the single biggest push toward NO-GO."""
    hits = [r for r in rows if is_hit(r)]
    tally = defaultdict(int)
    for r in hits:
        if r.shap_values:
            name, push = max(r.shap_values.items(), key=lambda kv: kv[1])
            if push > 0:
                tally[name.replace("_", " ")] += 1
    if not tally:
        return f"There are no {label}s{scope} to explain."
    ranked = sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    lines = "\n".join(f"- {name}: {n}" for name, n in ranked)
    return f"Biggest factor pushing toward NO-GO, across {_plural(len(hits), label)}{scope}:\n{lines}\n"
