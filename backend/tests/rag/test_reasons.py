"""Why orders failed or were postponed: read however it's worded, and never ignored."""

import csv
import re
import time
from pathlib import Path

import pytest

from app.extensions import db
from app.models import Order, User
from app.models.chat_history import ChatIntent
from app.models.order import OrderStatus
from app.rag import planner, reasons, records
from app.rag.analytics import Plan
from app.rag.records import Lookup
from app.rag.router import extract_filters
from app.rag.service import answer_query
from app.services import chat_service

_EXAMPLES = Path(__file__).parents[3] / "ml" / "data" / "raw" / "failure_reasons.csv"


# ── reading what was typed ───────────────────────────────────────────────────

@pytest.mark.parametrize("typed, kinds", [
    ("Customer not available", {"away"}),
    ("Requested reschedule — not home", {"away"}),
    ("no one at home", {"away"}),
    ("door locked", {"away"}),
    ("phone switched off", {"away"}),
    ("Customer didn’t pick up the call", {"away"}),
    ("custmer not avaliable", {"away"}),
    ("customer gone out", {"away"}),
    ("no body at home", {"away"}),
    ("Customer refused the package", {"refused"}),
    ("cancelled by customer", {"refused"}),
    ("did not accept", {"refused"}),
    ("items rejected by customer", {"refused"}),
    ("customer asked to cancel", {"refused"}),
    ("Address not found", {"address"}),
    ("couldn't find the house", {"address"}),
    ("wrong adress, nobody home", {"address", "away"}),
    ("Heavy trafic", {"traffic"}),
    ("road blocked by flood", {"traffic", "weather"}),
    ("Heavy rain, requested reschedule", {"weather"}),
    # Not the customer's doing, or of no kind known here.
    ("agent not available", set()),
    ("parking not available", set()),
    ("package not available at hub", set()),
    ("card payment declined", set()),
    ("security refused entry", set()),
    ("label unreadable", set()),  # a near miss of "unreachable"
    ("vehicle breakdown", set()),
    ("order cancelled by manager", set()),
    ("", set()),
    (None, set()),
])
def test_a_saved_reason_is_sorted_by_its_words(typed, kinds):
    assert reasons.kinds_saved(typed) == kinds


def test_the_labelled_examples_are_sorted_as_labelled():
    """The 540 reasons the failure-reason classifier was trained on."""
    expected = {"weather": {"weather"}, "traffic": {"traffic"}, "customer": {"away", "refused"}}
    with _EXAMPLES.open() as f:
        rows = list(csv.DictReader(f))
    wrong = [
        r["text"] for r in rows
        if not (reasons.kinds_saved(r["text"]) <= expected.get(r["category"], {"address"}))
        or (r["category"] in expected and not reasons.kinds_saved(r["text"]))
    ]
    assert len(rows) > 500 and not wrong


def test_a_huge_reason_cannot_hold_up_the_server():
    started = time.perf_counter()
    assert reasons.kinds_saved("customer absent " + "cust " * 10_000) == {"away"}
    assert time.perf_counter() - started < 1  # several seconds without the limit


# ── what a question is held to ───────────────────────────────────────────────

def _parse(question):
    return records.parse(question, extract_filters(question))


AWAY, REFUSED, ADDRESS, TRAFFIC = ("away",), ("refused",), ("address",), ("traffic",)


