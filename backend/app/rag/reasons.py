"""
Why orders failed or were postponed.

The only record of that is the reason typed when it happened, and nobody words it
the same way twice. Each kind of reason below is a set of wordings, used to read
questions as well as saved reasons, so "nobody was home" finds the orders saved
as "Customer not available".

The rules that pick a database query know nothing of reasons: "how many orders
failed because of traffic?" counted every failed order. narrow() holds a query to
the reasons, or the weather, its question names, or says that can't be done. Both
chats use it, so they agree on what a question means.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, replace
from functools import lru_cache

from app.rag import analytics, weather, wording
from app.rag.analytics import Plan
from app.rag.records import Lookup
from app.rag.wording import NOUN

STOPPED = ("failed", "postponed")  # the statuses saved with a reason
UNKNOWN = ("unknown",)             # a cause was given, but it is no kind known here

# ── the kinds of reason ──────────────────────────────────────────────────────

_NOT = r"(?:not|never|cannot|(?:is|are|was|were|do|does|did|could|would|has|had|ca|wo)n'?t)"
_AUX = r"(?:(?:who|that|is|are|was|were|be|been|has|have|had|do|does|did|will|would|then|already|later|also|just)\s+)*"
_CUSTOMER = r"(?:customers?|cust|clients?|recipients?|receivers?|residents?)"
_THEY = rf"(?:{_CUSTOMER}|contact person|they|he|she)"
_NOBODY = r"(?:no\s?body|no[\s-]?one)"
_HERE = r"(?:available|reachable|home|there|present|around|in\s+(?:the\s+)?(?:house|town|station|office))"
_PLACE = r"(?:address|location|landmark|(?:house|building|flat|street|door)(?:\s?(?:no|number))?|pin\s?code)"
_ROAD = r"(?:roads?|routes?|streets?|bridges?|highways?|lanes?)"
_SHUT = r"(?:block\w*|clos(?:ed|ure)|shut|jammed|congested|dug)"

_TRAFFIC = (
    rf"traffic|jams?|congestion|gridlock|{_ROAD}\s+{_AUX}{_SHUT}|{_SHUT}\s+{_ROAD}"
    r"|road\s?(?:blocks?|blockages?|works?)|barricad\w*|stuck\s+on\s+the\s+road"
)
_AWAY = (
    rf"{_THEY}(?:'s)?\s+{_AUX}(?:{_NOT}\s+(?:\w+\s+){{0,2}}?(?:{_HERE}|in\b|answer\w*|respond\w*|pick\w*|open\w*|attend\w*|found)"
    rf"|unavailable|unreachable|absent|away|asleep|sleeping|busy|(?:(?:gone|went|stepped)\s+)?out\b(?!\s+for\b))"
    rf"|{_NOBODY}\s+(?:\w+\s+){{0,3}}?(?:{_HERE}|answer\w*|respond\w*|open\w*|receive|collect|house|address)"
    rf"|(?:unavailable|unreachable|absent)\s+{_CUSTOMER}|{_CUSTOMER}(?:'s)?\s+(?:absence|unavailability)"
    rf"|{_NOT}\s+(?:\w+\s+)?home|(?:phone|mobile)\s+{_AUX}(?:switched\s+)?off|switched\s+off"
    rf"|(?:door|house|home|gate|flat|shop|office)\s+{_AUX}(?:locked|closed|shut)"
)
_REFUSED = (
    rf"(?:refus|reject)\w*|{_THEY}\s+{_AUX}(?:declin\w*|cancel\w*|denied|{_NOT}\s+(?:\w+\s+)?(?:accept|want|need|take|interested)\w*)"
    rf"|(?:declin|cancel)\w*\s+by\s+(?:the\s+|an?\s+)?{_CUSTOMER}|declined\s+(?:the\s+)?{NOUN}"
)
_ADDRESS = (
    rf"(?:wrong|incorrect|invalid|incomplete|unclear|bad|missing|fake|false|old|improper|insufficient|no|{_NOT}\s+(?:correct|clear|proper))"
    rf"\s+(?:\w+\s+){{0,2}}?{_PLACE}"
    rf"|{_PLACE}\s+{_AUX}(?:{_NOT}\s+(?:\w+\s+)?(?:found|find|traceable|correct|clear|exist\w*|match\w*|valid|complete|proper)"
    r"|wrong|incorrect|invalid|incomplete|unclear|unreadable|missing|changed|mismatch\w*|issues?|problems?|errors?|mistakes?)"
    rf"|(?:{_NOT}|unable\s+to)\s+(?:\w+\s+){{0,2}}?(?:find|found|locate|trace)\s+(?:\w+\s+){{0,2}}?(?:{_PLACE}|place|destination)"
    rf"|{_CUSTOMER}\s+{_AUX}(?:moved|shifted)"
)
# These say too little in a question, but are clear where a reason is expected.
_TRAFFIC_TYPED = (
    r"accidents?|construction|convoy|diversions?|diverted|detours?|procession|rall(?:y|ies)|vip\s+movement|bridge\s+collapse"
)
_AWAY_TYPED = (
    rf"{_NOT}\s+(?:\w+\s+){{0,2}}?{_HERE}|unavailable|unreachable|absent|{_NOBODY}|out\s+of\s+(?:town|station|city)"
    r"|(?:no|not)\s+(?:answer\w*|respon\w*|repl(?:y|ied|ying))|\w+n'?t\s+(?:answer|respond|reply)"
    rf"|{_NOT}\s+(?:pick|lift|attend|answer)\w*\s+(?:\w+\s+){{0,2}}?(?:calls?|phone|mobile)|unanswered"
    rf"|{_CUSTOMER}\b[^.,;]*\b{_NOT}\s+(?:pick|lift|attend|answer|respond|open)\w*"
    rf"|{_CUSTOMER}\s+{_AUX}(?:at\s+work|in\s+(?:\w+\s+)?(?:office|meeting|hospital)|travell?ing|on\s+(?:leave|vacation|holiday))"
    rf"|(?:none|not)\s+{_AUX}at\s+(?:the\s+)?(?:home|address|location)|gone\s+out"
    # "Could not reach customer due to a breakdown" is about the breakdown.
    rf"|(?:{_NOT}|unable\s+to)\s+(?:able\s+to\s+)?(?:reach|contact|find)\s+(?:the\s+)?{_CUSTOMER}\b(?!\s+(?:house|home|address|place))(?!.*\b(?:because|due\s+to)\b)"
)
_REFUSED_TYPED = (
    rf"declin\w*|{_NOT}\s+(?:accept|interest|want|need)\w*|denied|chang\w*\s+(?:\w+\s+)?mind"
    rf"|(?:{_CUSTOMER}\b[^.,;]*|(?:ask|want|request)\w*\s+(?:to\s+|for\s+)?)\bcancel\w*"
)
_ADDRESS_TYPED = r"different\s+(?:address|location)|chang\w+\s+(?:\w+\s+)?(?:address|location)"


def _words(pattern: str) -> re.Pattern:
    return re.compile(rf"\b(?:{pattern})\b")


@dataclass(frozen=True)
class Reason:
    name: str                        # "<name> is the saved reason for 3 of 20 failed orders"
    because: str
    asked: re.Pattern                # names it anywhere in a question
    typed: re.Pattern | None = None  # names it in a saved reason, or after "because"
    factor: str | None = None        # the AI's own factor for it, where there is one


REASONS = {
    "weather": Reason("Bad weather, such as rain,", "because of bad weather", weather.WORDS_RE, factor="weather risk"),
    "traffic": Reason("Traffic or a blocked road", "because of traffic or a blocked road",
                      _words(_TRAFFIC), _words(_TRAFFIC_TYPED), "traffic impact"),
    "away": Reason("The customer not being available", "because the customer was not available",
                   _words(_AWAY), _words(_AWAY_TYPED)),
    "refused": Reason("The customer refusing or cancelling", "because the customer refused or cancelled",
                      _words(_REFUSED), _words(_REFUSED_TYPED)),
    "address": Reason("An address problem", "because of an address problem", _words(_ADDRESS), _words(_ADDRESS_TYPED)),
}

# "Parking not available", "payment declined" and "rejected by the AI" aren't
# about the customer. "Package refused" is, but "package not available" isn't.
_OTHERS = (
    r"(?:agents?|drivers?|riders?|managers?|dispatchers?|staff|management|we|i|security|guards?|watchm[ae]n|"
    r"ai|systems?|models?|apps?|payments?|cards?|upi|entry|access|permission)"
)
_THINGS = (
    r"(?:vehicles?|bikes?|vans?|trucks?|stocks?|items?|products?|packages?|parcels?|slots?|parking|lifts?|elevators?|"
    r"networks?|signals?|cash|change|fuel|petrol|chargers?|pass(?:es)?|otps?)"
)
_TURNED_DOWN = r"(?:refus|reject|declin|cancel|denied)\w*"
_NOT_THE_CUSTOMER_RE = _words(
    rf"(?:{_OTHERS}|{_THINGS})\s+{_AUX}(?:{_NOT}\s+(?:\w+\s+)?{_HERE}|unavailable|unreachable|absent)"
    rf"|{_OTHERS}\s+{_AUX}{_TURNED_DOWN}|{_TURNED_DOWN}\s+by\s+(?:the\s+|an?\s+|my\s+|our\s+)?{_OTHERS}"
)
# Near misses of these are read as them: "trafic", "adress", "avaliable".
_SPELLINGS = (
    "traffic", "customer", "customers", "available", "unavailable", "reachable", "unreachable",
    "address", "refused", "rejected", "because", "unreadable",  # not "unreachable"
)
# Matching slows with the square of the length, and nothing else limits what
# people type: one huge reason would hold up the whole server.
_MAX_CHARS = 1000


@lru_cache(maxsize=4096)
def _spelled(text: str) -> str:
    def right(match):
        word = match.group()
        return word if word in _SPELLINGS else next(iter(difflib.get_close_matches(word, _SPELLINGS, 1, 0.85)), word)

    return re.sub(r"[a-z]{5,}", right, text[:_MAX_CHARS].lower().replace("’", "'"))


@lru_cache(maxsize=4096)
def kinds_saved(reason: str | None) -> frozenset[str]:
    """The kinds of reason a saved one belongs to. People type these freely, so
    they are matched by word: the failure-reason classifier takes wordings it has
    never seen, like "phone switched off", for weather."""
    text = _NOT_THE_CUSTOMER_RE.sub(" ", _spelled(reason or ""))
    return frozenset(
        kind for kind, r in REASONS.items() if r.asked.search(text) or (r.typed and r.typed.search(text))
    )


def saved_as(kinds: tuple[str, ...]) -> list[str]:
    """Every saved reason, as typed, that is of one of these kinds."""
    from app.extensions import db
    from app.models import Order

    return [r for (r,) in db.session.query(Order.failure_reason).distinct() if kinds_saved(r) & set(kinds)]


def because(kinds: tuple[str, ...]) -> str:
    return " or ".join(REASONS[kind].because for kind in kinds)


def factors(kinds: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(REASONS[kind].factor for kind in kinds if REASONS[kind].factor)


# ── what a question names ────────────────────────────────────────────────────

_BECAUSE_RE = re.compile(
    # "Because I need to call them" is why it's asked, not why anything failed.
    r"\b(?:because(?:\s+of)?(?!\s+(?:i|we)\s+(?:want|need|plan|have\s+to|would\s+like)\b)|be?co[sz]|bco?z|c[ou]z|due\s+to(?!\s+(?:be|get|go|arrive|reach)\b)|caus\w+(?:\s+by)?|"
    r"owing\s+to|on\s+account\s+of|with\s+(?:the\s+)?reason|reason\s+(?:is|was|being))\b"
)
# "Because of the customer" says no more than who; "because the customer asked to
# reschedule" gives a reason, though no kind known here.
_VAGUE = tuple(
    (re.compile(
        rf"^\s*(?:of\s+)?(?:the\s+|an?\s+)?{who}(?:\s+(?:issues?|problems?|reasons?|side|faults?|mistakes?|conditions?)){{0,2}}"
        r"\s*(?:$|[?.!,]|(?:in|on|at|for|this|last|today|yesterday|how|what|which|show)\b)"
    ), kinds)
    for who, kinds in ((r"(?:address|location|pin\s?code)", ("address",)), (_ROAD, ("traffic",)), (_CUSTOMER, ("away", "refused")))
)

_WHY_RE = re.compile(r"\b(?:why|reasons?|causes?|what\s+(?:(?:is|are|has|was)\s+)?caus\w+)\b")
_FAILURE = r"(?:fail|cancel|postpon|delay)\w*"
_FAILURE_REASON_RE = re.compile(
    rf"\b(?:{_FAILURE}\s+(?:\w+\s+)?(?:reasons?|causes?)|(?:reasons?|caus\w+)\s+(?:(?:for|of|behind)\s+)?(?:\w+\s+){{0,2}}{_FAILURE})\b"
)
_EXCEPT_RE = re.compile(r"\b(?:other\s+than|except|excluding|apart\s+from|besides|not\s+(?:because|due\s+to))\b")
_HARMED_RE = re.compile(r"\b(?:affect\w*|impact\w*|hit|hurt\w*|lost|lose|losing|disrupt\w*|stopped|stuck|missed)\b")
_MONEY_RE = re.compile(r"\b(?:revenue|money|rupees|worth|value|how much)\b|₹")
_FUTURE_RE = re.compile(r"\b(?:will|would|might|going to (?:be|rain|fail|delay|affect|stop|hit|hurt))\b")
_NOT_RECORDS_RE = re.compile(r"\b(?:why|similar|past|previous|history|if|must|need|advice|tips?)\b")
# "Orders delayed by rain", but not "customer refused the package".
_OPENS_WITH_ORDERS_RE = re.compile(r"^\W*(?:[\w'-]+\s+){0,3}?(?:orders|deliveries|packages|parcels)\b")
_WHO_DID_RE = re.compile(rf"^\W*who\s+(?:all\s+)?{_TURNED_DOWN}|\bcustomers?\s+(?:who|that)\b")

# Weather and traffic can be the setting of a question instead of a reason in
# it: "how is Ravi doing in the rain?", "it's raining, show my orders".
_SETTINGS = {"weather", "traffic"}
_SETTING_WORDS = rf"(?:{weather.WORDS}|{_TRAFFIC})"
_BY_RE = re.compile(rf"\b(?:\w+(?:ed|it)\s+by|from|to)\s+{weather.BEFORE}{_SETTING_WORDS}\b")
_DURING_RE = re.compile(rf"\b(?:in|during|when|while|on|under|through)\s+{weather.BEFORE}{_SETTING_WORDS}\b")
_BESIDE_RE = re.compile(rf"\b{_SETTING_WORDS}[\s-]+(?:\w+\s+)?(?:{NOUN}|no[-\s]?gos?|decisions?)\b")


@lru_cache(maxsize=1024)
def named(question: str) -> tuple[str, ...]:
    """The kinds of reason a question names, in the order of REASONS."""
    text = _NOT_THE_CUSTOMER_RE.sub(" ", _spelled(question))
    cause = _BECAUSE_RE.search(text)
    clause = text[cause.end():] if cause else ""
    kinds = kinds_saved(clause) | {kind for kind, r in REASONS.items() if r.asked.search(text)}
    if weather.kind(text) == "clear":
        kinds -= {"weather"}
    if not kinds and cause and analytics.mentions_failure(text):
        kinds = next((vague for rx, vague in _VAGUE if rx.search(clause)), ())
    return tuple(kind for kind in REASONS if kind in kinds)


def gives_cause(text: str) -> bool:
    """Names a reason, or says "because …" of one that is no kind known here."""
    return bool(named(text) or _BECAUSE_RE.search(_spelled(text)))


# ── holding a query to what its question names ───────────────────────────────

def narrow(plan, question: str, filters: dict):
    """Hold a query to the reasons or the weather its question names, or say that
    can't be done. A plan returned unchanged leaves them out; see overlooked()."""
    if filters.get("order_number"):
        return plan
    question = _spelled(question)
    kinds, sky = named(question), weather.kind(question)
    if not (kinds or sky):
        return _every_reason(plan, question, filters)

    during, beside = _DURING_RE.search(question), _BESIDE_RE.search(question)
    caused = bool(set(kinds) - _SETTINGS) or bool(kinds) and (
        analytics.mentions_failure(question)
        or any(rx.search(question) for rx in (_BECAUSE_RE, _BY_RE, _HARMED_RE))
    )
    if caused and _EXCEPT_RE.search(question) and not analytics.mentions_decisions(question):
        return Plan("count", "orders", _status(question), "failure_reason")
    unrecorded = Plan("unrecorded", "orders", weather=sky, reasons=() if sky else kinds)
    if plan is None:
        if caused:
            return _unmatched(question, kinds)
        return unrecorded if during and analytics.ranks(question) and analytics.named_group(question) else None
    if isinstance(plan, Lookup) and plan.kind != "orders":
        return plan
    if isinstance(plan, Lookup) and not plan.status and (filters.get("decision") or filters.get("risk_level")):
        return None  # "orders flagged for rain" are in the decision log, with what the AI held against them

    if isinstance(plan, Plan) and plan.subject == "decisions":
        if kinds and ((plan.metric == "factors" and not during) or (caused and not plan.group)):
            return Plan("factors", "decisions", reasons=kinds)
        return replace(plan, weather=sky) if sky and (caused or during or beside) else plan

    if caused or (kinds and beside and not during):
        return _held(plan, question, kinds)
    if during or (isinstance(plan, Plan) and plan.metric in ("performance", "avg_rating")):
        return unrecorded
    return plan


