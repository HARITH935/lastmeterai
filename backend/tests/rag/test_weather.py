"""Weather questions: which ones get the numbers, and whose numbers they are."""

import pytest

from app.models.chat_history import ChatIntent
from app.rag import weather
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
