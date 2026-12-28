"""What people call a status, the AI's decision and a day: read the same way everywhere, and never ignored."""

import re
from datetime import date, datetime, time, timedelta, timezone
from time import perf_counter

import pytest

from app.extensions import db
from app.models import Decision, Order, User
from app.models.decision import DecisionType, RiskLevel
from app.models.order import OrderStatus
from app.rag import dates, records, wording
from app.rag.analytics import Plan
from app.rag.records import Lookup
from app.rag.router import extract_filters
from app.rag.service import answer_query
from app.services import chat_service

STOPPED = "failed or postponed"


def _parse(question):
    return records.parse(question, extract_filters(question))


# ── what a word stands for ───────────────────────────────────────────────────

@pytest.mark.parametrize("status, questions", [
    ("undelivered", [
        "how many orders were not delivered?", "how many orders haven’t been delivered yet", "undelivered orders",
        "how many deliveries didn't happen", "how many orders did Ravi not deliver", "which orders didn't Ravi deliver",
        "orders not completed", "how many orders were not successfully delivered",
    ]),
    ("open", [
        "which orders are to be delivered today?", "which orders must be delivered today", "orders left to deliver",
        "which orders are still to be delivered", "how many orders will be delivered today", "what should I deliver today",
        "which orders need delivery today", "how many do I have to deliver today", "how many orders are active",
    ]),
    ("delivered", [
        "how many orders were delivered", "how many orders did Ravi deliver", "orders completed today", "success rate",
    ]),
    ("failed", ["how many orders failed", "orders failed to be delivered", "unsuccessful deliveries", "missed deliveries"]),
    ("postponed", ["how many orders were rescheduled"]),
    ("in_transit", ["orders out for delivery", "how many orders are on the way", "how many orders were dispatched"]),
    ("pending", ["how many orders are waiting"]),
    (STOPPED, [
        "how many orders were cancelled?", "today how many order cancel", "how many orders were returned", "lost orders",
        "which orders could not be delivered?", "how many orders failed or were postponed",
    ]),
    ("delivered or failed", ["how many orders were delivered and how many failed"]),
    ("in_transit or delivered", ["is my last order out for delivery or completed?"]),
    ("non-failed", ["how many orders haven't failed"]),
    (None, [
        "how many orders were placed today", "cancel my order", "we lost money", "how many active agents",
        "how long does it take to deliver", "is it ok to deliver when it's pouring?",
    ]),
])
def test_statuses(status, questions):
    assert {q: wording.named_status(q) for q in questions} == dict.fromkeys(questions, status)


def test_a_status_covers_the_ones_the_app_saves():
    everything = {s.value for s in OrderStatus}
    assert set(wording.STATUSES) == everything
    assert set(wording.covers("undelivered")) == everything - {"delivered"}
    assert set(wording.covers("non-failed")) == everything - {"failed"}
    assert wording.covers("open") == ("pending", "in_transit")
    assert wording.covers(STOPPED) == ("failed", "postponed")


@pytest.mark.parametrize("decision, questions", [
    ("GO", ["How many GO orders failed?", "how many go orders failed", "is LM-0012 a go", "orders the AI approved"]),
    ("NO-GO", [
        "which orders were rejected by the AI?", "how many orders did the AI reject", "orders the AI didn't approve",
        "how many orders were flagged", "no go orders", "show NO-GOs in Guindy", "HOW MANY NO-GO ORDERS FAILED",
    ]),
    (None, [
        "how many orders go to Adyar", "HOW MANY ORDERS GO TO ADYAR", "should I go or not", "where does order LM-0001 go?",
        "orders refused by the customer", "orders flagged as urgent", "who can approve an override?",
        "GO vs NO-GO", "how many GO and NO-GO orders do we have", "explain the GO/NO-GO decision for LM-0004",
    ]),
])
def test_decisions(decision, questions):
    assert {q: wording.named_decision(q) for q in questions} == dict.fromkeys(questions, decision)