def _held(plan, question: str, kinds: tuple[str, ...]):
    status = plan.status if plan.status in STOPPED else _status(question)
    # An order that was stopped can't be overdue: "delayed" by rain means stopped by it.
    also = {"state": plan.state if plan.state != "overdue" else None, "by_deadline": plan.by_deadline, "reasons": kinds}
    if isinstance(plan, Plan) or (plan.state == "overdue" and analytics.counts(question)):
        # "Which agent has the most customer-not-available failures" ranks agents.
        return Plan(_measure(question), "orders", status, _group(question) or getattr(plan, "group", None), **also)
    if analytics.asks_what_to_do(question) or _FUTURE_RE.search(question):
        return None  # "will traffic delay my orders?" isn't about any that were
    return Lookup("orders", status, **also)


def _status(question: str) -> str | None:
    stems = [status for status, stem in (("failed", "fail"), ("postponed", "postpon")) if re.search(rf"\b{stem}", question)]
    return stems[0] if len(stems) == 1 else None


def _group(question: str) -> str | None:
    # "Cancelled by customers" says who did it, not how to split the count.
    return analytics.named_group(re.sub(rf"\b(?:refus|reject|declin|cancel)\w*\s+by\s+{_CUSTOMER}\b", " ", question))


def _measure(question: str) -> str:
    return "payment_total" if _MONEY_RE.search(question) and "how many" not in question else "count"


