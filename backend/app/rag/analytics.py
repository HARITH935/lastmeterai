"""
Counts, rates and trends — answered by SQL, not by retrieval.

"How many NO-GOs last week?" can't be answered from the handful of records a
search returns. A question is matched to one of a few fixed queries built with
the ORM; no text from the question ever becomes SQL. The answer is a template
too, so the numbers are exact and cost no Gemini quota.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone

from app.rag import dates, wording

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
_DECISION_RE = re.compile(r"\b(decisions?|risk)\b", re.I)
_ORDER_RE = re.compile(rf"\b{wording.NOUN}\b", re.I)
# "How many NO-GOs before I involve a manager?" counts nothing — it asks for a
# threshold in the SOPs. These wordings send a count-shaped question there.
_POLICY_RE = re.compile(
    r"\b(before (?:i|we|you|an?|it|the|escalat\w*|involv\w*)|until|escalat\w*|do i(?!\s+have\b(?!\s+to\b))|should|"
    r"can (?:i|we|an?)|allowed|policy|sop|rules?|threshold|required?|needed?|mean|considered)\b",
    re.I,
)
_LOOKUP_RE = re.compile(r"\b(similar|why)\b", re.I)
# Asks for a rule or for what to do, which the SOPs answer.
_RULE_RE = re.compile(
    r"\b(?:rules?|poli?c(?:y|ies)|sops?|procedures?|process|steps?|guidelines?|thresholds?|approv\w*|allow(?:ed)?|permitted)\b", re.I
)
_ACTION_RE = re.compile(
    r"\b(?:what (?:to|(?:do|must) (?:i|we|you)) do|what happens|(?:now what|what (?:now|next))|"
    r"how (?:do|can|to) (?:i|we|you|handle|deal)(?! do))\b"
    r"|\b(?:deferr?|reassign)\w*", re.I
)
# A delivery that didn't happen, however it's put: "cancelled" and "delayed"
# aren't statuses here.
_FAILURE_RE = re.compile(
    r"\b(?:fail\w*|postpon\w*|cancel\w*|delay\w*|reschedul\w*|undelivered|"
    r"(?:not|never|\w+n'?t)\s+(?:(?:be|been|get|being)\s+)?delivered)\b", re.I
)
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

# "How are my agents performing?" and "Ravi's stats" want everyone it names, not
# only the best and the worst.
_HOW_DOING_RE = re.compile(
    r"\bhow\s+(?:(?:well|good|bad|badly)\s+)?(?:is|are|am|was|were|did|do|does|has|have)\s+"
    r"(?P<whom>(?:[\w'’-]+\s+){1,6}?)(?:been\s+)?(?:perform\w*|doing|do|done)\b", re.I
)
_REPORT_RE = re.compile(r"\b(?P<whom>(?:[\w'’-]+\s+){0,3}?)(?:performance|(?:delivery\s+)?(?:stats|statistics))\b", re.I)
_AGENTS_RE = re.compile(r"\b(?:agents?|drivers?|riders?|team|staff|everyone|everybody)(?:['’]s?)?\b", re.I)
_AREAS_RE = re.compile(r"\bareas?\b", re.I)
_ME_RE = re.compile(r"\b(?:i|my|we|our)\b", re.I)

# "Were all orders delivered?" wants a yes or no. "What are all the delivered
# orders?" doesn't, and neither does "were all failed orders …", whose status
# says which orders are meant.
_NOT_YES_NO_RE = re.compile(r"\b(?:what|which|who|whose|how|why|when|where|show|list|give|find|should|if)\b", re.I)
_ALL_RE = re.compile(
    r"\b(?:were|was|are|is|have|has|had|did|do|does)(?:n['’]?t)?\s+(?:[\w'’-]+\s+){0,3}?"
    rf"(?:everything\b|(?:all|every|each)\s+(?P<which>(?:[\w'’-]+\s+){{0,5}}?){wording.NOUN}\b)", re.I
)

# What an agent earns is the value of what they delivered, as on the Earnings page.
_EARN_RE = re.compile(
    r"\b(?:earn(?:s|ed|ings?)?|income|commissions?|payouts?|(?:my|our|(?:agents?|drivers?)['’]?s?)\s+pay"
    r"|how\s+(?:much|many\s+rupees)(?:\s+money)?\s+(?:did|do|does|have|has|had|will|can|could|would|am|are|is)\s+"
    r"(?:[\w'’-]+\s+){1,3}?(?:make|made|making))\b", re.I
)
_NOT_AMOUNT_RE = re.compile(r"\b(?:why|when|how\s+(?:can|do|does|to|should|is|are))\b", re.I)
_EARNERS_RE = re.compile(r"\bwho\b|\b(?:agents?|drivers?)['’]?s?\s+(?:earnings?|income|pay)\b", re.I)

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
STATUSES = frozenset(wording.STATUSES)
GROUPS = frozenset({
    "area", "agent", "customer", "day", "time_window", "package_size", "residence_type",
    "status", "failure_reason", "decision",
})

_MAX_ROWS = 10
_SMALLEST = frozenset({"fewest", "lowest", "least"})
# Below this many finished orders each, a success rate is mostly luck.
_SMALL_SAMPLE = 10


@dataclass(frozen=True)
class Plan:
    metric: str                 # one of METRICS, "earnings", "all", "weather" or "unrecorded"
    subject: str                # decisions | orders
    status: str | None = None   # from wording.named_status, when subject is orders
    group: str | None = None    # one of GROUPS
    ascending: bool = False
    weather: str | None = None  # one of weather.KINDS: the weather when the AI decided
    reasons: tuple[str, ...] = ()  # kinds in reasons.REASONS, or reasons.UNKNOWN
    state: str | None = None    # from wording.named_state, when subject is orders
    by_deadline: bool = False   # dates in the question mean "due", not "placed"
    everyone: bool = False      # performance of each one, not only the best and worst


def quotes_reasons(plan) -> bool:
    """Whether an answer repeats failure reasons as people typed them."""
    return isinstance(plan, Plan) and plan.subject == "orders" and (
        plan.metric == "performance" or plan.group == "failure_reason" or bool(plan.reasons)
    )


def is_policy_question(query: str) -> bool:
    return bool(_POLICY_RE.search(query))


def mentions_decisions(query: str) -> bool:
    return bool(_DECISION_RE.search(query) or wording.named_decision(query) or wording.compares_decisions(query))


def mentions_failure(query: str) -> bool:
    return bool(_FAILURE_RE.search(query))


def names_rule(query: str) -> bool:
    return bool(_RULE_RE.search(query))


def asks_what_to_do(query: str) -> bool:
    return names_rule(query) or bool(_ACTION_RE.search(query))


def counts(query: str) -> bool:
    return bool(_COUNT_RE.search(query))


def ranks(query: str) -> bool:
    return bool(_SUPERLATIVE_RE.search(query))


def asks_for_rate(query: str) -> bool:
    return bool(_RATE_RE.search(query))


def _group(query: str) -> str | None:
    return next((g for g, rx in _GROUPS.items() if rx.search(query)), None)


def named_group(query: str) -> str | None:
    return _group(query) or ("customer" if re.search(r"\b(?:which|what|by|per|each|every)\s+customers?\b", query, re.I) else None)


def _performance_asked(query: str, filters: dict) -> Plan | None:
    for m in (_HOW_DOING_RE.search(query), _REPORT_RE.search(query)):
        if m is None:
            continue
        # "How is the traffic doing?" and "app performance" are about something else.
        if _AREAS_RE.search(m["whom"]):
            return Plan("performance", "orders", group="area", everyone=True)
        if filters.get("agent_ids") or _AGENTS_RE.search(m["whom"]) or _ME_RE.fullmatch(m["whom"].strip()):
            return Plan("performance", "orders", group="agent", everyone=True)
    if m := _PERFORMANCE_RE.search(query):
        by_area = (m["who"] or "").lower().startswith("area")
        return Plan("performance", "orders", group="area" if by_area else "agent")
    return None


def earnings_asked(query: str, filters: dict) -> Plan | None:
    if not _EARN_RE.search(query) or _NOT_AMOUNT_RE.search(query) or _RULE_RE.search(query):
        return None
    group = _group(query) or ("agent" if _EARNERS_RE.search(query) else "day" if _TREND_RE.search(query) else None)
    superlative = _SUPERLATIVE_RE.search(query)
    return Plan(
        "payment_total" if group else "earnings", "orders", "delivered", group,
        bool(superlative and superlative.group(1).lower() in _SMALLEST),
        state=wording.named_state(query), by_deadline=dates.by_deadline(query, filters),
    )


def asks_if_all(query: str, filters: dict) -> Plan | None:
    """The query for "were all orders delivered?", which wants a yes or no."""
    m = _ALL_RE.search(query)
    if not m or filters.get("order_number") or _NOT_YES_NO_RE.search(query):
        return None
    status = wording.named_status(query)
    if status in (None, wording.OPEN) or (m["which"] and wording.named_status(f"{m['which']} orders")):
        return None
    return Plan("all", "orders", status, state=wording.named_state(query), by_deadline=dates.by_deadline(query, filters))


def parse(query: str, filters: dict) -> Plan | None:
    """The query this question maps to, or None if it isn't a numbers question."""
    if filters.get("order_number"):
        return None

    status, state = wording.named_status(query), wording.named_state(query)
    decisions, about_orders = mentions_decisions(query), bool(_ORDER_RE.search(query))
    due = about_orders and dates.by_deadline(query, filters)
    if not (status or decisions or _COUNT_RE.search(query)) and (plan := _performance_asked(query, filters)):
        return plan

    # "Should be delivered today" is about orders; "should I deliver?" asks for a rule.
    rest = wording.TO_DELIVER_RE.sub(" ", query)
    if _POLICY_RE.search(rest) or _LOOKUP_RE.search(query):
        return None

    if _RATING_RE.search(query) and re.search(r"\b(average|avg|overall)\b", query, re.I):
        group = _group(query)
        return Plan("avg_rating", "orders", group=group)

    if _FACTOR_RE.search(query) and decisions:
        return Plan("factors", "decisions")

    # With anything only an order has, it's the orders that are counted, held to
    # the AI's decision by `filters`.
    about_decisions = decisions and not (status or state or due)
    if _CUSTOMER_RE.search(query) and _FREQUENT_RE.search(query):
        return Plan("count", "decisions" if about_decisions else "orders", status, "customer", state=state, by_deadline=due)
    if not (about_decisions or status or about_orders):
        return None

    who = _WHO_DELIVERS_RE.search(rest)
    if who and not about_decisions and status in (None, "delivered"):
        status = status or (None if state or due else "delivered")
        return Plan("count", "orders", status, "agent", bool(who.group(1)), state=state, by_deadline=due)

    group = _group(query)
    superlative = _SUPERLATIVE_RE.search(query)
    if group is None and _TREND_RE.search(query):
        group = "day"
    if group is None and wording.compares_decisions(query) and not (about_decisions and _RATE_RE.search(query)):
        group = "decision"

    if _AVG_RE.search(query):
        metric = "avg_risk"
    elif _RATE_RE.search(query):
        metric = "rate"
    elif _COUNT_RE.search(query) or group == "day" or (group and superlative):
        metric = "count"
    else:
        return None

    of_all_orders = not (status or state or due)
    subject = "decisions" if about_decisions or (metric == "avg_risk" and of_all_orders) else "orders"
    if metric == "rate" and subject == "orders" and status is None:
        return None
    ascending = bool(superlative and superlative.group(1).lower() in _SMALLEST)
    return Plan(metric, subject, status, group, ascending, state=state, by_deadline=due)


