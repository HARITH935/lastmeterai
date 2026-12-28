"""Weather questions: which ones get the numbers, and whose numbers they are."""

import pytest

from app.models.chat_history import ChatIntent
from app.rag import planner, records, weather
from app.rag.analytics import Plan
from app.rag.records import Lookup
from app.rag.router import extract_filters
from app.rag.service import answer_query
from app.services import chat_service

NUMBERS = [
    "How does weather affect our deliveries this week?",
    "What is the success rate in heavy rain?",
    "How much revenue did we lose to weather?",
    "How does rain affect success rate?",
    "Will rain affect deliveries today?",
    "What is the weather impact this week?",
    "success rate in rain vs clear weather",
    "Are we losing revenue due to weather?",
    "compare clear and rainy days",
    "how do we do in light rain?",
    "how many percent success in light rain",
    "is light rain bad for business",
    "Can we see the rain impact on deliveries?",
    "wheather impact",
    "how rain effect delivery",
    "delivery success in rain",
    "delivery impact of rain",
    "failure rate in heavy rain",
    "How much revenue did we lose from orders postponed due to rain?",
]
NOT_NUMBERS = [
    # rules and what to do
    "What do we do in heavy rain?",
    "What is our heavy rain policy?",
    "What is the rule for heavy rain?",
    "Can agents deliver in heavy rain?",
    "Who approves deliveries in a storm?",
    "wat is the polcy for raine",
    # orders, areas, people and single decisions
    "Which orders should be postponed due to rain?",
    "Suggest postponements to reduce rain impact",
    "How many NO-GOs were caused by rain?",
    "Which area is most affected by rain?",
    "Which agent performs best in the rain?",
    "Why was LM-0012 flagged, was it the rain?",
    "Have we seen similar decisions in heavy rain before?",
    "How does weather affect the risk score?",
    "What percentage of orders failed due to rain?",
    "orders affected by rain",
    # not about weather
    "What is the success rate?",
    "How much revenue did we lose this week?",
    "Does training affect success rate?",
    "whether the success rate is good",
]


@pytest.mark.parametrize("question, expected", [(q, True) for q in NUMBERS] + [(q, False) for q in NOT_NUMBERS])
def test_which_questions_get_the_numbers(question, expected):
    assert weather.asks_for_numbers(question, extract_filters(question)) is expected


@pytest.fixture()
def chat(app):
    """Ask AI Chat with the real classifier: its low scores are what the rules are for."""
    from app.models import User

    def _chat(message, username="manager"):
        with app.app_context():
            return chat_service.handle_chat_message(User.query.filter_by(username=username).first(), message)
    return _chat


@pytest.mark.parametrize("question", NUMBERS[:4])
def test_both_chats_give_the_same_weather_numbers(chat, app, manager_user, question):
    reply = chat(question)
    with app.app_context():
        assistant = answer_query(manager_user, question)
    assert reply["intent"] == ChatIntent.WEATHER_QUERY and assistant["route"] == "analytics"
    assert assistant["answer"] == f"{reply['reply']} [sql:decisions]"
    assert "predicted by the AI" in reply["reply"]


def test_a_reply_chosen_by_wording_has_no_classifier_score(chat):
    reply = chat("What is the success rate in heavy rain?")
    assert (reply["intent_confidence"], reply["threshold_applied"]) == (0.0, False)


@pytest.mark.parametrize("question", ["What is the rule for heavy rain?", "wat is the polcy for raine"])
def test_weather_rules_come_from_the_policy_documents(chat, question):
    # The classifier is sure enough of these to have sent them to the numbers.
    reply = chat(question)
    assert reply["intent"] == ChatIntent.GENERAL
    assert any("weather-override-policy" in s["citation"] for s in reply["context_data"]["rag_sources"])