def _unmatched(question: str, kinds: tuple[str, ...]):
    """The query for a question about orders that were stopped whose wording no
    general rule knows: "orders delayed by rain", "which area is most affected?"."""
    if (
        analytics.is_policy_question(question) or analytics.asks_what_to_do(question)
        or analytics.mentions_decisions(question) or _FUTURE_RE.search(question) or _NOT_RECORDS_RE.search(question)
    ):
        return None
    status, group = _status(question), _group(question)
    counts, measure = analytics.counts(question), _measure(question)
    if (_OPENS_WITH_ORDERS_RE.search(question) or _WHO_DID_RE.search(question)) and not (group or counts):
        return Lookup("orders", status, reasons=kinds)
    # What a customer did is often described to ask for advice, so more has to
    # show that it's the orders being asked about.
    if (
        group or counts or measure == "payment_total" or len(kinds) > 1
        or analytics.mentions_failure(question) or re.search(r"\bany\b", question)
        or (set(kinds) <= _SETTINGS and re.search(rf"\b{NOUN}\b", question))
    ):
        return Plan(measure, "orders", status, group, reasons=kinds)
    return None


def _every_reason(plan, question: str, filters: dict):
    """All the saved reasons, for "why do orders fail?", for "how many were
    cancelled?" when the app has no such status, and for a cause of no known
    kind, which would otherwise be left out without a word."""
    cause = _BECAUSE_RE.search(question)
    if isinstance(plan, Plan) and not plan.group:
        if cause and plan.subject == "decisions":
            return Plan("factors", "decisions")
        if not cause and plan.metric == "count" and plan.subject == "orders" and wording.no_such_status(question):
            return replace(plan, group="failure_reason")
    if not analytics.mentions_failure(question):
        return plan
    about_orders = plan is None or (plan.kind == "orders" if isinstance(plan, Lookup) else plan.subject == "orders")
    if about_orders and _asks_why(question, filters):
        return Plan("count", "orders", _status(question), "failure_reason")
    if about_orders and cause and plan is not None and plan.status not in ("pending", "in_transit"):
        return Plan("count", "orders", group="failure_reason", reasons=UNKNOWN)
    return plan