@pytest.mark.parametrize("question, expected", [
    ("How many orders failed because of traffic?", Plan("count", "orders", "failed", reasons=TRAFFIC)),
    ("How many orders failed because the customer was not available?", Plan("count", "orders", "failed", reasons=AWAY)),
    ("how many order fail becoz custmer not avaliable", Plan("count", "orders", "failed", reasons=AWAY)),
    ("how many customers were not home", Plan("count", "orders", reasons=AWAY)),
    ("how many orders were refused", Plan("count", "orders", reasons=REFUSED)),
    ("how many orders were cancelled by customers", Plan("count", "orders", reasons=REFUSED)),
    ("what percentage of orders failed due to wrong address", Plan("count", "orders", "failed", reasons=ADDRESS)),
    ("traffic la how many order cancel", Plan("count", "orders", reasons=TRAFFIC)),
    ("how does traffic affect our deliveries?", Plan("count", "orders", reasons=TRAFFIC)),
    ("how many orders failed because of the customer", Plan("count", "orders", "failed", reasons=("away", "refused"))),
    ("how many orders failed because of rain or traffic", Plan("count", "orders", "failed", reasons=("weather", "traffic"))),
    ("what hurts us more, rain or traffic?", Plan("count", "orders", reasons=("weather", "traffic"))),
    ("how much money did we lose because customers refused", Plan("payment_total", "orders", reasons=REFUSED)),
    # lists
    ("Show orders cancelled because the customer refused", Lookup("orders", reasons=REFUSED)),
    ("which orders failed because of wrong address", Lookup("orders", "failed", reasons=ADDRESS)),
    ("orders delayed by traffic", Lookup("orders", reasons=TRAFFIC)),
    ("show urgent orders that failed due to traffic", Lookup("orders", "failed", "urgent", reasons=TRAFFIC)),
    ("who refused the package", Lookup("orders", reasons=REFUSED)),
    ("customers who were not available", Lookup("orders", reasons=AWAY)),
    # who and where
    ("which agent has the most customer not available failures", Plan("count", "orders", "failed", "agent", reasons=AWAY)),
    ("which area is most affected by traffic", Plan("count", "orders", group="area", reasons=TRAFFIC)),
    ("which customer refuses the most", Plan("count", "orders", group="customer", reasons=REFUSED)),
    ("which agent performs best in traffic", Plan("unrecorded", "orders", reasons=TRAFFIC)),
    # what the AI held against an order is not why a delivery failed
    ("How many NO-GOs were caused by traffic?", Plan("factors", "decisions", reasons=TRAFFIC)),
    # every reason
    ("why do orders fail?", Plan("count", "orders", "failed", "failure_reason")),
    ("Why is Velachery showing high failure rates?", Plan("count", "orders", "failed", "failure_reason")),
    ("most common failure reason", Plan("count", "orders", "failed", "failure_reason")),
    ("how many orders failed and why", Plan("count", "orders", "failed", "failure_reason")),
    ("why were orders not delivered", Plan("count", "orders", None, "failure_reason")),
    ("how many orders failed other than customer not available", Plan("count", "orders", "failed", "failure_reason")),
    ("how many orders failed because of a flat tyre", Plan("count", "orders", None, "failure_reason", reasons=reasons.UNKNOWN)),
    ("how many orders failed because the agent was not available",
     Plan("count", "orders", None, "failure_reason", reasons=reasons.UNKNOWN)),
    ("how many orders failed because parking was not available",
     Plan("count", "orders", None, "failure_reason", reasons=reasons.UNKNOWN)),
    # rules, advice, one order and what may happen aren't in the saved reasons
    ("what do I do when the customer is not available", None),
    ("what if the customer refuses the package", None),
    ("who should I call if the customer refuses", None),
    ("customer refused the package", None),
    ("three refusals in a row on one parcel, now what?", None),
    ("list the steps when a customer refuses a package", None),
    ("Which orders should be postponed due to traffic?", None),
    ("Will traffic delay my orders today?", None),
    ("did LM-0012 fail because of traffic", None),
    # no reason named
    ("show failed orders because I need to call them", Lookup("orders", "failed")),
    ("how many orders failed", Plan("count", "orders", "failed")),
    ("which orders were rejected by the AI", Lookup("orders")),
    ("Which area needs attention due to failed orders?", None),
])
def test_what_a_question_about_orders_is_held_to(question, expected):
    assert _parse(question) == expected