def test_go_and_no_go_side_by_side():
    assert all(map(wording.compares_decisions, (
        "GO vs NO-GO", "compare GO to NO-GO", "do GO orders fail more than NO-GO orders", "how many GO orders and how many NO-GO orders",
    )))
    assert not any(map(wording.compares_decisions, (
        "can a dispatcher change a NO-GO to GO", "should I go or not", "NO-GO orders and orders that go to Adyar",
    )))


def test_states_and_risk():
    for question in ("which orders are late", "delayed orders", "orders that missed the deadline"):
        assert wording.named_state(question) == "overdue"
    assert wording.named_state("orders not assigned yet") == "unassigned"
    assert wording.named_state("translate later") is None
    assert wording.named_risk("how many high risk orders") == "high" and wording.named_risk("highest risk area") is None


@pytest.mark.parametrize("question, expected", [
    # A count of GO orders that failed holds the count to both.
    ("How many GO orders failed?", Plan("count", "orders", "failed")),
    ("How many orders were rejected by the AI?", Plan("count", "decisions")),
    ("Which orders were rejected by the AI?", Lookup("orders")),
    ("how many GO vs NO-GO orders failed", Plan("count", "orders", "failed", "decision")),
    ("which area has the most orders due tomorrow", Plan("count", "orders", group="area", by_deadline=True)),
    ("how many overdue orders by area", Plan("count", "orders", group="area", state="overdue")),
    ("what are my deliveries today", Lookup("orders", by_deadline=True)),
    ("how many of my deliveries failed today", Plan("count", "orders", "failed")),
    ("how many orders do I have today", Lookup("orders", by_deadline=True)),
    ("how many orders today", Plan("count", "orders")),
    ("how many orders got delayed because of rain", Plan("count", "orders", reasons=("weather",))),
    # What to do about orders isn't something saved about them.
    ("which orders can't be delivered today", None),
    ("Which NO-GO orders need rescheduling?", None),
    ("which deliveries need a new agent today?", Lookup("reassign")),
    ("I need all failed orders", Lookup("orders", "failed")),
    ("show recent NO-GO decisions", None),  # from the decision log, with what the AI held against them
])
def test_which_query_answers(question, expected):
    assert _parse(question) == expected


@pytest.mark.parametrize("words", [
    "compare go ", "my ", "today's ", "do i have ", "are all ", "how is ", "how much did ", "which reassign ", "suggest ", "agent ",
])
def test_a_long_message_cannot_hold_up_the_server(words):
    started = perf_counter()
    _parse((words * 12_000)[:12_000])
    assert perf_counter() - started < 3


# ── days ─────────────────────────────────────────────────────────────────────

MONDAY = date(2026, 12, 28)


@pytest.mark.parametrize("question, start, end", [
    # when orders were placed: looks back
    ("how many orders today", "2026-12-28", "2026-12-28"),
    ("orders this week", "2026-12-28", "2026-12-28"),
    ("orders last week", "2026-12-21", "2026-12-27"),
    ("orders in the last 7 days", "2026-12-22", "2026-12-28"),
    ("orders on Monday", "2026-12-21", "2026-12-21"),
    ("orders in March", "2026-03-01", "2026-03-31"),
    # deadlines: looks ahead
    ("orders due tommorow", "2026-12-29", "2026-12-29"),
    ("orders due this week", "2026-12-28", "2027-01-03"),
    ("orders due next week", "2027-01-04", "2027-01-10"),
    ("orders due on Friday", "2027-01-01", "2027-01-01"),
    ("orders that were due on Monday", "2026-12-21", "2026-12-21"),
    ("orders due in January", "2027-01-01", "2027-01-31"),
    # written out
    ("orders due on 30 December", "2026-12-30", "2026-12-30"),
    ("orders due Jan 5", "2027-01-05", "2027-01-05"),
    ("orders on 25/12/2026", "2026-12-25", "2026-12-25"),
    ("orders from 24 to 26 December", "2026-12-24", "2026-12-26"),
    ("24 December - 2 January", "2026-12-24", "2027-01-02"),
    ("orders today vs yesterday", "2026-12-28", "2026-12-28"),
    # one end only
    ("orders since 24 December", "2026-12-24", None),
    ("orders after 25 December", "2026-12-26", None),
    ("orders before 25 December", None, "2026-12-24"),
    ("orders due by Friday", None, "2027-01-01"),
    # not dates
    ("which orders may fail", None, None),
    ("rated 5/5", None, None),
    ("orders on 30 February", None, None),
    ("phone 98765-43210", None, None),
])
def test_days(question, start, end):
    expected = {key: day for key, day in (("date_from", start), ("date_to", end)) if day}
    assert dates.extract(question, MONDAY) == expected


