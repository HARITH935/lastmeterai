"""
What people call an order's status, and the AI's decision about it.

The app saves five statuses and GO or NO-GO, but nobody keeps to those words: "not
delivered yet", "completed", "on the way", "rejected by the AI". Every answer reads
them here, so a word can't count in one place and be ignored in another.
"""

from __future__ import annotations

import re

NOUN = r"(?:orders?|deliver(?:y|ies)|packages?|parcels?)"

STATUSES = ("pending", "in_transit", "delivered", "failed", "postponed")
OPEN = "open"
FAILED_OR_POSTPONED = "failed or postponed"
UNDELIVERED = "undelivered"
_GROUPS = {OPEN: ("pending", "in_transit"), UNDELIVERED: tuple(s for s in STATUSES if s != "delivered")}

_NOT = r"(?:not|never|\w+n['’]?t)"
_BEEN = (
    rf"(?:(?:that|which|is|are|was|were|be|been|being|has|have|had|get|gets|got|still|already|now|yet|"
    rf"currently|running|marked|as|{_NOT})\s+)*"
)


def _said_of_orders(words: str) -> str:
    """Words that mean too many things to count unless said of an order."""
    return rf"{NOUN}\s+(?:(?:in|for|from)\s+\w+\s+(?:\w+\s+)?)?{_BEEN}({words})\b|\b({words})\s+{NOUN}"


def _any_case(words: str) -> re.Pattern:
    return re.compile(rf"\b(?:{words})\b", re.I)


# ── statuses ─────────────────────────────────────────────────────────────────

# Still to be delivered: "yet to be delivered", "must be delivered today", "what do
# I deliver first?". "Failed to be delivered" isn't.
TO_DELIVER_RE = _any_case(
    r"(?:(?<!failed )(?<!unable )(?<!able )to|must|should|will|can)\s+(?:be|get|have\s+been)\s+delivered"
    rf"|(?:left|yet|still|have|has|had|needs?|{NOUN}|what|anything)\s+to\s+deliver|needs?\s+deliver(?:y|ing)"
    rf"|(?:what|how\s+many|{NOUN})\s+(?:do|should|must|can|will)\s+(?:i|we)\s+(?:(?:still\s+)?(?:have|need)\s+to\s+)?deliver"
)
_COULD_NOT_RE = _any_case(r"(?:could\s*(?:n['’]?t|\s+not)|unable\s+to)\s+(?:be\s+|get\s+)?deliver(?:ed)?")
_FAILED_TO_RE = _any_case(r"fail\w*\s+to\s+(?:be\s+|get\s+)?deliver(?:ed)?")
# Which orders can't be delivered is a judgement, not something saved.
CANNOT_RE = _any_case(
    r"(?:(?:ca|wo|should)n['’]?t|cannot|(?:can|will|should|must)\s+not)\s+(?:be\s+|get\s+)?deliver(?:ed)?"
)

_STATUS_RES = {
    "pending": _any_case(rf"pending|{_said_of_orders('waiting')}"),
    "in_transit": _any_case(
        rf"in[-\s]transit|on\s+(?:the|its|their)\s+way|out\s+for\s+delivery|{_said_of_orders('dispatched|shipped')}"
    ),
    "delivered": _any_case(
        r"(?:un)?(delivered)|success(?:ful)?|did(?:n['’]?t)?\s+(?:\w+\s+){0,3}?(deliver)|or\s+(completed)|"
        + _said_of_orders("completed|finished|done")
    ),
    "failed": _any_case(rf"failed|failures?|unsuccessful|missed\s+{NOUN}"),
    "postponed": _any_case(r"postponed|rescheduled"),
}
_OPEN_RE = _any_case(r"open|active|remaining|outstanding")
_NOT_BEFORE_RE = re.compile(
    rf"\b{_NOT}\s+(?:(?:yet|been|be|get|got|being|even|actually|successfully|marked|as)\s+)*$"
    r"|\bun-?$|\bdidn['’]?t\s+(?:\w+\s+){1,3}$", re.I
)
_DID_NOT_HAPPEN_RE = re.compile(r"\b(deliver(?:y|ies)\s+)(?:did\s*n['’]?t|did\s+not|never)\s+(?:happen|go\s+through)\b", re.I)

# Words for an order that wasn't delivered that no status here stands for.
_NO_STATUS_RE = _any_case(
    rf"(cancel(?:l?ed|l?ations?|s)?)(?!\s+(?:my|the|this|an?|all|{NOUN})\b)|(cancell?ed)|"
    + _said_of_orders("returned|lost|damaged|stolen")
)


def _other_than(status: str) -> str:
    return UNDELIVERED if status == "delivered" else f"non-{status}"


def covers(status: str) -> tuple[str, ...]:
    """The app's own statuses a status from named_status stands for."""
    found = set()
    for name in status.split(" or "):
        found.update(
            _GROUPS.get(name) or ([s for s in STATUSES if s != name[4:]] if name.startswith("non-") else [name])
        )
    return tuple(s for s in STATUSES if s in found)