@pytest.mark.parametrize("question, state", [
    ("which agents are available", "online"),
    ("who is available to take more orders", "online"),
    ("which agents are available because I have failed orders to reassign", "online"),
    ("which agents are not available", "offline"),  # once listed the online ones
    ("who isn't online", "offline"),
    ("how many agents are unavailable", "offline"),
])
def test_available_agents_are_still_about_who_is_on_duty(question, state):
    assert _parse(question) == Lookup("agents", state=state)


# ── the answers ──────────────────────────────────────────────────────────────

@pytest.fixture()
def typed(app):
    """Orders stopped for each reason, worded differently each time, in two areas."""
    adyar = ["custmer not at home", "Customer refused", "adress not found"]
    elsewhere = ["Nobody answered the door", "Heavy trafic on GST road", "did not accept the parcel", "bike puncture"]
    with app.app_context():
        stopped = Order.query.filter(Order.status.in_([OrderStatus.FAILED, OrderStatus.POSTPONED])).order_by(Order.id)
        finished = Order.query.filter(Order.status == OrderStatus.DELIVERED).order_by(Order.id)
        near, far = Order.area == "Adyar", Order.area != "Adyar"
        orders = (stopped.filter(near).all() + finished.filter(near).all())[:3] + stopped.filter(far).limit(4).all()
        before = [(o.status, o.failure_reason) for o in orders]
        for order, reason in zip(orders, adyar + elsewhere, strict=True):
            order.status = OrderStatus.FAILED if order.status == OrderStatus.DELIVERED else order.status
            order.failure_reason = reason
        db.session.commit()
        yield orders
        for order, (status, reason) in zip(orders, before, strict=True):
            order.status, order.failure_reason = status, reason
        db.session.commit()


# Written out by hand from the seed and the fixture, so the rules can't mark their own work.
_WORDED = {
    "away": {"Customer not available", "Requested reschedule — not home", "custmer not at home", "Nobody answered the door"},
    "refused": {"Customer refused", "did not accept the parcel"},
    "address": {"Address not found", "adress not found"},
    "traffic": {"Heavy trafic on GST road"},
}


def _expected(kind, area=None):
    """{status: (orders stopped for this, all orders stopped)}, order by order."""
    out = {}
    for status in ("failed", "postponed"):
        orders = [o for o in Order.query.all() if o.status.value == status and area in (None, o.area)]
        out[status] = sum(o.failure_reason in _WORDED[kind] for o in orders), len(orders)
    return out


QUESTIONS = {
    "away": "How many orders failed because the customer was not available?",
    "refused": "how many orders failed because customers refused",
    "address": "how many orders failed due to wrong address",
    "traffic": "How many orders failed because of traffic?",
}


@pytest.mark.parametrize("kind", QUESTIONS)
@pytest.mark.parametrize("username, area", [("manager", None), ("ravi.kumar", "Adyar")])
def test_orders_are_counted_by_their_saved_reason(app, typed, kind, username, area):
    """Regression: every failed order was counted, whatever had stopped it."""
    user = User.query.filter_by(username=username).first()
    expected = _expected(kind, area)
    answer = answer_query(user, QUESTIONS[kind])["answer"]
    for status, (hits, total) in expected.items():
        assert f"{hits} of {total} {status} order" in answer, answer
    assert chat_service.handle_chat_message(user, QUESTIONS[kind])["reply"] == answer


def test_the_fixture_tells_the_reasons_and_areas_apart(app, typed):
    everywhere = {kind: _expected(kind) for kind in QUESTIONS}
    assert all(sum(hits for hits, _ in by_status.values()) for by_status in everywhere.values())
    assert len({str(v) for v in everywhere.values()}) == len(QUESTIONS)
    assert all(_expected(kind, "Adyar") != everywhere[kind] for kind in QUESTIONS)