def test_at_night_in_india_the_server_is_a_day_behind(monkeypatch):
    class Night(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 28, 20, 30, tzinfo=timezone.utc).astimezone(tz)  # 2 am on the 29th in India

    class ServerDay(date):
        @classmethod
        def today(cls):
            return date(2026, 12, 28)

    monkeypatch.setattr(dates, "datetime", Night)
    monkeypatch.setattr(dates, "date", ServerDay)
    for question, day in (
        ("orders due today", "2026-12-29"), ("which orders were late yesterday", "2026-12-28"),
        ("how many orders today", "2026-12-28"),  # as on the dashboard
    ):
        assert dates.extract(question) == {"date_from": day, "date_to": day}
    for day, now in (("2026-12-28", True), ("2026-12-29", True), ("2026-12-27", False)):
        assert dates.is_today({"date_from": day, "date_to": day}) is now


# ── against the database ─────────────────────────────────────────────────────

USERS = pytest.mark.parametrize("username, area", [("manager", None), ("ravi.kumar", "Adyar")])


def _user(username):
    return User.query.filter_by(username=username).one()


def _orders(area, test):
    return [o for o in Order.query.all() if area in (None, o.area) and test(o)]


def _due(order):
    return dates.in_india(order.deadline).date()


def _today():
    return datetime.now(dates.IST).date()


_is = lambda *statuses: lambda o: o.status.value in statuses
_open = _is("pending", "in_transit")
_judged = lambda decision: lambda o: o.latest_decision is not None and o.latest_decision.decision.value == decision


@pytest.fixture()
def orders(app):
    """The seed gives every area the same numbers, one decision per order and
    nothing due around midnight, so mixing any of those up would go unnoticed."""
    def at(days, hour, minute):
        return datetime.combine(_today() + timedelta(days=days), time(hour, minute), dates.IST).astimezone(timezone.utc)

    with app.app_context():
        before = [(o.id, o.status, o.deadline) for o in Order.query.all()]
        mine, others = ([o for o in Order.query.order_by(Order.id) if (o.area == "Adyar") is own] for own in (True, False))
        for group, days in ((mine, ((-1, 23, 30), (0, 0, 30))), (others, ((-1, 23, 30), (0, 0, 30), (0, 23, 30), (1, 0, 30)))):
            for order, when in zip(group, days, strict=False):
                order.status, order.deadline = OrderStatus.IN_TRANSIT, at(*when)
        others[-1].status, others[-1].deadline = OrderStatus.DELIVERED, at(0, 12, 0)
        again = [
            next(o for o in group if _judged("GO")(o) and _is(status)(o))
            for group, status in ((mine, "postponed"), (others[4:-1], "failed"), (others[4:-1], "delivered"))
        ]
        copied = [c.key for c in Decision.__table__.columns if c.key not in ("id", "created_at")]
        rerun = [Decision(**{key: getattr(o.latest_decision, key) for key in copied}) for o in again]
        for decision in rerun:
            decision.decision, decision.risk_score, decision.risk_level = DecisionType.NO_GO, 90, RiskLevel.HIGH
        db.session.add_all(rerun)
        db.session.commit()
        yield
        for decision in rerun:
            db.session.delete(decision)
        for id_, status, deadline in before:
            order = db.session.get(Order, id_)
            order.status, order.deadline = status, deadline
        db.session.commit()