@pytest.fixture()
def adyar_differs(app):
    """The seed gives every area the same numbers, which would hide a mix-up."""
    from app.extensions import db
    from app.models import Decision, Order

    with app.app_context():
        row = (
            Decision.query.join(Order).filter(Order.area == "Adyar", Decision.success_probability < 0.5)
            .order_by(Decision.created_at.desc()).first()
        )
        before = row.success_probability, row.order.payment_amount
        row.success_probability, row.order.payment_amount = 0.11, before[1] + 777
        db.session.commit()
        yield
        row.success_probability, row.order.payment_amount = before
        db.session.commit()


def _expected(area=None, agent=None, days=7):
    """(average prediction per weather, revenue lost), worked out row by row."""
    from datetime import datetime, timedelta, timezone

    from app.models import Decision
    from app.services.analytics_service import _weather_category

    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    seen, lost = {"clear": [], "light_rain": [], "heavy_rain": []}, 0
    for d in Decision.query.all():
        if d.created_at.replace(tzinfo=None) < since or (area and d.order.area != area) \
                or (agent and (d.order.agent is None or d.order.agent.name != agent)):
            continue
        kind = _weather_category(d.weather_snapshot)
        seen[kind].append(d.success_probability)
        if kind != "clear" and d.decision.value == "NO-GO":
            lost += d.order.payment_amount
    return {k: sum(v) / len(v) if v else None for k, v in seen.items()}, lost


@pytest.mark.parametrize("username, question, scope, area, agent, days", [
    ("manager", "How does rain affect deliveries?", "in all areas over the last 7 days", None, None, 7),
    ("manager", "How does rain affect deliveries in Porur?", "in Porur over the last 7 days", "Porur", None, 7),
    ("manager", "How does rain affect Ravi Kumar's success?", "for Ravi Kumar over the last 7 days", None, "Ravi Kumar", 7),
    ("manager", "revenue lost to rain in the last 30 days", "in all areas over the last 30 days", None, None, 30),
    # An agent sees their own area, whatever they ask for.
    ("ravi.kumar", "How much revenue did we lose to weather?", "in Adyar over the last 7 days", "Adyar", None, 7),
    ("ravi.kumar", "How does rain affect deliveries in Porur?", "in Adyar over the last 7 days", "Adyar", None, 7),
    ("ravi.kumar", "How is the weather today?", "in Adyar over the last 7 days", "Adyar", None, 7),
])
def test_numbers_cover_what_was_asked_and_no_more(chat, app, adyar_differs, username, question, scope, area, agent, days):
    reply = chat(question, username)
    summary = reply["context_data"]["summary"]
    with app.app_context():
        averages, lost = _expected(area, agent, days)
    assert scope in reply["reply"]
    assert {k: summary[f"{k}_avg_success"] for k in averages} == pytest.approx(averages, abs=1e-3)
    assert summary["estimated_revenue_lost_to_weather_inr"] == pytest.approx(lost, abs=0.01)


def test_a_follow_up_about_other_weather_gets_the_numbers(app, manager_user):
    history = [{"role": "user", "text": "What is the success rate in light rain?"}]
    with app.app_context():
        result = answer_query(manager_user, "and what about heavy rain?", history)
    assert "predicted by the AI" in result["answer"]


# ── orders and decisions in some weather ─────────────────────────────────────

def _parse(question):
    return records.parse(question, extract_filters(question))