@pytest.mark.parametrize("username, area", [("manager", None), ("ravi.kumar", "Adyar")])
@pytest.mark.parametrize("question, kind", [
    ("Show orders cancelled because the customer refused", "refused"), ("orders with wrong address", "address"),
])
def test_only_orders_stopped_for_that_reason_are_listed(app, typed, username, area, question, kind):
    answer = answer_query(User.query.filter_by(username=username).first(), question)["answer"]
    listed = Order.query.filter(Order.order_number.in_(re.findall(r"LM-\d+", answer))).all()
    total = sum(hits for hits, _ in _expected(kind, area).values())
    assert answer.startswith(f"{total} failed or postponed order")
    assert len(listed) == min(total, 10)
    assert all(o.failure_reason in _WORDED[kind] and area in (None, o.area) for o in listed)


def test_a_reason_nothing_was_saved_with_says_what_was(app, manager_user):
    # As on the live site: no order failed because of traffic.
    with app.app_context():
        for question in (QUESTIONS["traffic"], "which orders failed because of traffic"):
            answer = answer_query(manager_user, question)["answer"]
            assert " 0 of " in answer and "The reasons saved were: " in answer and "Customer not available (" in answer


def test_not_delivered_never_counts_the_delivered_ones(app, manager_user):
    """Regression: "not delivered because …" was answered with the delivered orders."""
    with app.app_context():
        answer = answer_query(manager_user, "how many orders were not delivered because the customer was unavailable")["answer"]
    assert "delivered order" not in answer and "The customer not being available" in answer


def test_several_reasons_each_get_a_line(app, typed, manager_user):
    answer = answer_query(manager_user, "how many orders failed because of traffic vs customer not available")["answer"]
    lines = [line for line in answer.splitlines() if line.startswith("- ")]
    assert len(lines) == 2
    for line, kind in zip(lines, ("traffic", "away"), strict=True):
        hits, total = _expected(kind)["failed"]
        assert f"{hits} of {total} failed orders" in line


def test_the_ranking_counts_only_that_reason(app, typed, manager_user):
    from collections import Counter

    expected = Counter(
        o.agent.name for o in Order.query.all() if o.status.value == "failed" and o.failure_reason in _WORDED["away"]
    )
    answer = answer_query(manager_user, "which agent has the most customer not available failures")["answer"]
    shown = dict(re.findall(r"^- (.+): (\d+)$", answer, re.M))
    assert shown and all(expected[name] == int(n) for name, n in shown.items())


def test_the_value_of_those_orders_is_given(app, typed, manager_user):
    worth = sum(o.payment_amount for o in Order.query.all() if o.failure_reason in _WORDED["refused"])
    answer = answer_query(manager_user, "how much money did we lose because customers refused")["answer"]
    assert f"worth ₹{worth:,.0f} in total" in answer


@pytest.mark.parametrize("username, area", [("manager", None), ("ravi.kumar", "Adyar")])
def test_why_orders_fail_lists_every_saved_reason(app, typed, username, area):
    from collections import Counter

    expected = Counter(
        o.failure_reason for o in Order.query.all() if o.status.value == "failed" and area in (None, o.area)
    )
    answer = answer_query(User.query.filter_by(username=username).first(), "why do orders fail?")["answer"]
    assert answer.startswith(f"{sum(expected.values())} failed order")
    assert {k: int(v) for k, v in re.findall(r"^- (.+): (\d+) \(\d+%\)$", answer, re.M)} == expected


def test_a_reason_of_no_known_kind_is_not_ignored(app, typed, manager_user):
    answer = answer_query(manager_user, "how many orders failed because of a flat tyre")["answer"]
    assert "I don't recognise that reason" in answer and "- bike puncture: 1 (" in answer


def test_a_ranking_in_traffic_is_not_made_up(app, manager_user):
    with app.app_context():
        result = answer_query(manager_user, "which agent performs best in traffic")
        agents = [u.name for u in User.query.all() if not u.is_manager]
    assert "doesn't save what the traffic was" in result["answer"] and result["sources"] == []
    assert not [name for name in agents if name in result["answer"]]