def settle(plan, filters: dict):
    """An overdue order is dated by its deadline, and "overdue today" is overdue
    now, whenever it was due."""
    if plan.state != "overdue" or not dates.given(filters):
        return plan, filters
    if dates.is_today(filters):
        return plan, dates.undated(filters)
    return replace(plan, by_deadline=True), filters


# ── queries ──────────────────────────────────────────────────────────────────

def in_scope(q, filters: dict, user, dated):
    from app.models import Order
    from app.rag.retrievers import area_scope

    area = area_scope(user) or filters.get("area")
    if area:
        q = q.filter(Order.area == area)
    if "agent_ids" in filters:
        q = q.filter(Order.agent_id.in_(filters["agent_ids"]))
    if filters.get("customer"):
        q = q.filter(Order.customer_name == filters["customer"])
    # Deadlines are shown in Indian time; the dashboard counts the rest by UTC day.
    return dates.within(q, filters, dated, dates.IST if dated is Order.deadline else timezone.utc)


def _latest_decisions(filters: dict, user):
    """Ids of each order's latest decision within the period, so a re-run order
    counts once rather than once per run."""
    from sqlalchemy import func

    from app.extensions import db
    from app.models import Decision, Order

    return in_scope(
        db.session.query(func.max(Decision.id)).join(Order, Decision.order_id == Order.id),
        filters, user, Decision.created_at,
    ).group_by(Decision.order_id)


