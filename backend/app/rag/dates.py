"""
Dates in a question, read as the days they cover.

A question about deadlines looks ahead ("due on Friday" is the coming one) and
counts days in India, which is how deadlines are shown. Any other looks back, on
the server's days, so that its numbers match the dashboard. Overdue orders are
in between: they look back, by deadline.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone

from app.rag import wording

IST = timezone(timedelta(hours=5, minutes=30))

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

# "Due to arrive today" is a deadline; "failed due to traffic" isn't.
DUE = r"due(?!\s+to\b(?!\s+(?:be|get|go|arrive|reach)\b))"
_DEADLINE_RE = re.compile(
    rf"\b(?:{DUE}|deadlines?|scheduled|expected|arriv(?:e|ing)|tom+or+ow|coming|"
    r"next\s+(?:\d+\s+)?(?:days?|weeks?|months?|weekend|\w+day))\b", re.I
)
# "My deliveries today" and "how many orders do I have today?" are the ones to
# make today, unless they're said to be over.
_I_HAVE = r"(?:do\s+i\s+have|have\s+i\s+got)"
_MINE_RE = re.compile(
    r"\b(?:my|our|today['’]?s|pending|remaining)\s+deliveries\b"
    rf"|\b{wording.NOUN}\s+{_I_HAVE}\b|\b{_I_HAVE}\s+(?:\w+\s+){{0,2}}?{wording.NOUN}\b", re.I
)

_MONTH = (
    r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may(?!\s+(?:be|not|fail|get|have|need|take)\b)|june?|july?|"
    r"aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
# "May" and "march" are ordinary words too, so on their own they need an "in".
_CLEAR_MONTH = r"(january|february|april|june|july|august|september|october|november|december)"
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
_YEAR = r"(?:,?\s+(\d{4}))?"
_TO = r"\s*(?:-|–|to|and|&|until|till)\s*"


def _month(year: int, month: int) -> tuple[date, date]:
    first = date(year, month, 1)
    return first, (first + timedelta(days=31)).replace(day=1) - timedelta(days=1)


def _dated(day: str, month: str, year: str | None, today: date) -> date | None:
    """The date written, or None for a 31 February. Without a year it's the one
    closest to today: in late December, "5 January" is next month's."""
    number = int(month) if month.isdigit() else _MONTHS.index(month[:3]) + 1
    years = [int(year) % 2000 + 2000] if year else [today.year - 1, today.year, today.year + 1]
    try:
        return min((date(y, number, int(day)) for y in years), key=lambda d: abs(d - today))
    except ValueError:
        return None


def _span(first: date | None, last: date | None) -> tuple[date, date] | None:
    return (min(first, last), max(first, last)) if first and last else None


def _one(day: date | None) -> tuple[date, date] | None:
    return (day, day) if day else None


def _period(which: str, unit: str, today: date, ahead: bool) -> tuple[date, date]:
    if which == "past":
        return today - timedelta(days={"week": 6, "month": 29, "year": 364}.get(unit, 6)), today
    step = {"last": -1, "previous": -1, "next": 1, "coming": 1}.get(which, 0)
    if unit == "year":
        first, last = date(today.year + step, 1, 1), date(today.year + step, 12, 31)
    elif unit == "month":
        months = today.year * 12 + today.month - 1 + step
        first, last = _month(months // 12, months % 12 + 1)
    else:
        monday = today - timedelta(days=today.weekday()) + timedelta(weeks=step)
        first, last = monday + timedelta(days=5 if unit == "weekend" else 0), monday + timedelta(days=6)
    # Looking back, "this week" ends today.
    return first, (last if ahead or first > today else min(last, today))


def _rolling(which: str, count: str, unit: str, today: date) -> tuple[date, date]:
    days = max(int(count), 1) * {"day": 1, "week": 7, "month": 30}[unit]
    # Counting today, so "last 7 days" is a week and not eight days.
    return (today, today + timedelta(days=days)) if which == "next" else (today - timedelta(days=days - 1), today)


def _weekday(which: str | None, name: str, today: date, ahead: bool) -> date:
    """"Tuesday" is the last one before today, or the coming one for a deadline."""
    to_go = (_WEEKDAYS.index(name) - today.weekday()) % 7
    if which == "next" or (ahead and which != "last"):
        return today + timedelta(days=to_go or (7 if which == "next" else 0))
    return today - timedelta(days=7 - to_go)


def _named_month(name: str, today: date, ahead: bool) -> tuple[date, date]:
    month = _MONTHS.index(name[:3]) + 1
    step = 1 if ahead and month < today.month else -1 if not ahead and month > today.month else 0
    return _month(today.year + step, month)


# Tried in this order, each on what the ones before it left: "24 to 26 December"
# mustn't also be read as the 26th alone. Each is given what its groups matched,
# today, and whether the question looks ahead.
_RULES = tuple((re.compile(rf"\b(?:{pattern})", re.I), read) for pattern, read in (
    (r"day\s+after\s+tom+or+ow", lambda g, t, a: _one(t + timedelta(days=2))),
    (r"day\s+before\s+yesterday", lambda g, t, a: _one(t - timedelta(days=2))),
    (rf"{_DAY}{_TO}{_DAY}\s+(?:of\s+)?{_MONTH}\b{_YEAR}",
     lambda g, t, a: _span(_dated(g[0], g[2], g[3], t), _dated(g[1], g[2], g[3], t))),
    (rf"{_MONTH}\s+{_DAY}{_TO}{_DAY}\b{_YEAR}",
     lambda g, t, a: _span(_dated(g[1], g[0], g[3], t), _dated(g[2], g[0], g[3], t))),
    (rf"{_DAY}\s+(?:of\s+)?{_MONTH}\b{_YEAR}", lambda g, t, a: _one(_dated(g[0], g[1], g[2], t))),
    (rf"{_MONTH}\s+{_DAY}\b{_YEAR}", lambda g, t, a: _one(_dated(g[1], g[0], g[2], t))),
    (r"(\d{4})-(\d{1,2})-(\d{1,2})\b", lambda g, t, a: _one(_dated(g[2], g[1], g[0], t))),
    (r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})\b", lambda g, t, a: _one(_dated(g[0], g[1], g[2], t))),
    (r"(last|past|previous|next)\s+(\d{1,3})\s+(day|week|month)s?\b", lambda g, t, a: _rolling(g[0], g[1], g[2], t)),
    (r"(this|last|past|previous|next|coming)\s+(weekend|week|month|year)", lambda g, t, a: _period(g[0], g[1], t, a)),
    (r"today", lambda g, t, a: _one(t)),
    (r"tom+or+ow", lambda g, t, a: _one(t + timedelta(days=1))),
    (r"yesterday", lambda g, t, a: _one(t - timedelta(days=1))),
    (rf"(?:(last|this|next|coming)\s+)?({'|'.join(_WEEKDAYS)})", lambda g, t, a: _one(_weekday(g[0], g[1], t, a))),
    (rf"(?:in|during|for|of)\s+{_MONTH}\b|{_CLEAR_MONTH}\b", lambda g, t, a: _named_month(g[0] or g[1], t, a)),
))
_LEAD_RE = re.compile(r"\b(since|after|before|by|until|till|up\s?to)\s+(?:the\s+)?$", re.I)