def named_status(question: str) -> str | None:
    """The status a question names: one of STATUSES, "open", "undelivered",
    "non-…", or several joined by " or ". covers() says which ones that is."""
    text = _DID_NOT_HAPPEN_RE.sub(r"\1not delivered", question)
    phrase = None
    for rx, status in ((_COULD_NOT_RE, FAILED_OR_POSTPONED), (_FAILED_TO_RE, "failed"), (TO_DELIVER_RE, OPEN)):
        text, hits = rx.subn(" ", text)
        phrase = phrase or (status if hits else None)
    named = []
    for status, rx in _STATUS_RES.items():
        for match in rx.finditer(text):
            start = match.start(match.lastindex or 0)
            name = _other_than(status) if _NOT_BEFORE_RE.search(text[max(0, start - 60):start]) else status
            if name not in named:
                named.append(name)
    if named or phrase:
        return " or ".join(named) or phrase
    if _OPEN_RE.search(text) and re.search(rf"\b{NOUN}\b", text, re.I):
        return OPEN
    return FAILED_OR_POSTPONED if no_such_status(question) else None


def no_such_status(question: str) -> str | None:
    """The word for a status the app doesn't have, such as "cancelled"."""
    match = _NO_STATUS_RE.search(question)
    return match.group(match.lastindex).lower() if match else None


# ── other things that are true of an order ───────────────────────────────────

_STATE_RES = {
    "urgent": _any_case("urgent|priority"),
    "overdue": _any_case(
        rf"overdue|(?:past|missed)\s+(?:the\s+|their\s+)?deadlines?|{_said_of_orders('late|delayed')}"
    ),
    "unassigned": _any_case(r"unassigned|(?:no|without\s+an?)\s+agent|not\s+(?:yet\s+)?(?:been\s+)?assigned"),
}


def named_state(question: str) -> str | None:
    return next((state for state, rx in _STATE_RES.items() if rx.search(question)), None)


_ON_TIME_RE = _any_case(
    r"(?:delivered|arrived|delivery)\s+(?:\w+\s+)?(on[-\s]time|in\s+time|late|early)|(on[-\s]time)\s+deliver(?:y|ies)"
)


def on_time(question: str) -> str | None:
    """"On time" or "late", said of deliveries made. The app doesn't save when that was."""
    match = _ON_TIME_RE.search(question)
    return match.group(match.lastindex).lower() if match else None


# ── the AI's decision ────────────────────────────────────────────────────────

_AI = r"(?:the\s+)?(?:ai|model|system|app)"
_NO_GO = r"no[-\s]?gos?"
_NO_GO_RE = _any_case(_NO_GO)
# The decision, not the verb in "how many orders go to Adyar?".
_GO_RE = re.compile(
    r"(?<!NO)(?<!NO[-\s])\bGOs?\b"
    rf"|(?i:(?<!no)(?<!no[-\s])\b(?:gos\b|go\s+(?:{NOUN}|decisions?|calls?|rate|ones)\b))"
    r"|(?i:\b(?:marked|rated|labell?ed|flagged|judged|says?|said|are|were|as|a)\s+go\b"
    r"(?!\s+(?:to|for|by|in|into|on|out|through|back|ahead|with|wrong|there|now)\b))"
)
_JOIN = r"(?:\s+\w+){0,4}?\s*(?:/|,|&|\b(?:and|or|vs|versus|than|compared\s+(?:to|with))\b\.?)\s*(?:the\s+|how\s+many\s+)?"
_GO_WORD = r"\bgos?\b(?!\s+(?:to|for|in|on)\s+\w)"
_GO_WORD_RE = _any_case(_GO_WORD)
_BOTH_RE = re.compile(rf"{_GO_WORD}{_JOIN}{_NO_GO}\b|\b{_NO_GO}{_JOIN}{_GO_WORD}", re.I)
_COMPARE_RE = _any_case(r"compar\w*")
_REJECT = r"(?:reject|refus|flag|block|declin|den(?:y|ied)|disapprov|turn\w*\s+down)\w*"
_APPROVE = r"(?:approv\w*|accept(?:ed|s)?|cleared)"
_REJECTED_RE = _any_case(
    rf"(?:{_REJECT}|{_NOT}\s+(?:been\s+|be\s+)?{_APPROVE})\s+by\s+{_AI}"
    rf"|{_AI}\s+(?:has\s+|had\s+|have\s+)?(?:{_REJECT}|(?:\w+\s+)?{_NOT}\s+{_APPROVE})"
    r"|flagged(?!\s+(?:as\s+)?urgent)"
)
_APPROVED_RE = _any_case(rf"{_APPROVE}\s+by\s+{_AI}|{_AI}\s+(?:has\s+|had\s+|have\s+)?{_APPROVE}")
_RISK_RE = _any_case(r"(high|medium|low)[-\s]risk")


def compares_decisions(question: str) -> bool:
    """Asks about GO and NO-GO side by side."""
    if _BOTH_RE.search(question):
        return True
    rest, no_gos = _NO_GO_RE.subn("/", question)
    return bool(no_gos and _COMPARE_RE.search(question) and _GO_WORD_RE.search(rest))


def named_decision(question: str) -> str | None:
    """"GO" or "NO-GO", when a question is about one of the two."""
    if question.isupper():
        question = question.lower()
    if compares_decisions(question):
        return None
    if _NO_GO_RE.search(question):
        return "NO-GO"
    if _GO_RE.search(question):
        return "GO"
    return "NO-GO" if _REJECTED_RE.search(question) else "GO" if _APPROVED_RE.search(question) else None


def named_risk(question: str) -> str | None:
    match = _RISK_RE.search(question)
    return match.group(1).lower() if match else None