def matching(q, plan, filters: dict, user, by_decision: bool = False):
    """A query on orders, held to everything a plan or look-up names except its
    status and reasons: a count needs the other orders to compare those with.
    The dates are when the AI decided if `by_decision`."""
    from app.extensions import db
    from app.models import Decision, Order
    from app.models.decision import DecisionType, RiskLevel
    from app.models.order import OrderStatus

    undated = dates.undated(filters)
    q = in_scope(q, undated if by_decision else filters, user, Order.deadline if plan.by_deadline else Order.created_at)
    latest = _latest_decisions(filters if by_decision else undated, user)
    q = q.outerjoin(Decision, db.and_(Decision.order_id == Order.id, Decision.id.in_(latest)))
    if filters.get("decision"):
        q = q.filter(Decision.decision == DecisionType(filters["decision"]))
    if filters.get("risk_level"):
        q = q.filter(Decision.risk_level == RiskLevel(filters["risk_level"]))

    still_open = Order.status.in_([OrderStatus(s) for s in wording.covers(wording.OPEN)])
    if plan.state == "urgent":
        q = q.filter(Order.is_urgent.is_(True))
        if not (plan.status or plan.reasons):
            q = q.filter(still_open)
    elif plan.state == "overdue":
        q = q.filter(still_open, Order.deadline < datetime.now(timezone.utc))
    elif plan.state == "unassigned":
        q = q.filter(Order.agent_id.is_(None))
    return q