COUNTS = {
    "How many orders were not delivered?": ("undelivered order", lambda o: not _is("delivered")(o)),
    "how many orders haven't been delivered yet": ("undelivered order", lambda o: not _is("delivered")(o)),
    "How many orders were cancelled?": ("failed or postponed order", _is("failed", "postponed")),
    "how many orders are on the way": ("in transit order", _is("in_transit")),
    "how many orders are open": ("open order", _open),
    "How many GO orders failed?": ("failed GO order", lambda o: _judged("GO")(o) and _is("failed")(o)),
    "which GO orders failed": ("failed GO order", lambda o: _judged("GO")(o) and _is("failed")(o)),
    "how many NO-GO orders were delivered": ("delivered NO-GO order", lambda o: _judged("NO-GO")(o) and _is("delivered")(o)),
    "Which orders were rejected by the AI?": ("NO-GO order", _judged("NO-GO")),
    "How many orders were rejected by the AI?": ("NO-GO order", _judged("NO-GO")),
    "which orders are high risk": ("high-risk order", lambda o: o.latest_decision.risk_level == RiskLevel.HIGH),
}


@USERS
@pytest.mark.parametrize("question", COUNTS)
def test_numbers_match_the_database(app, orders, question, username, area):
    """Regression: "not delivered" counted the delivered orders, "cancelled"
    every order, and "GO orders failed" every failed order."""
    what, test = COUNTS[question]
    expected, user = len(_orders(area, test)), _user(username)
    answer = answer_query(user, question)["answer"]
    assert re.search(rf"^{expected} {what}", answer, re.M), answer
    assert chat_service.handle_chat_message(user, question)["reply"] == answer


def test_the_fixture_tells_the_areas_and_decisions_apart(app, orders):
    totals = {what: (len(_orders(None, test)), len(_orders("Adyar", test))) for what, test in COUNTS.values()}
    everywhere, adyar = zip(*totals.values(), strict=True)
    assert all(a != b for a, b in totals.values()) and len(set(everywhere)) == len(totals)
    assert len({len(_orders(None, lambda o: _open(o) and _due(o) == _today() + timedelta(days=n))) for n in (-1, 0)}) == 2


@USERS
@pytest.mark.parametrize("question", [
    "Which orders are to be delivered today?", "how many orders must be delivered today", "what should I deliver today",
])
def test_what_is_to_be_delivered_today(app, orders, question, username, area):
    """Regression: this listed orders that had already been delivered."""
    wanted = _orders(area, lambda o: _open(o) and _due(o) == _today())
    late = _orders(area, lambda o: _open(o) and _due(o) < _today())
    answer = answer_query(_user(username), question)["answer"]
    assert answer.startswith(f"{len(wanted)} open order") and f"due{' in Adyar' if area else ''} on {_today()}" in answer
    assert len(wanted) <= 10 and set(re.findall(r"LM-\d+", answer)) == {o.order_number for o in wanted}
    assert f"{len(late)} open order" in answer.splitlines()[-1] and "from earlier days" in answer


def test_due_today_includes_what_is_done(app, orders, manager_user):
    due = _orders(None, lambda o: _due(o) == _today())
    assert any(map(_is("delivered"), due))
    assert answer_query(manager_user, "how many orders are due today")["answer"].startswith(f"{len(due)} orders due on {_today()}")


def test_overdue_today_means_overdue_now(app, orders, manager_user):
    """Regression: only orders placed today were looked at, and those aren't late yet."""
    now = datetime.now(dates.IST)
    late = _orders(None, lambda o: _open(o) and dates.in_india(o.deadline) < now)
    yesterday = [o for o in late if _due(o) == _today() - timedelta(days=1)]
    assert len(late) > len(yesterday) > 0
    assert answer_query(manager_user, "which orders are overdue today")["answer"].startswith(f"{len(late)} overdue orders")
    answer = answer_query(manager_user, "which orders were late yesterday")["answer"]
    assert answer.startswith(f"{len(yesterday)} overdue order") and f"due on {_today() - timedelta(days=1)}" in answer


