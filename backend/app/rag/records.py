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
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from app.rag import analytics, dates, wording
from app.rag.wording import NOUN

_MAX_ROWS = 10

KINDS = frozenset({"order", "orders", "agents", "alerts", "activity", "feedback", "reassign"})
STATES = frozenset({"urgent", "overdue", "unassigned", "open", "online", "offline", "unread"})


@dataclass(frozen=True)
class Lookup:
    kind: str                   # one of KINDS
    status: str | None = None   # order status, from wording.named_status
    state: str | None = None    # one of STATES but "open", which is a status here
    by_deadline: bool = False   # dates in the question mean "due", not "placed"
    reasons: tuple[str, ...] = ()  # kinds in reasons.REASONS: only orders stopped for one of them


# ── matching a question to a lookup ──────────────────────────────────────────

_ADJECTIVE = (
    r"(?:my|our|the|all|any|new|recent|latest|last|current|today'?s|yesterday'?s|tom+or+ow'?s|urgent|priority|"
    r"overdue|late|delayed|open|active|remaining|outstanding|(?:not |un-?)?delivered|unassigned|pending|failed|"
    r"unsuccessful|completed|cancell?ed|returned|postponed|rescheduled|in[- ]transit|(?:no[- ]?)?go|flagged|"
    r"rejected|approved|(?:high|medium|low)[- ]risk|customer|\d+)"
)
_LIST_RE = re.compile(
    rf"\b(?:show|list|give|display|find|view|see|get)\b.*\b{NOUN}\b"
    # Without a limit on the adjectives, a long run of them takes seconds to read.
    rf"|\b(?:which|what|whats|what's|any|my|all)\s+(?:(?:are|is|of)\s+)?(?:{_ADJECTIVE}\s+){{0,8}}{NOUN}\b"
    rf"|\b(?:are there|is there|have)\b.*\b{NOUN}\b"
    rf"|^\s*(?:{_ADJECTIVE}\s+)+{NOUN}\b"
    rf"|\b{NOUN}\s+(?:\w+\s+)?(?:left|remaining|pending|overdue|urgent|unassigned|{dates.DUE})\b",
    re.I,
)
# "Orders not delivered", "deliveries completed today": a list, once what follows
# is something an order can be.
_OPENS_WITH_ORDERS_RE = re.compile(r"^\W*(?:(?:all|any|my|our|the)\s+)*(?:orders|deliveries|packages|parcels)\b", re.I)
_DUE_RE = re.compile(rf"\b{dates.DUE}\b", re.I)
_ADVICE_RE = re.compile(
    # "The customer asked to reschedule" is what happened, not what to do.
    r"\b(?:(?<!due )(?<!asked )(?<!wanted )(?<!requested )(?<!had )to (?:postpone|defer|delay|hold|reschedule)|"
    r"better to|suggest\w*|recommend\w*|(?:un)?safe|risky|at risk|"
    # "Which orders need a new agent?", but not "show the orders I need".
    rf"{NOUN}\s+(?:(?!(?:i|we|you)\b)\w+\s+){{0,4}}?needs?)\b", re.I
)