def _order_columns() -> tuple:
    from app.models import Order

    return (
        Order.customer_name.label("customer"), Order.time_window,
        Order.package_size, Order.residence_type,
    )


def _decision_rows(filters: dict, user) -> list:
    from app.extensions import db
    from app.models import Decision, Order, User

    return (
        db.session.query(
            Decision.decision, Decision.risk_score, Decision.risk_level, Decision.shap_values,
            Decision.weather_snapshot, Decision.created_at.label("dated"), Order.area, User.name.label("agent"),
            *_order_columns(),
        )
        .join(Order, Decision.order_id == Order.id)
        .outerjoin(User, Order.agent_id == User.id)
        .filter(Decision.id.in_(_latest_decisions(filters, user)))
        .all()
    )


def _order_rows(plan: Plan, filters: dict, user) -> list:
    from app.extensions import db
    from app.models import Decision, Order, User

    dated = Order.deadline if plan.by_deadline else Order.created_at
    q = (
        db.session.query(
            Order.status, Order.failure_reason, Order.payment_amount, Order.rating, dated.label("dated"),
            Order.area, User.name.label("agent"), Decision.decision, Decision.risk_score, *_order_columns(),
        )
        .select_from(Order).outerjoin(User, Order.agent_id == User.id)
    )
    return matching(q, plan, filters, user).all()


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
    return "".join(f" {p}" for p in parts) + dates.in_words(filters)


def kind_of_order(plan, filters: dict, with_status: bool = True) -> str:
    """"urgent failed NO-GO order": what the orders in an answer have in common."""
    risk = filters.get("risk_level")
    words = (plan.state, plan.status if with_status else None, risk and f"{risk}-risk", filters.get("decision"), "order")
    return " ".join(w.replace("_", " ") for w in words if w)


def by_status(tally: dict[str, int]) -> str:
    """"36 pending, 25 in transit and 20 failed"."""
    *most, last = [f"{tally[s]} {s.replace('_', ' ')}" for s in wording.STATUSES if tally.get(s)]
    return f"{', '.join(most)} and {last}" if most else last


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
    from app.rag import reasons, weather

    if plan.metric == "weather":
        return weather.answer(filters, user)
    if plan.metric == "unrecorded":
        return reasons.unrecorded(plan), []
    if plan.metric == "earnings":
        return _earnings(plan, filters, user)
    if plan.everyone and plan.group == "agent" and _own_only(user):
        others = _names_others(filters, user)
        text, sources = _everyones_performance(plan, _own(filters, user), user)
        return ("You can only see your own performance.\n\n" if others else "") + text, sources
    if plan.everyone:
        return _everyones_performance(plan, filters, user)
    return _answer(plan, filters, user)