def _asks_why(question: str, filters: dict) -> bool:
    about = re.search(rf"\b{NOUN}\b", question) or any(filters.get(key) for key in ("area", "agent_ids", "customer"))
    return bool(
        (_WHY_RE.search(question) and about or _FAILURE_REASON_RE.search(question))
        and not (
            analytics.is_policy_question(question) or analytics.asks_what_to_do(question)
            or (analytics.mentions_decisions(question) and not filters.get("decision")) or analytics.named_group(question)
            or _FUTURE_RE.search(question) or re.search(r"\b(?:similar|past|previous|history|if|must|need)\b", question)
        )
    )


def follow_up(plan, question: str, filters: dict):
    """An earlier question's query, held to what a follow-up names instead."""
    kinds = named(question)
    if plan is None:
        return None
    if kinds and plan.reasons:
        return replace(plan, reasons=kinds)
    if set(kinds) - {"weather"} and getattr(plan, "metric", None) == "weather":
        return Plan("count", "orders", reasons=kinds)
    if plan.status in (*STOPPED, wording.FAILED_OR_POSTPONED, wording.UNDELIVERED) and _WHY_RE.search(question.lower()):
        status = plan.status if plan.status in STOPPED else None
        return Plan("count", "orders", status, "failure_reason", state=plan.state, by_deadline=plan.by_deadline)
    return narrow(plan, question, filters)


