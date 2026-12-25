"""Numbers questions: recognised, correct against the database, and scoped."""

import re

import pytest

from app.rag import analytics
from app.rag.router import extract_filters, resolve_agent
from app.rag.service import answer_query


def _plan(q):
    return analytics.parse(q, extract_filters(q))


@pytest.mark.parametrize("question, expected", [
    ("How many NO-GOs last week?", ("count", "decisions", None)),
    ("which area has the most NO-GOs", ("count", "decisions", "area")),
    ("NO-GO rate by agent", ("rate", "decisions", "agent")),
    ("average risk score per area", ("avg_risk", "decisions", "area")),
    ("how many orders failed yesterday", ("count", "orders", None)),
    ("which agent has the highest failure rate", ("rate", "orders", "agent")),
    ("NO-GO trend over time", ("count", "decisions", "day")),
    ("who is best agent nd who can improve there work?", ("performance", "orders", "agent")),
    ("which agents should improve", ("performance", "orders", "agent")),
    ("whoo is more frequent coustomer", ("count", "orders", "customer")),
    ("which customer has the most NO-GOs", ("count", "decisions", "customer")),
    ("worst performing area", ("performance", "orders", "area")),
    ("which agent has the most NO-GOs", ("count", "decisions", "agent")),
    ("main reasons for NO-GO this month", ("factors", "decisions", None)),
])
def test_numbers_questions_are_recognised(question, expected):
    plan = _plan(question)
    assert plan and (plan.metric, plan.subject, plan.group) == expected


@pytest.mark.parametrize("question, ascending", [
    ("who is less delivery?", True),
    ("who has the fewest deliveries", True),
    ("who completed more delivery?", False),
])
def test_who_delivers_most_or_least(question, ascending):
    assert _plan(question) == analytics.Plan("count", "orders", "delivered", "agent", ascending)


@pytest.mark.parametrize("question", [
    "how many NO-GOs before I involve a manager",
    "how many NO-GOs until we escalate",
    "What does a risk score of 75 mean?",
    "Why was order LM-0002 flagged NO-GO?",
    "Have we had similar NO-GO decisions before?",
    "what should we do in heavy rain?",
    "show me recent NO-GO decisions",
    "the agent is overloaded, what should we do with the order",
    "who can approve an override?",
])
def test_other_questions_are_left_to_retrieval(question):
    assert _plan(question) is None


def _latest_decisions(area=None):
    from app.models import Order
    latest = {}
    for order in Order.query.all():
        for d in order.decisions:
            if (area is None or order.area == area) and d.id > getattr(latest.get(order.id), "id", 0):
                latest[order.id] = d
    return list(latest.values())


def test_count_matches_the_database(app, manager_user):
    with app.app_context():
        expected = sum(d.decision.value == "NO-GO" for d in _latest_decisions())
        result = answer_query(manager_user, "How many NO-GOs do we have?")
    assert result["route"] == "analytics"
    assert int(re.match(r"\d+", result["answer"]).group()) == expected
    assert result["tokens_used"] is None


def test_agent_numbers_cover_only_their_area_and_say_so(app, agent_user):
    with app.app_context():
        expected = len(_latest_decisions("Adyar"))
        answer = answer_query(agent_user, "how many decisions in Velachery")["answer"]
        grouped = answer_query(agent_user, "decisions by area, count them")["answer"]
    assert "only see your own area" in answer
    assert f"{expected} order" in answer
    assert "Velachery" not in grouped


def test_dates_and_agents_narrow_the_count(app, manager_user):
    with app.app_context():
        assert "no matching records" in answer_query(
            manager_user, "how many NO-GOs for agent Zed")["answer"]
        q = "how many decisions for Ravi Kumar"
        filters = resolve_agent(q, extract_filters(q))
        text, _ = analytics.answer(analytics.parse(q, filters), filters, manager_user)
        assert "for Ravi Kumar" in text
        future = {"date_from": "2099-01-01", "date_to": "2099-01-02"}
        assert "no matching records" in analytics.answer(analytics.parse(q, future), future, None)[0]


def test_performance_ranks_by_finished_orders_and_names_every_tie(app, manager_user):
    from collections import defaultdict
    from app.models import Order

    with app.app_context():
        finished = defaultdict(list)
        for o in Order.query.all():
            if o.agent and o.status.value in ("delivered", "failed"):
                finished[o.agent.name].append(o.status.value == "delivered")
        rates = {name: sum(v) / len(v) for name, v in finished.items()}
        result = answer_query(manager_user, "who is the best agent")
    highest = next(l for l in result["answer"].splitlines() if "Highest" in l)
    lowest = next(l for l in result["answer"].splitlines() if "Lowest" in l)
    for name, rate in rates.items():
        assert (name in highest) == (rate == max(rates.values()))
        assert (name in lowest) == (rate == min(rates.values()))


def test_unassigned_orders_are_not_ranked_as_an_agent(app, manager_user):
    from app.extensions import db
    from app.models import Order

    with app.app_context():
        order = Order.query.first()
        agent_id, order.agent_id = order.agent_id, None
        db.session.commit()
        try:
            answer = answer_query(manager_user, "which agent has the fewest orders")["answer"]
        finally:
            order.agent_id = agent_id
            db.session.commit()
    assert "by agent" in answer and "unassigned" not in answer


def test_agents_are_not_shown_colleagues_performance(app, agent_user):
    with app.app_context():
        answer = answer_query(agent_user, "who is the best agent")["answer"]
    assert "Karthik Raj" not in answer and "Deepa Mohan" not in answer