def _answer(plan: Plan, filters: dict, user) -> tuple[str, list[dict]]:
    from app.rag import reasons, weather

    scope, among = scope_text(filters, user), ""

    if plan.subject == "decisions":
        rows = _decision_rows(filters, user)
        wanted, risk = filters.get("decision"), filters.get("risk_level")
        if not (wanted or risk) and plan.metric in ("rate", "factors"):
            wanted = "NO-GO"
        named = " ".join(w for w in (risk and f"{risk}-risk", wanted) if w)
        others = "order"
        label = f"{named} {others}".strip()
        basis = "Counts each order once, by its latest decision in the period."
        if plan.weather:
            words, categories = weather.KINDS[plan.weather]
            rows = [r for r in rows if _weather_at(r) in categories]
            scope = f" in {words}{scope}"
            basis += " The weather is what it was when the AI decided."
        is_hit = lambda r: wanted in (None, r.decision.value) and risk in (None, r.risk_level.value)
        noun = f"{_plural(len(rows), 'order')} with a decision"
    else:
        if plan.group == "failure_reason":
            stopped = [plan.status] if plan.status in reasons.STOPPED else reasons.STOPPED
            # Each reason's share is shown with its count.
            plan = replace(plan, metric="count" if plan.metric == "rate" else plan.metric, status=" or ".join(stopped))
        rows = _order_rows(plan, filters, user)
        named = (plan.status or "").replace("_", " ")
        others, label = kind_of_order(plan, filters, with_status=False), kind_of_order(plan, filters)
        counted = wording.covers(plan.status) if plan.status else wording.STATUSES
        is_hit = lambda r: r.status.value in counted
        basis = "Orders are dated by when they were created."
        if plan.by_deadline:
            scope = f" due{scope}"
            basis = "Orders are dated by their deadline, in Indian time."
        if others != "order" or plan.by_deadline or plan.metric == "all":
            among = f" of {others}s"
        if filters.get("decision") or filters.get("risk_level") or plan.group == "decision":
            basis += " The AI's decision is its latest one on each order."
        if plan.metric == "rate" and plan.status in ("delivered", "failed"):
            # Open orders haven't had an outcome yet, so they'd dilute the rate.
            rows = [r for r in rows if r.status.value in ("delivered", "failed")]
            basis += " Only delivered and failed orders count toward a rate."
        if plan.metric == "avg_rating":
            rows = [r for r in rows if r.rating is not None]
        if plan.metric == "avg_risk":
            rows, among = [r for r in rows if r.risk_score is not None and is_hit(r)], f" of {label}s"
        if plan.group == "failure_reason":
            rows = [r for r in rows if is_hit(r)]
        if plan.group == "customer":
            basis += " Customers are matched by name."
        noun = _plural(len(rows), others)

    sources = [{"citation": f"sql:{plan.subject}", "description": f"Live database — {noun}{scope}"}]
    tag = f"[sql:{plan.subject}]"
    if not rows:
        none = f"There are no {f'{others}s' if among else 'matching records'}{scope}. {tag}"
        return (f"{none}\n\n{basis}" if dates.given(filters) else none), sources

    what = {
        "avg_risk": f"average risk score{among}",
        "rate": f"{named} rate{among}",
        "payment_total": f"total value of {label}s",
        "avg_rating": f"average customer rating{among}",
    }.get(plan.metric, f"{label}s")
    if plan.group == "failure_reason" and plan.metric == "count":
        text = _all_reasons(plan, rows, label, scope)
    elif plan.subject == "orders" and plan.reasons:
        text = _for_reasons(plan, rows, others, scope)
    elif plan.metric == "all":
        text = _whether_all(rows, is_hit, others, named, scope)
    elif plan.metric == "performance":
        text = _performance(plan, rows, among, scope, filters, user)
    elif plan.metric == "factors":
        text = _factors(rows, is_hit, label, scope, reasons.factors(plan.reasons))
    elif plan.group and (plan.metric != "count" or any(is_hit(r) for r in rows)):
        text = _grouped(plan, rows, is_hit, what, scope)
    elif plan.metric == "avg_risk":
        value, _ = _measure(plan, rows, is_hit)
        text = f"The {what}{scope} is {value:.0f} out of 100, across {_plural(len(rows), 'order')}."
    else:
        value, shown = _measure(plan, rows, is_hit)
        if plan.metric == "count":
            text = f"{_plural(value, label)}{scope}"
            if value != len(rows):
                text += f", out of {len(rows) if others == 'order' else _plural(len(rows), others)} in total"
        else:
            text = f"The {what}{scope} is {shown}"
        if value and plan.subject == "orders" and plan.status and len(counted) > 1 and plan.metric in ("count", "rate"):
            text += f": {by_status(Counter(r.status.value for r in rows if is_hit(r)))}"
        text += "."
    return f"{text} {tag}\n\n{basis}", sources