# About one numbered order: its facts, as opposed to why it was judged GO/NO-GO.
_DETAIL_RE = re.compile(
    r"\b(status|where|address|phone|contact|customer|who|when|deadline|due|payment|amount|"
    r"details?|package|size|delivered|assigned|agent|ratings?|feedback|reviews?|comments?|info(?:rmation)?)\b", re.I
)
_EXPLAIN_RE = re.compile(r"\b(why|explain|factors?|similar|like|before)\b", re.I)
_PAST_RE = re.compile(
    r"\b(?:past|previous|history|similar|why|explain|decisions?|like\s+(?:this|that|these))\b|\bbefore(?=\s*(?:[?.!]|$))", re.I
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

# "Suggest reassignments", "who should take over the Velachery deliveries?": which
# orders to move now. When or how to do it is in the policies, and who already
# did is in the activity log.
_REASSIGN = r"re-?(?:assign|allocat|distribut|balanc)\w*"
_TO_ANOTHER = (
    rf"take\s+over|(?:to|needs?)\s+(?:an?\s+|the\s+)?(?:another|other|new|different|free|less\s+(?:loaded|busy))\s+agents?"
    rf"|(?:handle|take)\s+(?:on\s+)?more\s+{NOUN}"
)
_REASSIGN_RE = re.compile(
    rf"\b(?:suggest\w*|recommend\w*|propos\w*|help|which|what|who|any|move)\b[^.?!]{{0,80}}?\b(?:{_REASSIGN}|{_TO_ANOTHER})\b"
    rf"|^\W*(?:(?:please|can\s+you|could\s+you)\s+)?{_REASSIGN}\b", re.I
)
_NOT_REASSIGN_RE = re.compile(
    r"\b(?:was|were|been|got|already|has|have|had|who)\s+(?:\w+\s+)?reassigned|\breassigned\s+(?:by|today|yesterday|last|this)\b"
    r"|\bwho\s+(?:can|may|is\s+able\s+to|gets\s+to)\s+reassign"
    r"|\b(?:how|when|why|if|mean\w*|happens?|postpon\w*)\b", re.I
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
    """Which orders to postpone or can't be delivered, say: no record holds that,
    so listing them all would answer something else."""
    return bool(_ADVICE_RE.search(wording.TO_DELIVER_RE.sub(" ", question)) or wording.CANNOT_RE.search(question))


def _asks_for_policy(question: str) -> bool:
    # "Which orders should be delivered today?" asks for records, not for a rule.
    return analytics.is_policy_question(wording.TO_DELIVER_RE.sub(" ", question))


def asks_to_reassign(question: str) -> bool:
    # "Who is available to take more orders?" is about who is on duty.
    return bool(
        _REASSIGN_RE.search(question) and not _NOT_REASSIGN_RE.search(question)
        and not _PRESENCE_RE.search(question) and not analytics.names_rule(question)
    )


def _orders_named(question: str, filters: dict) -> Lookup:
    """The orders a question is about, by everything it says of them."""
    status, state = wording.named_status(question), wording.named_state(question)
    due = dates.by_deadline(question, filters)
    if not (status or state or due) and _DUE_RE.search(question):
        status = wording.OPEN  # "which orders are due?", with no date
    return Lookup("orders", status, state, due)


def _specific(question: str, filters: dict) -> Lookup | None:
    """Questions the counting rules would misread, so these are tried first."""
    from app.rag import reasons

    if filters.get("order_number"):
        if _ACTIVITY_RE.search(question) and not re.search(r"\bwhat happened\b", question, re.I):
            return Lookup("activity")
        if _DETAIL_RE.search(question) and not (_EXPLAIN_RE.search(question) or analytics.mentions_decisions(question)):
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

    orders = _orders_named(question, filters)
    names_orders = re.search(rf"\b{NOUN}\b", question, re.I)
    if filters.get("customer") and (not analytics.counts(question) or (_CONTACT_RE.search(question) and not names_orders)):
        return orders
    if not (orders.state or orders.by_deadline or orders.status == wording.OPEN) \
            or analytics.named_group(question) or analytics.asks_for_rate(question):
        return None
    # "What should I deliver today?" is about orders without saying so.
    wanted = names_orders and (_LIST_RE.search(question) or analytics.counts(question))
    unsaid = wording.TO_DELIVER_RE.search(question) and re.search(r"\b(?:what|anything|how many)\b", question, re.I)
    return orders if wanted or unsaid else None


def _listing(question: str, filters: dict) -> Lookup | None:
    if filters.get("order_number") or _asks_for_policy(question):
        return None
    # Explanations and comparisons with the past come from the decision log, and
    # so does what else is asked about decisions.
    decided = filters.get("decision") or filters.get("risk_level")
    if _PAST_RE.search(question) or (analytics.mentions_decisions(question) and not decided):
        return None
    orders = _orders_named(question, filters)
    if _LIST_RE.search(question) or (
        _OPENS_WITH_ORDERS_RE.search(question) and (decided or orders != Lookup("orders"))
        and not (analytics.asks_what_to_do(question) or analytics.asks_for_rate(question))
        and not re.search(r"\b(?:if|when|need)\b", question, re.I)
    ):
        return orders
    if _AGENT_LIST_RE.search(question):
        return Lookup("agents")
    return None


def parse(question: str, filters: dict):
    """The fixed query answering this question — a Lookup, or an analytics.Plan
    for counts and rankings — or None if the database isn't what's asked about."""
    from app.rag import reasons, weather

    if weather.asks_for_numbers(question, filters):
        return analytics.Plan("weather", "decisions")
    if asks_to_reassign(question) and not filters.get("order_number"):
        return Lookup("reassign")
    if asks_for_advice(question) and not filters.get("order_number"):
        return None
    found = (
        analytics.asks_if_all(question, filters) or analytics.earnings_asked(question, filters)
        or _specific(question, filters) or analytics.parse(question, filters) or _listing(question, filters)
    )
    return reasons.narrow(found, question, filters)


# ── answers ──────────────────────────────────────────────────────────────────

def _day(value: datetime) -> str:
    return f"{dates.in_india(value):%d %b %Y}"


def _moment(value: datetime) -> str:
    return f"{dates.in_india(value):%d %b %Y, %H:%M} IST"


def _words(value: str) -> str:
    return value.replace("_", " ")


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _heading(total: int, what: str) -> str:
    more = f" (showing {_MAX_ROWS})" if total > _MAX_ROWS else ""
    return f"{what}{more}:"


def _result(text: str, table: str, description: str) -> tuple[str, list[dict]]:
    citation = f"sql:{table}"
    return f"{text} [{citation}]", [{"citation": citation, "description": f"Live database — {description}"}]


def answer(lookup: Lookup, filters: dict, user) -> tuple[str, list[dict]]:
    return {
        "order": _order, "orders": _orders, "agents": _agents,
        "alerts": _alerts, "activity": _activity, "feedback": _feedback, "reassign": _reassign,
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
    from sqlalchemy import func
    from sqlalchemy.orm import joinedload

    from app.models import Decision, Order
    from app.models.order import OrderStatus
    from app.rag import reasons

    decided = filters.get("decision") or filters.get("risk_level")
    # "NO-GO orders today" were decided today; "NO-GO orders that failed today" weren't.
    by_decision = bool(decided) and not (lookup.status or lookup.state or lookup.by_deadline or lookup.reasons)
    q = analytics.matching(Order.query, lookup, filters, user, by_decision)
    if lookup.status:
        q = q.filter(_status_is(lookup.status))
    if lookup.reasons:
        q = q.filter(
            Order.status.in_([OrderStatus(s) for s in reasons.STOPPED]),
            Order.failure_reason.in_(reasons.saved_as(lookup.reasons)),
        )

    tally = {s.value: n for s, n in q.with_entities(Order.status, func.count(Order.id)).group_by(Order.status)}
    total = sum(tally.values())
    if lookup.reasons and not total and not lookup.state:
        # "None" alone would hide the orders stopped for other reasons.
        plan = analytics.Plan("count", "orders", lookup.status, reasons=lookup.reasons, by_deadline=lookup.by_deadline)
        return analytics.answer(plan, filters, user)
    shown = replace(lookup, status=lookup.status or (wording.FAILED_OR_POSTPONED if lookup.reasons else None))
    kind = analytics.kind_of_order(shown, filters)
    scope = (f" {reasons.because(lookup.reasons)}" if lookup.reasons else "") + analytics.scope_text(filters, user)
    if lookup.by_deadline:
        scope = f" due{scope}"
    dated = ""
    if dates.given(filters) and not lookup.by_deadline:
        dated = f"Orders are dated by when {'the AI decided' if by_decision else 'they were created'}."
    late = _left_over(lookup, filters, user)
    if not total:
        return _result(" ".join(filter(None, (f"There are no {kind}s{scope}.", late, dated))), "orders", f"0 {kind}s{scope}")
    what = _plural(total, kind)

    # What needs doing soonest comes first; otherwise the newest.
    soonest = lookup.state or lookup.by_deadline or lookup.status in (wording.OPEN, wording.UNDELIVERED)
    rows = (
        q.options(joinedload(Order.agent)).add_columns(Decision.risk_score)
        .order_by(Order.deadline.asc() if soonest else Order.created_at.desc(), Order.id.desc()).limit(_MAX_ROWS).all()
    )
    lines = []
    for o, risk in rows:
        bits = [_words(o.status.value) + (f" ({o.failure_reason})" if o.failure_reason else "")]
        if decided:
            bits.append(f"risk {risk} out of 100")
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
    notes = []
    if total > _MAX_ROWS and len(tally) > 1:
        notes.append(f"By status: {analytics.by_status(tally)}.")
    if lookup.state == "urgent" and not shown.status:
        notes.append("Only orders still to be delivered are counted.")
    notes += filter(None, (dated, late))
    return _result(
        _heading(total, f"{what}{scope}") + "\n" + "\n".join(lines) + "\n" + "".join(f"\n{n}" for n in notes),
        "orders", f"{what}{scope}",
    )


def _status_is(status: str):
    from app.models import Order
    from app.models.order import OrderStatus

    return Order.status.in_([OrderStatus(s) for s in wording.covers(status)])


def _left_over(lookup: Lookup, filters: dict, user) -> str:
    """Open orders from before the days asked about: "nothing to deliver today"
    would be wrong with yesterday's still waiting."""
    from app.models import Order

    today, start = datetime.now(dates.IST).date().isoformat(), filters.get("date_from")
    waiting = replace(lookup, status=lookup.status or wording.OPEN)
    if not (
        lookup.by_deadline and lookup.state != "overdue" and set(wording.covers(waiting.status)) <= set(wording.covers(wording.OPEN))
        and start and start <= today <= filters.get("date_to", today)
    ):
        return ""
    n = (
        analytics.matching(Order.query, waiting, dates.undated(filters), user)
        .filter(_status_is(waiting.status), Order.deadline < dates.midnight(start, dates.IST)).count()
    )
    kind = analytics.kind_of_order(waiting, filters)
    return f"{_plural(n, kind)} from earlier days {'is' if n == 1 else 'are'} overdue." if n else ""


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


def _alerts(lookup: Lookup, filters: dict, user):
    from app.models import Notification

    q = dates.within(Notification.query.filter(Notification.user_id == user.id), filters, Notification.created_at)
    if lookup.state == "unread":
        q = q.filter(Notification.is_read.is_(False))
    total, unread = q.count(), q.filter(Notification.is_read.is_(False)).count()
    if not total:
        return _result(f"You have no {'unread ' if lookup.state else ''}alerts{dates.in_words(filters)}.", "notifications", "0 alerts")
    rows = q.order_by(Notification.created_at.desc()).limit(_MAX_ROWS).all()
    lines = [
        f"- {_moment(n.created_at)}{'' if n.is_read else ' (unread)'}: {n.title}. {n.message}" for n in rows
    ]
    what = f"{total} alert{'' if total == 1 else 's'}"
    lead = _heading(total, f"You have {what}{dates.in_words(filters)}, {unread} unread")
    return _result(lead + "\n" + "\n".join(lines) + "\n", "notifications", what)


def _activity(lookup: Lookup, filters: dict, user):
    from app.extensions import db
    from app.models import AuditLog, EntityType, Order
    from app.rag.retrievers import area_scope

    q = dates.within(AuditLog.query, filters, AuditLog.created_at)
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
    about = f" for {filters['order_number']}" if filters.get("order_number") else dates.in_words(filters)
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


def _few(areas: set[str]) -> str:
    named, more = sorted(areas)[:3], len(areas) - 3
    if more > 0:
        return f"{', '.join(named)} and {_plural(more, 'more area')}"
    return " and ".join(filter(None, (", ".join(named[:-1]), named[-1])))


def _reassign(lookup: Lookup, filters: dict, user):
    """Orders worth moving now. The app only lets an order go to an active agent
    in its own area, so nothing else is ever suggested."""
    from app.models import Order, User
    from app.models.order import OrderStatus
    from app.models.user import UserRole

    if not user.is_manager:
        return "Only a manager can reassign orders. If you can't deliver one, tell your manager.", []

    active = User.query.filter(User.role == UserRole.AGENT, User.is_active.is_(True))
    waiting = Order.query.filter(Order.status.in_([OrderStatus.PENDING, OrderStatus.IN_TRANSIT]))
    if filters.get("area"):
        active, waiting = active.filter(User.area == filters["area"]), waiting.filter(Order.area == filters["area"])
    waiting = waiting.order_by(Order.deadline, Order.id).all()
    team = defaultdict(list)
    for agent in active.order_by(User.name):
        team[agent.area].append(agent)
    load = Counter(o.agent_id for o in waiting)
    before = dict(load)

    def has(agent) -> str:
        return f"{agent.name}, who has {_plural(before.get(agent.id, 0), 'open order')}"

    # Orders nobody can deliver come before evening out who has how many.
    asked = [o for o in waiting if "agent_ids" not in filters or o.agent_id in filters["agent_ids"]]
    cover = {area: {a.id for a in agents} for area, agents in team.items()}
    moves = []
    for o in sorted(asked, key=lambda o: o.agent_id in cover.get(o.area, {})):
        left_out, spare = o.agent_id not in cover.get(o.area, {}), min(team[o.area], key=lambda a: load[a.id], default=None)
        # An order on its way stays with whoever is carrying it.
        if not left_out and (o.status != OrderStatus.PENDING or load[o.agent_id] - load[spare.id] < 2):
            continue
        due = f"{o.order_number} ({o.area}, deadline {_day(o.deadline)}{', overdue' if _is_overdue(o) else ''})"
        holder = o.agent.name if o.agent else None
        if spare is None:
            moves.append(f"- {due}: no active agent covers {o.area}, so it needs one there first")
            continue
        now = "unassigned" if holder is None else f"{holder} can't take it" if left_out else f"{holder} has {before[o.agent_id]} open orders"
        moves.append(f"- {due}: {now}. Give it to {has(spare)}")
        load[o.agent_id] -= 1
        load[spare.id] += 1

    scope = analytics.scope_text(dates.undated(filters), user)
    rule = "An order can only go to an active agent in its own area."
    if moves:
        what = _plural(len(moves), "reassignment")
        return _result(
            _heading(len(moves), f"{what} to suggest{scope}, soonest deadline first") + "\n" + "\n".join(moves[:_MAX_ROWS]) + f"\n\n{rule}",
            "orders", f"{_plural(len(asked), 'open order')}{scope}",
        )
    if not asked:
        return _result(f"There are no open orders{scope} to reassign.", "orders", f"0 open orders{scope}")

    areas = {o.area for o in asked}
    alone = {area for area in areas if len(team[area]) == 1}
    # Someone still has too many, so all of theirs must be on their way.
    moving = {o.area for o in asked if load[o.agent_id] - min(load[a.id] for a in team[o.area]) >= 2}
    why = [rule]
    if alone:
        where = (
            f"{next(iter(areas))} has" if len(areas) == 1 else "every area with open orders has" if alone == areas
            else f"{len(alone)} of the {len(areas)} areas with open orders {'has' if len(alone) == 1 else 'have'}"
        )
        why = [f"{rule[:-1]}, and {where} only one."]
    if even := areas - alone - moving:
        why.append(f"In {_few(even)}, agents already have about the same number of open orders.")
    if moving:
        why.append(f"In {_few(moving)}, the orders that could have moved are already on their way.")
    busiest = sorted((a for area in areas for a in team[area] if load[a.id]), key=lambda a: (-load[a.id], a.name))[:3]
    names = ", ".join(f"{a.name} ({a.area}, {_plural(load[a.id], 'open order')})" for a in busiest)
    return _result(
        f"I have no reassignments to suggest{scope}. {' '.join(why)}\n\nBusiest now: {names}."
        + (" Where an area has only one agent, adding another would let them share the work." if alone else ""),
        "orders", f"{_plural(len(asked), 'open order')}{scope}",
    )