def test_no_go_causes_show_the_one_asked_about_even_at_zero(app, manager_user):
    with app.app_context():
        assert "- traffic impact: 0" in answer_query(manager_user, "How many NO-GOs were caused by traffic?")["answer"]


@pytest.mark.parametrize("question, note", [
    ("There's heavy traffic, how many orders are pending?", "This doesn't take traffic into account."),
    ("which area has the most NO-GOs because customer not available", "This doesn't take the reason into account."),
    ("how many orders failed other than customer not available", None),
    ("how many orders are pending?", None),
])
def test_an_answer_that_leaves_a_reason_out_says_so(app, manager_user, question, note):
    with app.app_context():
        answer = answer_query(manager_user, question)["answer"]
    assert answer.endswith(note) if note else "into account" not in answer


# ── follow-ups, Gemini's picks and the rest of the chat ──────────────────────

@pytest.mark.parametrize("earlier, question, expected", [
    ("How many orders failed because of rain?", "what about traffic?", "Traffic or a blocked road is the saved reason"),
    ("How many orders failed?", "because of traffic?", "Traffic or a blocked road is the saved reason"),
    ("How many orders failed?", "why?", "failed orders, by saved reason"),
    ("How does rain affect deliveries?", "what about traffic?", "Traffic or a blocked road is the saved reason"),
    ("How many orders failed because of traffic?", "what about Velachery?", "(0%) in Velachery"),
])
def test_a_follow_up_can_name_another_reason(app, manager_user, earlier, question, expected):
    """Regression: "what about traffic?" repeated the answer about rain."""
    with app.app_context():
        answer = answer_query(manager_user, question, [{"role": "user", "text": earlier}])["answer"]
    assert expected in answer and "Bad weather" not in answer


def test_a_query_picked_by_gemini_is_held_to_the_reason_too(app, manager_user, monkeypatch):
    from app.rag import service

    monkeypatch.setattr(planner, "plan", lambda _: (Plan("count", "orders", "failed", "area"), None))
    state = {"question": "where did failed deliveries come from traffic", "filters": {}, "viewer": manager_user, "answer": None}
    with app.app_context():
        assert "Traffic or a blocked road" in service._plan_from_database(state)["answer"]


@pytest.mark.parametrize("question, intent", [
    ("How is the traffic in Adyar?", ChatIntent.GENERAL),
    ("Is the road blocked in Adyar?", ChatIntent.GENERAL),
    ("Is it pouring in Adyar?", ChatIntent.WEATHER_QUERY),  # weather, in a word no rule knows
    ("How bad is the wind in Adyar?", ChatIntent.WEATHER_QUERY),
])
def test_a_traffic_question_never_gets_the_weather_numbers(app, manager_user, question, intent):
    """The classifier takes all of these for weather questions."""
    with app.app_context():
        user = User.query.filter_by(username="manager").first()
        reply = chat_service.handle_chat_message(user, question)
    assert reply["intent"] == intent
    assert ("Weather impact" in reply["reply"]) == (intent == ChatIntent.WEATHER_QUERY)


@pytest.mark.parametrize("question", [
    "why do orders fail?", "How many orders failed because of traffic?", "who is the best agent",
])
def test_typed_reasons_never_reach_langsmith(app, manager_user, sent_to_langsmith, question):
    """They are free text, so no pattern can be trusted to mask what is in them."""
    with app.app_context():
        reasons_before = {o.id: o.failure_reason for o in Order.query.filter_by(status=OrderStatus.FAILED)}
        for id_ in reasons_before:
            db.session.get(Order, id_).failure_reason = "gave it to neighbour Kamala"
        db.session.commit()
        try:
            assert "Kamala" in answer_query(manager_user, question)["answer"]
        finally:
            for id_, reason in reasons_before.items():
                db.session.get(Order, id_).failure_reason = reason
            db.session.commit()
    assert "Kamala" not in sent_to_langsmith() and "[withheld]" in sent_to_langsmith()