def _grouped(plan: Plan, rows: list, is_hit, what: str, scope: str) -> str:
    groups = defaultdict(list)
    for r in rows:
        if plan.group == "day":
            key = (dates.in_india(r.dated) if plan.by_deadline else r.dated).date().isoformat()
        else:
            key = getattr(r, plan.group)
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

    lines = "\n".join(f"- {key}: {text}" for key, _, text in shown)
    return f"{what[0].upper()}{what[1:]} by {plan.group.replace('_', ' ')}{scope}{note}:\n{lines}\n"


def _weather_at(row) -> str:
    from app.services.analytics_service import _weather_category

    return _weather_category(row.weather_snapshot)


def _for_reasons(plan: Plan, rows: list, others: str, scope: str) -> str:
    """Orders by the kind of reason saved when they failed or were postponed.
    Both are always counted: asking only what failed because of rain would hide
    every order that was postponed for it instead."""
    from app.rag import reasons

    statuses = sorted(reasons.STOPPED, key=lambda s: s != plan.status)
    stopped = [r for r in rows if r.status.value in statuses]
    if not stopped:
        return f"No {others}s failed or were postponed{scope}."
    found = [r for r in stopped if reasons.kinds_saved(r.failure_reason) & set(plan.reasons)]
    asked = [r for r in found if plan.status in (None, r.status.value)]
    if plan.group and asked:
        what = f"{plan.status or wording.FAILED_OR_POSTPONED} {others}s"
        return _grouped(plan, asked, lambda r: True, f"total value of {what}" if plan.metric == "payment_total" else what,
                        f" {reasons.because(plan.reasons)}{scope}")

    def shares(kind: str) -> str:
        parts = []
        for status in statuses:
            of = [r for r in stopped if r.status.value == status]
            hits = sum(kind in reasons.kinds_saved(r.failure_reason) for r in of)
            parts.append(f"{hits} of {_plural(len(of), f'{status} {others}')}" + (f" ({hits / len(of):.0%})" if of else ""))
        return " and ".join(parts)

    if len(plan.reasons) == 1:
        kind, = plan.reasons
        text = f"{reasons.REASONS[kind].name} is the saved reason for {shares(kind)}{scope}."
    else:
        lines = [f"- {reasons.REASONS[kind].name.rstrip(',')}: {shares(kind)}" for kind in plan.reasons]
        text = f"Saved reasons for orders that failed or were postponed{scope}:\n" + "\n".join(lines) + "\n"
    if not found:
        # A bare zero leaves the asker guessing, and could be a wording not known here.
        text += f" The reasons saved were: {_top_reasons(stopped)}."
    elif plan.metric == "payment_total":
        text += f" Those orders are worth ₹{sum(r.payment_amount for r in found):,.0f} in total."
    return text


def _reasons_by_count(rows: list) -> list[tuple[str, int]]:
    tally = defaultdict(int)
    for r in rows:
        tally[r.failure_reason or "no reason recorded"] += 1
    return sorted(tally.items(), key=lambda kv: (-kv[1], kv[0]))


def _top_reasons(rows: list) -> str:
    ranked = _reasons_by_count(rows)
    more = f"; and {len(ranked) - 3} more" if len(ranked) > 3 else ""
    return "; ".join(f"{reason} ({n})" for reason, n in ranked[:3]) + more


def _all_reasons(plan: Plan, rows: list, label: str, scope: str) -> str:
    from app.rag import reasons

    ranked = _reasons_by_count(rows)
    note = f" (first {_MAX_ROWS} of {len(ranked)})" if len(ranked) > _MAX_ROWS else ""
    lines = "\n".join(f"- {reason}: {n} ({n / len(rows):.0%})" for reason, n in ranked[:_MAX_ROWS])
    lead = "I don't recognise that reason, so here is every reason saved.\n\n" if plan.reasons == reasons.UNKNOWN else ""
    return f"{lead}{_plural(len(rows), label)}{scope}, by saved reason{note}:\n{lines}\n"