def _found(question: str, today: date, ahead: bool) -> list[tuple[int, int, date, date]]:
    """(start, end, first day, last day) of each date in the question, in order."""
    found, text = [], question
    for rx, read in _RULES:
        for m in list(rx.finditer(text)):
            days = read([g and g.lower() for g in m.groups()], today, ahead)
            if days:
                found.append((m.start(), m.end(), *days))
            text = text[:m.start()] + " " * (m.end() - m.start()) + text[m.end():]
    return sorted(found)


def _about_deadlines(question: str) -> bool:
    if _DEADLINE_RE.search(question) or wording.TO_DELIVER_RE.search(question):
        return True
    said = wording.covers(wording.named_status(question) or wording.OPEN)
    return bool(_MINE_RE.search(question)) and set(said) <= set(wording.covers(wording.OPEN))


def extract(question: str, today: date | None = None) -> dict[str, str]:
    """date_from and date_to for the dates a question names. "Since Monday" has
    no date_to and "due by Friday" no date_from."""
    deadline = _about_deadlines(question)
    indian_days = deadline or wording.named_state(question) == "overdue"
    today = today or (datetime.now(IST).date() if indian_days else date.today())
    found = _found(question, today, deadline and not re.search(r"\b(?:was|were)\b", question, re.I))
    if not found:
        return {}

    start, end, first, last = found[0]
    if len(found) > 1 and re.fullmatch(_TO, question[end:found[1][0]], re.I):
        first, last = min(first, found[1][2]), max(last, found[1][3])
    else:
        # Of dates that aren't a range ("today vs yesterday"), only the first is used.
        lead = _LEAD_RE.search(question[:start])
        word = lead.group(1).lower() if lead else ""
        if word == "since":
            last = None
        elif word == "after":
            first, last = last + timedelta(days=1), None
        elif word == "before":
            first, last = None, first - timedelta(days=1)
        elif word:
            first = None
    return {key: day.isoformat() for key, day in (("date_from", first), ("date_to", last)) if day}


def by_deadline(question: str, filters: dict) -> bool:
    """Whether the days a question names are when orders are due, not when they
    were placed. A day still to come can only be that."""
    day = filters.get("date_from") or filters.get("date_to")
    return bool(day) and (_about_deadlines(question) or day > datetime.now(IST).date().isoformat())


def given(filters: dict) -> bool:
    return "date_from" in filters or "date_to" in filters


def is_today(filters: dict) -> bool:
    start = filters.get("date_from")
    return start == filters.get("date_to") and start in (date.today().isoformat(), datetime.now(IST).date().isoformat())


def last_days(count: int) -> dict:
    today = date.today()
    return {"date_from": (today - timedelta(days=count - 1)).isoformat(), "date_to": today.isoformat()}


def undated(filters: dict) -> dict:
    return {key: value for key, value in filters.items() if key not in ("date_from", "date_to")}


def in_words(filters: dict) -> str:
    start, end = filters.get("date_from"), filters.get("date_to")
    if start and end:
        return f" on {start}" if start == end else f" from {start} to {end}"
    return f" since {start}" if start else f" up to {end}" if end else ""


def in_india(value: datetime) -> datetime:
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(IST)


def midnight(day: str, zone=timezone.utc) -> datetime:
    """When a day begins in `zone`, in UTC as the database keeps it."""
    return datetime.combine(date.fromisoformat(day), time.min, zone).astimezone(timezone.utc)


def within(q, filters: dict, column, zone=timezone.utc):
    """Only the rows whose `column` falls on the days in `filters`."""
    if filters.get("date_from"):
        q = q.filter(column >= midnight(filters["date_from"], zone))
    if filters.get("date_to"):
        q = q.filter(column < midnight(filters["date_to"], zone) + timedelta(days=1))
    return q