@pytest.mark.parametrize("question, expected", [
    # orders the weather stopped, by the reason saved on them
    ("How many orders failed because of rain?", Plan("count", "orders", "failed", reasons=("weather",))),
    ("how many orders were postponed due to rain", Plan("count", "orders", "postponed", reasons=("weather",))),
    ("how many orders were not delivered due to rain", Plan("count", "orders", reasons=("weather",))),
    ("rain la how many order cancel", Plan("count", "orders", reasons=("weather",))),
    ("What percentage of orders failed due to rain?", Plan("count", "orders", "failed", reasons=("weather",))),
    ("Which area is most affected by rain?", Plan("count", "orders", group="area", reasons=("weather",))),
    ("which agent has the most failed orders because of rain", Plan("count", "orders", "failed", "agent", reasons=("weather",))),
    ("Show orders cancelled due to rain", Lookup("orders", reasons=("weather",))),
    ("Which orders are affected by rain?", Lookup("orders", reasons=("weather",))),
    ("orders delayed by rain", Lookup("orders", reasons=("weather",))),
    ("Do I have any orders postponed because of rain?", Lookup("orders", "postponed", reasons=("weather",))),
    # decisions, by the weather when they were made
    ("how many NO-GOs in heavy rain", Plan("count", "decisions", weather="heavy_rain")),
    ("NO-GO rate in rain", Plan("rate", "decisions", weather="rain")),
    ("how many GO decisions on clear days", Plan("count", "decisions", weather="clear")),
    ("How many NO-GOs were caused by rain?", Plan("factors", "decisions", reasons=("weather",))),
    # the weather during a delivery isn't saved
    ("Which agent performs best in the rain?", Plan("unrecorded", "orders", weather="rain")),
    ("how many orders were delivered in the rain?", Plan("unrecorded", "orders", weather="rain")),
    ("which area is best in rain", Plan("unrecorded", "orders", weather="rain")),
    # rules, advice and explanations aren't in the database
    ("What do we do with orders cancelled due to rain?", None),
    ("Can you list orders to defer due to rain?", None),
    ("Which orders are not safe to deliver due to rain?", None),
    ("why are orders delayed by rain", None),
    ("past decisions in heavy rain", None),
    # nothing to do with weather
    ("show orders for Raina", Lookup("orders")),
    ("show failed orders", Lookup("orders", "failed")),
])
def test_what_a_question_about_orders_is_held_to(question, expected):
    assert _parse(question) == expected


@pytest.mark.parametrize("question, by_deadline", [
    ("orders postponed due to rain yesterday", False),
    ("show failed orders due to traffic yesterday", False),
    ("which orders are due today", True),
    ("which orders are due to arrive today", True),  # once read as "because of"
    ("which orders are due to be delivered today", True),
])
def test_what_due_to_means(question, by_deadline):
    assert _parse(question).by_deadline is by_deadline


def test_an_order_due_to_be_delivered_is_not_a_delivered_one():
    assert _parse("which orders are due to be delivered today") == Lookup("orders", "open", by_deadline=True)


@pytest.fixture()
def typed_reasons(app):
    """The seed has no order that failed because of weather, and agents type freely."""
    from app.extensions import db
    from app.models import Order
    from app.models.order import OrderStatus

    reasons = ["Road flooded, could not pass", "raining heavily", "Rainbow Nagar, address not found", "phone switched off"]
    with app.app_context():
        failed = Order.query.filter_by(status=OrderStatus.FAILED).order_by(Order.id)
        orders = failed.filter(Order.area == "Adyar").limit(1).all() + failed.filter(Order.area != "Adyar").limit(3).all()
        before = [o.failure_reason for o in orders]
        for order, reason in zip(orders, reasons, strict=True):
            order.failure_reason = reason
        db.session.commit()
        yield [o.order_number for o in orders]
        for order, reason in zip(orders, before, strict=True):
            order.failure_reason = reason
        db.session.commit()


def _by_status(status, area=None):
    from app.models import Order

    return [o for o in Order.query.all() if o.status.value == status and area in (None, o.area)]


@pytest.mark.parametrize("username, area, rained_off", [("manager", None, 2), ("ravi.kumar", "Adyar", 1)])
def test_orders_are_counted_by_their_saved_reason(chat, app, typed_reasons, username, area, rained_off):
    """Regression: every failed order was counted, whatever had stopped it."""
    from app.models import User

    question = "How many orders failed because of rain?"
    with app.app_context():
        failed, postponed = _by_status("failed", area), _by_status("postponed", area)
        rain_postponed = [o for o in postponed if "rain" in o.failure_reason.lower()]
        assistant = answer_query(User.query.filter_by(username=username).first(), question)["answer"]
    assert 0 < rained_off < len(failed) and rain_postponed
    assert f"for {rained_off} of {len(failed)} failed order" in assistant
    assert f"and {len(rain_postponed)} of {len(postponed)} postponed order" in assistant
    assert chat(question, username)["reply"] == assistant