def _whether_all(rows: list, is_hit, others: str, named: str, scope: str) -> str:
    hits, total = sum(1 for r in rows if is_hit(r)), len(rows)
    if hits == total:
        return f"Yes, all {total} {others}s{scope} are {named}." if total > 1 else f"Yes, the only {others}{scope} is {named}."
    rest = by_status(Counter(r.status.value for r in rows if not is_hit(r)))
    if not hits:
        return f"No, none of the {_plural(total, others)}{scope} {'are' if total > 1 else 'is'} {named}: {rest}."
    return f"No, {hits} of {_plural(total, others)}{scope} {'are' if hits > 1 else 'is'} {named}. The other {total - hits}: {rest}."


# ── one person's own numbers ─────────────────────────────────────────────────

def _own_only(user) -> bool:
    return user is not None and not user.is_manager


def _names_others(filters: dict, user) -> bool:
    return "agent_ids" in filters and filters["agent_ids"] != [user.id]


def _own(filters: dict, user) -> dict:
    return {**filters, "agent_ids": [user.id], "agent_label": "you"}


def _earnings(plan: Plan, filters: dict, user) -> tuple[str, list[dict]]:
    """The value of what was delivered, and what delivering the rest would add."""
    own, today = _own_only(user), date.today().isoformat()
    lead = "You can only see your own earnings.\n\n" if own and _names_others(filters, user) else ""
    if own:
        filters = _own(filters, user)
    end = filters.get("date_to")
    running = not end or end >= today
    ahead = plan.by_deadline and filters.get("date_from", "") > datetime.now(dates.IST).date().isoformat()

    still_open = replace(plan, status=wording.OPEN)
    rows = _order_rows(plan, filters, user)
    # Whatever is delivered next counts, however long ago it was placed or due.
    others = filters if ahead else {**dates.undated(filters), **({"date_to": end} if plan.by_deadline and end else {})}
    waiting = _order_rows(still_open, others, user)
    done = [r for r in rows if r.status.value == "delivered"]
    waiting = [r for r in waiting if r.status.value in wording.covers(wording.OPEN)]

    when = (" from orders due" if plan.by_deadline else "") + (dates.in_words(filters) if own else scope_text(filters, user))
    parts = []
    if done or not ahead:
        amount = f"₹{sum(r.payment_amount for r in done):,.0f}" + (" so far" if running else "")
        if done:
            why = f"from {_plural(len(done), kind_of_order(plan, filters))}"
        else:
            days = " that day" if filters.get("date_from") == end else " in that time"
            which = f" {'due' if plan.by_deadline else 'created'}{days}" if dates.given(filters) else ""
            why = f"because no {kind_of_order(plan, filters, with_status=False)}{which} has been delivered{' yet' if running else ''}"
        parts.append(f"{'Your earnings' if own else 'Earnings'}{when}: {amount}, {why}.")
    if running and waiting:
        kind, worth = kind_of_order(still_open, filters), f"₹{sum(r.payment_amount for r in waiting):,.0f}"
        those = f"all {len(waiting)} {kind}s" if len(waiting) > 1 else f"the 1 {kind}"
        due = f" due{dates.in_words(filters)}" if ahead else ""
        parts.append(f"Delivering {those}{due} would {'earn' if ahead else 'add'} {worth}.")
    elif running:
        due = f" due{dates.in_words(filters)}" if ahead else ""
        parts.append(f"There are no {kind_of_order(still_open, filters)}s{due} left to deliver.")

    basis = "Earnings are the value of delivered orders. The app doesn't save pay or commission."
    basis += " Orders are dated by " + ("their deadline, in Indian time." if plan.by_deadline else "when they were created.")
    sources = [{"citation": "sql:orders", "description": f"Live database — {_plural(len(done), 'delivered order')}{when}"}]
    return f"{lead}{' '.join(parts)} [sql:orders]\n\n{basis}", sources


# ── how well deliveries went ─────────────────────────────────────────────────

def _everyones_performance(plan: Plan, filters: dict, user) -> tuple[str, list[dict]]:
    """On a Monday morning "this week" holds nothing to compare yet, so the
    answer goes back as far as a week does, and says so."""
    def finished(within: dict) -> bool:
        return any(r.status.value in ("delivered", "failed") for r in _order_rows(plan, within, user))

    lead, recent = "", dates.last_days(7)
    start, today = filters.get("date_from", ""), recent["date_to"]
    if recent["date_from"] < start <= today <= filters.get("date_to", today):
        wider = {**filters, **recent}
        if not finished(filters) and finished(wider):
            lead = f"No order{dates.in_words(filters)} has been delivered or failed yet, so this covers the last 7 days.\n\n"
            filters = wider
    text, sources = _answer(plan, filters, user)
    return lead + text, sources