def covered(plan) -> tuple[str, ...]:
    """The kinds of reason an answer takes into account."""
    if getattr(plan, "group", None) == "failure_reason":
        return tuple(REASONS)
    return plan.reasons or (("weather",) if getattr(plan, "weather", None) else ())


# ── what an answer has to admit ──────────────────────────────────────────────

def unrecorded(plan: Plan) -> str:
    what, reason, example = ("weather", "bad weather", "rain") if plan.weather else ("traffic", "traffic", "traffic")
    return (
        f"I can't tell that, because the app doesn't save what the {what} was during a delivery. It does save "
        f"{reason} as the reason an order failed or was postponed, so you can ask \"which orders were postponed "
        f"because of {example}?\""
    )


def overlooked(plan, question: str, filters: dict) -> str | None:
    """A note for an answer that leaves out something its question names."""
    if filters.get("order_number") or getattr(plan, "metric", None) in ("weather", "unrecorded"):
        return None
    about_orders = isinstance(plan, Plan) or plan.kind == "orders"
    timing = wording.on_time(question)
    if timing and about_orders and plan.state != "overdue":
        return f'This doesn\'t take "{timing}" into account, because the app doesn\'t save when an order was delivered.'
    others = set(named(question)) - set(covered(plan)) - {"weather"}
    if weather.mentioned(question) and "weather" not in covered(plan):
        left_out = "the weather"
    elif others and about_orders:
        left_out = "traffic" if others == {"traffic"} else "the reason"
    else:
        return None
    return f"This doesn't take {left_out} into account."