@USERS
def test_rates(app, orders, username, area):
    user, share = _user(username), lambda some, of: f"{100 * len(some) / len(of):.0f}% ({len(some)} of {len(of)})"
    everything = _orders(area, lambda o: True)
    for question, status in (("not delivered", "undelivered"), ("postponed", "postponed"), ("pending", "pending")):
        some = _orders(area, _is(*wording.covers(status)))
        assert share(some, everything) in answer_query(user, f"what percentage of orders were {question}")["answer"]
    # Success is out of the orders that are over, as on the dashboard.
    over = _orders(area, lambda o: _judged("GO")(o) and _is("delivered", "failed")(o))
    answer = answer_query(user, "what is the success rate of GO orders")["answer"]
    assert share([o for o in over if _is("delivered")(o)], over) in answer


def test_the_split_adds_up(app, orders, manager_user):
    answer = answer_query(manager_user, "How many orders were not delivered?")["answer"]
    total, split = re.match(r"(\d+) .*?: (.*)\.", answer).groups()
    assert sum(map(int, re.findall(r"\d+", split))) == int(total) and " delivered" not in split


def test_a_status_the_app_does_not_have_is_said_to_be_missing(app, manager_user):
    with app.app_context():
        for word in ("cancelled", "returned"):
            answer = answer_query(manager_user, f"how many orders were {word}?")["answer"]
            assert answer.startswith(f'The app has no "{word}" status.') and "by saved reason" in answer
        for question in ("how many orders failed because the package was damaged", "how many orders were delivered"):
            assert "The app has no" not in answer_query(manager_user, question)["answer"]


def test_what_the_app_does_not_save_is_said(app, orders, manager_user):
    for question, word in (("how many orders were delivered on time", "on time"), ("which orders were delivered late", "late")):
        assert f'This doesn\'t take "{word}" into account' in answer_query(manager_user, question)["answer"]
    assert "into account" not in answer_query(manager_user, "how many late deliveries")["answer"]


@pytest.mark.parametrize("question, said", [
    ("how many orders were delivered on 1 March 2020", "when they were created"),
    ("which orders failed on 1 March 2020", "when they were created"),
    ("which orders were rejected by the AI on 1 March 2020", "when the AI decided"),
    ("which orders were due on 1 March 2020", " due on 2020-03-01"),
])
def test_an_empty_day_says_which_day_was_used(app, manager_user, question, said):
    with app.app_context():
        answer = answer_query(manager_user, question)["answer"]
    assert answer.startswith("There are no ") and said in answer


@pytest.mark.parametrize("wording_", ["Is order {} a GO?", "explain the GO/NO-GO decision for {}"])
@pytest.mark.parametrize("decision", ["GO", "NO-GO"])
def test_one_orders_decision_is_found_whatever_it_was(app, manager_user, wording_, decision):
    """Regression: "is it a GO?" found nothing when it was a NO-GO."""
    with app.app_context():
        number = _orders(None, _judged(decision))[0].order_number
        answer = answer_query(manager_user, wording_.format(number))["answer"]
    assert number in answer and f"Decision: {decision} " in answer


def test_nothing_to_rank_is_not_a_list_of_zeros(app, orders, manager_user):
    postponed = {_due(o) for o in _orders(None, _is("postponed"))}
    day = next(_due(o) for o in Order.query.all() if _due(o) not in postponed)
    answer = answer_query(manager_user, f"which agent has the most postponed orders due on {day:%d %B %Y}")["answer"]
    assert answer.startswith(f"0 postponed orders due on {day}, out of ") and "\n- " not in answer


@pytest.mark.parametrize("earlier, question, expected", [
    ("How many GO orders failed?", "what about NO-GO?", "failed NO-GO order"),
    ("How many orders were not delivered?", "why?", "failed or postponed orders, by saved reason"),
    ("how many orders since 1 December", "and before 25 December?", " up to "),
])
def test_follow_ups(app, manager_user, earlier, question, expected):
    with app.app_context():
        answer = answer_query(manager_user, question, [{"role": "user", "text": earlier}])["answer"]
    assert expected in answer and " from " not in answer