def _performance(plan: Plan, rows: list, among: str, scope: str, filters: dict, user) -> str:
    """Highest and lowest delivery success, naming everyone tied at each end:
    picking one of five equals would single someone out arbitrarily. Everyone in
    between is named too if `plan.everyone`."""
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

    ranked = sorted(by_rate, reverse=True)
    high, low = ranked[0], ranked[-1]
    if plan.everyone and plan.group == "agent" and len(groups) == 1 and "agent_ids" in filters:
        return _one_performance(rows, next(iter(groups)), scope_text({**filters, "agent_label": None}, user), _own_only(user))
    lines = [f"Delivery success{among} by {plan.group}{scope}, as delivered out of finished orders:"]
    if high == low:
        lines.append(f"- All at {high:.0%}: {names_at(high)}")
    else:
        lines.append(f"- Highest, {high:.0%}: {names_at(high)}")
        if plan.everyone:
            lines += [f"- {rate:.0%}: {names_at(rate)}" for rate in ranked[1:-1]]
        lines.append(f"- Lowest, {low:.0%}: {names_at(low)}")

    if low < 1:
        failed = [r for name in by_rate[low] for r in groups[name] if r.status.value == "failed"]
        top = _reasons_by_count(failed)[:3]
        lines.append("- Why the lowest group's deliveries failed: " + ", ".join(f"{r} ({n})" for r, n in top))
    if plan.everyone and (idle := _unfinished(plan, groups, filters)):
        lines.append(f"- Nothing delivered or failed: {', '.join(idle)}")

    if min(len(g) for g in groups.values()) < _SMALL_SAMPLE:
        lines.append(
            f"\nSome have fewer than {_SMALL_SAMPLE} finished orders, too few to judge anyone "
            "fairly. Treat this as a starting point."
        )
    return "\n".join(lines) + "\n"


def _unfinished(plan: Plan, groups: dict, filters: dict) -> list[str]:
    """Agents or areas a ranking leaves out, so none is missed without a word."""
    from app.extensions import db
    from app.models import Order, User
    from app.models.user import UserRole

    if plan.group == "area":
        everyone = [filters["area"]] if filters.get("area") else Order.VALID_AREAS
    else:
        q = db.session.query(User.name).filter(User.role == UserRole.AGENT, User.is_active.is_(True))
        if filters.get("area"):
            q = q.filter(User.area == filters["area"])
        if "agent_ids" in filters:
            q = q.filter(User.id.in_(filters["agent_ids"]))
        everyone = [name for (name,) in q]
    return sorted(set(everyone) - set(groups))


def _one_performance(rows: list, name: str, scope: str, own: bool) -> str:
    rows = [r for r in rows if r.agent == name]
    finished = [r for r in rows if r.status.value in ("delivered", "failed")]
    failed = [r for r in finished if r.status.value == "failed"]
    good = len(finished) - len(failed)
    lines = [
        f"{'You' if own else name} delivered {good} of {_plural(len(finished), 'finished order')}{scope} ({good / len(finished):.0%})."
    ]
    if failed:
        lines.append(f"- Why the {'other' if len(failed) == 1 else 'others'} failed: {_top_reasons(failed)}")
    if len(rows) > len(finished):
        lines.append(f"- Not finished: {by_status(Counter(r.status.value for r in rows if r.status.value not in ('delivered', 'failed')))}")
    if len(finished) < _SMALL_SAMPLE:
        lines.append(f"\nThat is fewer than {_SMALL_SAMPLE} finished orders, too few to judge fairly.")
    return "\n".join(lines) + "\n"


def _factors(rows: list, is_hit, label: str, scope: str, asked: tuple[str, ...]) -> str:
    """How often each factor was the single biggest push toward NO-GO. Those
    asked about are shown even if they never were."""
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
    ranked += [(name, tally[name]) for name in asked if name not in dict(ranked)]
    lines = "\n".join(f"- {name}: {n}" for name, n in ranked)
    return f"Biggest factor pushing toward NO-GO, across {_plural(len(hits), label)}{scope}:\n{lines}\n"