@pytest.mark.parametrize("username, area", [("manager", None), ("ravi.kumar", "Adyar")])
def test_only_orders_the_weather_stopped_are_listed(app, typed_reasons, username, area):
    import re

    from app.models import Order, User

    with app.app_context():
        answer = answer_query(User.query.filter_by(username=username).first(), "Show orders cancelled due to rain")["answer"]
        listed = Order.query.filter(Order.order_number.in_(re.findall(r"LM-\d+", answer))).all()
        expected = [
            o for s in ("failed", "postponed") for o in _by_status(s, area)
            if "rain" in o.failure_reason.lower() and "Rainbow" not in o.failure_reason or "flooded" in o.failure_reason
        ]
        assert answer.startswith(f"{len(expected)} failed or postponed order")
        assert listed and {o.id for o in listed} <= {o.id for o in expected}


def test_an_empty_list_says_what_the_orders_were_stopped_by(app, manager_user):
    # As on the live site: nothing failed because of rain, but orders were postponed.
    with app.app_context():
        total = len(_by_status("failed"))
        answer = answer_query(manager_user, "which orders failed because of rain")["answer"]
    assert f"for 0 of {total} failed orders (0%) and " in answer


def test_a_ranking_in_the_rain_is_not_made_up(chat, app):
    """Regression: agents were ranked on all their orders, rain or not."""
    from app.models import User

    reply = chat("Which agent performs best in the rain?")
    with app.app_context():
        agents = [u.name for u in User.query.all() if not u.is_manager]
    assert "doesn't save what the weather was" in reply["reply"] and reply["context_data"]["rag_sources"] == []
    assert not [name for name in agents if name in reply["reply"]]


@pytest.mark.parametrize("question, categories", [
    ("How many NO-GOs in rain?", {"light_rain", "heavy_rain"}),
    ("How many NO-GOs in light rain?", {"light_rain"}),
    ("How many NO-GOs in clear weather?", {"clear"}),
])
def test_decisions_are_counted_by_the_weather_they_were_made_in(app, manager_user, question, categories):
    from app.models import Order
    from app.services.analytics_service import _weather_category

    with app.app_context():
        latest = [max(o.decisions, key=lambda d: d.id) for o in Order.query.all() if list(o.decisions)]
        expected = sum(d.decision.value == "NO-GO" and _weather_category(d.weather_snapshot) in categories for d in latest)
        answer = answer_query(manager_user, question)["answer"]
    assert answer.startswith(f"{expected} NO-GO order")


def test_an_answer_that_leaves_the_weather_out_says_so(app, manager_user):
    with app.app_context():
        aside = answer_query(manager_user, "It's raining, how many orders are pending?")["answer"]
        plain = answer_query(manager_user, "how many orders are pending?")["answer"]
    assert aside == f"{plain}\n\nThis doesn't take the weather into account."


def test_a_query_picked_by_gemini_is_held_to_the_weather_too(app, manager_user, monkeypatch):
    from app.rag import service

    monkeypatch.setattr(planner, "plan", lambda _: (Plan("count", "orders", "failed", "area"), None))
    state = {"question": "where did rain stop us failing", "filters": {}, "viewer": manager_user, "answer": None}
    with app.app_context():
        assert "saved reason" in service._plan_from_database(state)["answer"]


@pytest.mark.parametrize("question", ["Can you list orders to defer due to rain?", "Suggest postponements due to rain"])
def test_advice_on_what_to_postpone_keeps_its_own_reply(chat, question):
    """Regression: the first listed every order there is."""
    assert chat(question)["intent"] == ChatIntent.POSTPONE_QUERY
