"""
Looking records up: orders, agents, alerts, activity and customer feedback.

analytics.py answers "how many"; this answers "which", "where" and "who". It
works the same way: a question is matched to one of a few fixed ORM queries and
the answer is a template, so it is exact, costs no Gemini quota, and customer
phone numbers and addresses are never sent to a model.

Who sees what follows the rest of the app: a manager sees everything, an agent
their own area's orders and feedback, their own profile, and their own activity.
Alerts are always the asker's own. Password hashes, usernames and other people's
chats are never read here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.rag import analytics

_IST = timezone(timedelta(hours=5, minutes=30))
_MAX_ROWS = 10

KINDS = frozenset({"order", "orders", "agents", "alerts", "activity", "feedback"})
STATES = frozenset({"urgent", "overdue", "unassigned", "open", "online", "offline", "unread"})
_ORDER_STATES = ("urgent", "overdue", "unassigned", "open")


@dataclass(frozen=True)
class Lookup:
    kind: str                   # one of KINDS
    status: str | None = None   # order status
    state: str | None = None    # one of STATES
    by_deadline: bool = False   # dates in the question mean "due", not "placed"
    reasons: tuple[str, ...] = ()  # kinds in reasons.REASONS: only orders stopped for one of them


# ── matching a question to a lookup ──────────────────────────────────────────

NOUN = r"(?:orders?|deliver(?:y|ies)|packages?|parcels?)"
_ADJECTIVE = (
    r"(?:my|our|the|all|any|new|recent|latest|last|current|today'?s|yesterday'?s|urgent|priority|"
    r"overdue|late|open|active|remaining|outstanding|undelivered|unassigned|pending|failed|"
    r"delivered|postponed|in[- ]transit|customer|\d+)"
)
# "Due to arrive today" is a deadline; "failed due to traffic" isn't.
_DUE = r"due(?!\s+to\b(?!\s+(?:be|get|go|arrive|reach)\b))"
_LIST_RE = re.compile(
    rf"\b(?:show|list|give|display|find|view|see|get)\b.*\b{NOUN}\b"
    rf"|\b(?:which|what|whats|what's|any|my|all)\s+(?:(?:are|is|of)\s+)?(?:{_ADJECTIVE}\s+)*{NOUN}\b"
    rf"|\b(?:are there|is there|have)\b.*\b{NOUN}\b"
    rf"|^\s*(?:{_ADJECTIVE}\s+)+{NOUN}\b"
    rf"|\b{NOUN}\s+(?:\w+\s+)?(?:left|remaining|pending|overdue|urgent|unassigned|{_DUE})\b",
    re.I,
)
_ORDER_STATE_RES = {
    "urgent": re.compile(r"\b(urgent|priority)\b", re.I),
    "overdue": re.compile(rf"\boverdue\b|\blate\s+{NOUN}|\b(?:past|missed)\s+(?:the\s+|their\s+)?deadlines?\b", re.I),
    "unassigned": re.compile(r"\bunassigned\b|\b(?:no|without an?)\s+agent\b", re.I),
    "open": re.compile(r"\b(open|active|remaining|outstanding|undelivered)\b|\bleft to deliver\b", re.I),
}
_DUE_RE = re.compile(rf"\b({_DUE}|deadlines?)\b", re.I)
_ADVICE_RE = re.compile(
    # "The customer asked to reschedule" is what happened, not what to do.
    r"\b(?:(?<!due )(?<!asked )(?<!wanted )(?<!requested )(?<!had )to (?:postpone|defer|delay|hold|reschedule)|"
    r"better to|suggest\w*|recommend\w*|(?:un)?safe|risky|at risk)\b", re.I
)

# About one numbered order: its facts, as opposed to why it was judged GO/NO-GO.
_DETAIL_RE = re.compile(
    r"\b(status|where|address|phone|contact|customer|who|when|deadline|due|payment|amount|"
    r"details?|package|size|delivered|assigned|agent|ratings?|feedback|reviews?|comments?|info(?:rmation)?)\b", re.I
)
_EXPLAIN_RE = re.compile(
    r"\b(why|explain|risk|no[- ]?go|go|decisions?|flagged|factors?|similar|like|before)\b", re.I
)

_PRESENCE_RE = re.compile(r"\b(?:online|offline|(?:un)?available|on duty|on shift)\b", re.I)
_OFFLINE_RE = re.compile(r"\b(?:offline|unavailable|(?:not|\w+n'?t)\s+(?:\w+\s+)?(?:online|available|on duty|on shift))\b", re.I)
_WHO_RE = re.compile(r"\b(who|agents?|drivers?|riders?|anyone|how many)\b", re.I)
_CONTACT_RE = re.compile(r"\b(phone|mobile|contact|call|number)\b", re.I)
_WHERE_RE = re.compile(r"\b(where|location|located|whereabouts)\b", re.I)
_AGENT_LIST_RE = re.compile(
    r"\b(?:list|show|all)\b.*\b(?:agents|drivers|riders)\b"
    r"|\bwho\s+(?:covers|handles|works in|delivers (?:in|to)|is the (?:agent|driver) (?:in|for|of))\b"
    r"|\b(?:agent|driver)\s+(?:in|for|of|covering)\b", re.I
)

_ALERT_RE = re.compile(r"\b(alerts?|notifications?)\b", re.I)
_ACTIVITY_RE = re.compile(
    r"\b(?:recent|latest|today'?s|show|my|team)\b.*\b(?:activity|activities|changes|actions)\b"
    r"|\baudit\b|\bactivity (?:log|feed)\b|\bwhat happened\b(?!\s+(?:with|to|in|at|on)\b)"
    r"|\bwho\s+(?:changed|edited|updated|deleted|removed|reassigned|created|added|marked|logged in)\b", re.I
)
_FEEDBACK_RE = re.compile(r"\b(feedback|reviews?|complaints?|complain\w*|comments?|ratings?)\b", re.I)
_AVERAGE_RE = re.compile(r"\b(average|avg|mean|overall)\b", re.I)


def asks_for_advice(question: str) -> bool:
    """Which orders to postpone, say: no record holds that, so listing them all
    would answer something else."""
    return bool(_ADVICE_RE.search(question))


def _asks_for_policy(question: str) -> bool:
    # "Do I have any alerts?" asks for records; "do I escalate?" asks for a rule.
    return analytics.is_policy_question(re.sub(r"\bdo (?:i|we) have\b", "have", question, flags=re.I))


def _named_state(question: str) -> str | None:
    return next((s for s, rx in _ORDER_STATE_RES.items() if rx.search(question)), None)


def _specific(question: str, filters: dict) -> Lookup | None:
    """Questions the counting rules would misread, so these are tried first."""
    from app.rag import reasons

    if filters.get("order_number"):
        if _ACTIVITY_RE.search(question) and not re.search(r"\bwhat happened\b", question, re.I):
            return Lookup("activity")
        if _DETAIL_RE.search(question) and not _EXPLAIN_RE.search(question):
            return Lookup("order")
        return None
    if _asks_for_policy(question):
        return None

    if _ALERT_RE.search(question):
        return Lookup("alerts", state="unread" if re.search(r"\b(unread|new)\b", question, re.I) else None)
    if _ACTIVITY_RE.search(question):
        return Lookup("activity")
    if _FEEDBACK_RE.search(question) and not _AVERAGE_RE.search(question):
        return Lookup("feedback")

    presence = _PRESENCE_RE.search(question)
    named_agent = bool(filters.get("agent_ids"))
    # "… failed because the customer was not available" isn't about who is on duty.
    if presence and (named_agent or _WHO_RE.search(question)) and not reasons.gives_cause(question[:presence.end()]):
        # For one agent, "is Ravi online?" wants the answer yes or no.
        offline = _OFFLINE_RE.search(question)
        return Lookup("agents", state=None if named_agent else "offline" if offline else "online")
    if named_agent and (_WHERE_RE.search(question) or _CONTACT_RE.search(question)) \
            and not re.search(rf"\b{NOUN}\b", question, re.I):
        return Lookup("agents")

    wants_contact = _CONTACT_RE.search(question) and not re.search(rf"\b{NOUN}\b", question, re.I)
    if filters.get("customer") and (wants_contact or not analytics.counts(question)):
        return Lookup("orders", analytics.named_status(question), _named_state(question))
    state = _named_state(question)
    if state and (_LIST_RE.search(question) or analytics.counts(question)) \
            and re.search(rf"\b{NOUN}\b", question, re.I):
        return Lookup("orders", analytics.named_status(question), state, bool(_DUE_RE.search(question)))
    return None


def _listing(question: str, filters: dict) -> Lookup | None:
    if filters.get("order_number") or _asks_for_policy(question):
        return None
    # Decisions and comparisons with the past are answered from the decision log.
    if re.search(r"\b(past|previous|history|similar|why)\b", question, re.I) or analytics.mentions_decisions(question):
        return None
    due = bool(_DUE_RE.search(question)) and bool(filters.get("date_from"))
    if _LIST_RE.search(question):
        return Lookup("orders", analytics.named_status(question), by_deadline=due)
    if _AGENT_LIST_RE.search(question):
        return Lookup("agents")
    return None


def parse(question: str, filters: dict):
    """The fixed query answering this question — a Lookup, or an analytics.Plan
    for counts and rankings — or None if the database isn't what's asked about."""
    from app.rag import reasons, weather

    if weather.asks_for_numbers(question, filters):
        return analytics.Plan("weather", "decisions")
    if asks_for_advice(question) and not filters.get("order_number"):
        return None
    found = _specific(question, filters) or analytics.parse(question, filters) or _listing(question, filters)
    return reasons.narrow(found, question, filters)


# ── answers ──────────────────────────────────────────────────────────────────

def _local(value: datetime) -> datetime:
    value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return value.astimezone(_IST)


def _day(value: datetime) -> str:
    return f"{_local(value):%d %b %Y}"


def _moment(value: datetime) -> str:
    return f"{_local(value):%d %b %Y, %H:%M} IST"


def _words(value: str) -> str:
    return value.replace("_", " ")


def _heading(total: int, what: str) -> str:
    more = f" (showing {_MAX_ROWS})" if total > _MAX_ROWS else ""
    return f"{what}{more}:"


def _result(text: str, table: str, description: str) -> tuple[str, list[dict]]:
    citation = f"sql:{table}"
    return f"{text} [{citation}]", [{"citation": citation, "description": f"Live database — {description}"}]


def answer(lookup: Lookup, filters: dict, user) -> tuple[str, list[dict]]:
    return {
        "order": _order, "orders": _orders, "agents": _agents,
        "alerts": _alerts, "activity": _activity, "feedback": _feedback,
    }[lookup.kind](lookup, filters, user)


def _is_overdue(order) -> bool:
    deadline = order.deadline if order.deadline.tzinfo else order.deadline.replace(tzinfo=timezone.utc)
    return order.status.value in ("pending", "in_transit") and deadline < datetime.now(timezone.utc)


def _order(lookup: Lookup, filters: dict, user):
    from app.models import Order
    from app.rag.retrievers import area_scope

    number, own = filters["order_number"], area_scope(user)
    q = Order.query.filter(Order.order_number == number)
    order = (q.filter(Order.area == own) if own else q).first()
    if order is None:
        where = "in your area. It may not exist, or it may belong to another area." if own else "in the database."
        return f"I couldn't find order {number} {where}", []

    status = _words(order.status.value) + (f" ({order.failure_reason})" if order.failure_reason else "")
    decision = order.latest_decision
    lines = [
        f"Order {number}:",
        f"- Status: {status}{', marked urgent' if order.is_urgent else ''}",
        f"- Customer: {order.customer_name}",
        f"- Phone: {order.customer_phone or 'not recorded'}",
        f"- Address: {order.customer_address}",
        f"- Agent: {order.agent.name if order.agent else 'unassigned'} ({order.area})",
        f"- Deadline: {_day(order.deadline)}, {_words(order.time_window.value)}{' — overdue' if _is_overdue(order) else ''}",
        f"- Package: {_words(order.package_size.value)}, value ₹{order.payment_amount:,.0f}",
        f"- Placed: {_day(order.created_at)}",
    ]
    if order.rating is not None:
        comment = f', "{order.rating_comment}"' if order.rating_comment else ""
        lines.append(f"- Customer rating: {order.rating} of 5{comment}")
    elif order.status.value == "delivered":
        lines.append("- Customer rating: none yet")
    if decision:
        lines.append(f"- AI decision: {decision.decision.value}, risk {decision.risk_score} out of 100")
    return _result("\n".join(lines) + "\n", "orders", f"order {number}")


def _orders(lookup: Lookup, filters: dict, user):
    from sqlalchemy.orm import joinedload

    from app.models import Order
    from app.models.order import OrderStatus
    from app.rag import reasons

    dated = Order.deadline if lookup.by_deadline else Order.created_at
    q = analytics.in_scope(Order.query, filters, user, dated)
    still_open = Order.status.in_([OrderStatus.PENDING, OrderStatus.IN_TRANSIT])
    if lookup.status:
        q = q.filter(Order.status == OrderStatus(lookup.status))
    if lookup.state == "urgent":
        q = q.filter(Order.is_urgent.is_(True))
        if not (lookup.status or lookup.reasons):
            q = q.filter(still_open)
    elif lookup.state == "overdue":
        q = q.filter(still_open, Order.deadline < datetime.now(timezone.utc))
    elif lookup.state == "unassigned":
        q = q.filter(Order.agent_id.is_(None))
    elif lookup.state == "open":
        q = q.filter(still_open)
    if lookup.reasons:
        q = q.filter(
            Order.status.in_([OrderStatus(s) for s in reasons.STOPPED]),
            Order.failure_reason.in_(reasons.saved_as(lookup.reasons)),
        )

    total = q.count()
    if lookup.reasons and not total and not lookup.state:
        # "None" alone would hide the orders stopped for other reasons.
        return analytics.answer(analytics.Plan("count", "orders", lookup.status, reasons=lookup.reasons), filters, user)
    status = lookup.status or (" or ".join(reasons.STOPPED) if lookup.reasons else None)
    kind = " ".join(_words(w) for w in (lookup.state, status) if w)
    what = f"{total} {kind + ' ' if kind else ''}order{'' if total == 1 else 's'}"
    scope = (f" {reasons.because(lookup.reasons)}" if lookup.reasons else "") + analytics.scope_text(filters, user)
    if lookup.by_deadline:
        scope = f" due{scope}"
    if not total:
        return _result(f"There are no {kind + ' ' if kind else ''}orders{scope}.", "orders", f"0 orders{scope}")

    # What needs doing soonest comes first; otherwise the newest.
    order_by = Order.deadline.asc() if lookup.state in _ORDER_STATES or lookup.by_deadline else Order.created_at.desc()
    rows = q.options(joinedload(Order.agent)).order_by(order_by, Order.id.desc()).limit(_MAX_ROWS).all()
    lines = []
    for o in rows:
        bits = [_words(o.status.value) + (f" ({o.failure_reason})" if o.failure_reason else "")]
        if not filters.get("customer"):
            bits.append(o.customer_name)
        bits += [o.area, f"agent {o.agent.name}" if o.agent else "unassigned", f"deadline {_day(o.deadline)}"]
        if o.is_urgent and lookup.state != "urgent":
            bits.append("urgent")
        if _is_overdue(o) and lookup.state != "overdue":
            bits.append("overdue")
        lines.append(f"- {o.order_number}: {', '.join(bits)}")
        if filters.get("customer"):
            lines.append(f"  Phone: {o.customer_phone or 'not recorded'}\n  Address: {o.customer_address}")
    note = "" if lookup.state != "urgent" or status else "\nOnly orders still to be delivered are counted."
    if lookup.reasons and filters.get("date_from"):
        note = "\nOrders are dated by when they were created."
    return _result(
        _heading(total, f"{what}{scope}") + "\n" + "\n".join(lines) + "\n" + note, "orders", f"{what}{scope}"
    )


def _agents(lookup: Lookup, filters: dict, user):
    from sqlalchemy import func

    from app.extensions import db
    from app.models import AgentLocation, Order, User
    from app.models.order import OrderStatus
    from app.models.user import UserRole

    q = (
        db.session.query(User, AgentLocation)
        .outerjoin(AgentLocation, AgentLocation.agent_id == User.id)
        .filter(User.role == UserRole.AGENT)
    )
    own_only = not user.is_manager
    if own_only:
        q = q.filter(User.id == user.id)
    else:
        if "agent_ids" in filters:
            q = q.filter(User.id.in_(filters["agent_ids"]))
        if filters.get("area"):
            q = q.filter(User.area == filters["area"])
        if lookup.state == "online":
            q = q.filter(AgentLocation.is_online.is_(True), User.is_active.is_(True))
        elif lookup.state == "offline":
            q = q.filter(db.or_(AgentLocation.is_online.is_(False), AgentLocation.id.is_(None)))
    rows = q.order_by(User.name).all()
    kind = f"{lookup.state} " if lookup.state and not own_only else ""
    if not rows:
        return _result(f"There are no matching {kind}agents.", "agents", "0 agents")

    waiting = dict(
        db.session.query(Order.agent_id, func.count(Order.id))
        .filter(Order.status.in_([OrderStatus.PENDING, OrderStatus.IN_TRANSIT]))
        .group_by(Order.agent_id).all()
    )
    detailed = len(rows) <= 3
    lines = []
    for agent, spot in rows[:_MAX_ROWS if detailed else 30]:
        bits = ["account deactivated"] if not agent.is_active else ["online" if spot and spot.is_online else "offline"]
        bits.append(f"covers {agent.area or 'no area'}")
        bits.append(f"{waiting.get(agent.id, 0)} orders still to deliver")
        if detailed:
            if spot:
                bits.append(f"last seen in {spot.area or 'an unknown area'} on {_moment(spot.last_updated)}")
                if spot.current_order:
                    bits.append(f"on the way with {spot.current_order.order_number}")
            bits.append(f"phone {agent.phone or 'not recorded'}")
        lines.append(f"- {agent.name}: {', '.join(bits)}")
    what = f"{len(rows)} {kind}agent{'' if len(rows) == 1 else 's'}"
    lead = "You can only see your own details:" if own_only else f"{what}{analytics.scope_text(filters, user)}:"
    return _result(lead + "\n" + "\n".join(lines) + "\n", "agents", what)


def _between(q, filters: dict, column):
    return analytics.within_dates(q, filters, column)


def _alerts(lookup: Lookup, filters: dict, user):
    from app.models import Notification

    q = _between(Notification.query.filter(Notification.user_id == user.id), filters, Notification.created_at)
    if lookup.state == "unread":
        q = q.filter(Notification.is_read.is_(False))
    total, unread = q.count(), q.filter(Notification.is_read.is_(False)).count()
    if not total:
        return _result(f"You have no {'unread ' if lookup.state else ''}alerts{analytics.dates_text(filters)}.", "notifications", "0 alerts")
    rows = q.order_by(Notification.created_at.desc()).limit(_MAX_ROWS).all()
    lines = [
        f"- {_moment(n.created_at)}{'' if n.is_read else ' (unread)'}: {n.title}. {n.message}" for n in rows
    ]
    what = f"{total} alert{'' if total == 1 else 's'}"
    lead = _heading(total, f"You have {what}{analytics.dates_text(filters)}, {unread} unread")
    return _result(lead + "\n" + "\n".join(lines) + "\n", "notifications", what)


def _activity(lookup: Lookup, filters: dict, user):
    from app.extensions import db
    from app.models import AuditLog, EntityType, Order
    from app.rag.retrievers import area_scope

    q = _between(AuditLog.query, filters, AuditLog.created_at)
    if filters.get("order_number"):
        own = area_scope(user)
        order = db.session.query(Order.id).filter(Order.order_number == filters["order_number"])
        if own:
            order = order.filter(Order.area == own)
        q = q.filter(AuditLog.entity_type == EntityType.ORDER, AuditLog.entity_id.in_(order))
    elif not user.is_manager:
        q = q.filter(AuditLog.actor_id == user.id)
    if "agent_ids" in filters and user.is_manager:
        q = q.filter(AuditLog.actor_id.in_(filters["agent_ids"]))
    total = q.count()
    about = f" for {filters['order_number']}" if filters.get("order_number") else analytics.dates_text(filters)
    own = not user.is_manager and not filters.get("order_number")
    if not total:
        return _result(f"There is no recorded activity{' of yours' if own else ''}{about}.", "activity", "0 entries")
    rows = q.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(_MAX_ROWS).all()
    lines = [f"- {_moment(a.created_at)}: {a.description}" for a in rows]
    lead = _heading(total, f"{'Your latest' if own else 'Latest'} activity{about}")
    return _result(lead + "\n" + "\n".join(lines) + "\n", "activity", f"{total} entries")


def _feedback(lookup: Lookup, filters: dict, user):
    from app.models import Order

    q = analytics.in_scope(Order.query, filters, user, Order.created_at).filter(Order.rating.isnot(None))
    ratings = [r for (r,) in q.with_entities(Order.rating)]
    scope = analytics.scope_text(filters, user)
    if not ratings:
        return _result(f"There is no customer feedback{scope}.", "orders", "0 ratings")
    # Lowest first: that is the feedback someone has to act on.
    rows = q.order_by(Order.rating.asc(), Order.created_at.desc()).limit(_MAX_ROWS).all()
    lines = [
        f"- {o.rating} of 5 for {o.order_number} ({o.agent.name if o.agent else 'unassigned'}, {o.area})"
        + (f': "{o.rating_comment}"' if o.rating_comment else "")
        for o in rows
    ]
    total = len(ratings)
    lead = _heading(total, (
        f"{total} customer rating{'' if total == 1 else 's'}{scope}, "
        f"averaging {sum(ratings) / total:.1f} of 5, lowest first"
    ))
    return _result(lead + "\n" + "\n".join(lines) + "\n", "orders", f"{total} ratings")
