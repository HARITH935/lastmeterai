"""AI Chat and the dashboard assistant must agree on counts and rankings."""

import pytest

from app.models.chat_history import ChatIntent
from app.rag.service import answer_query
from app.services import chat_service


@pytest.fixture()
def ask(app, monkeypatch):
    from app.models import User

    def _ask(message, intent):
        monkeypatch.setattr(chat_service.intent_predictor, "predict_intent", lambda _: (intent, 0.99))
        with app.app_context():
            user = User.query.filter_by(username="manager").first()
            return chat_service.handle_chat_message(user, message), answer_query(user, message)
    return _ask


@pytest.mark.parametrize("message, intent", [
    ("who is best agent?", ChatIntent.AGENT_PERFORMANCE),
    ("which area has the most failed orders", ChatIntent.AREA_RISK),
    ("how many orders today", ChatIntent.ORDER_STATUS),
])
def test_both_chats_give_the_same_numbers(ask, message, intent):
    chat, rag = ask(message, intent)
    assert rag["route"] == "analytics" and chat["reply"] == rag["answer"]


@pytest.mark.parametrize("message, intent", [
    ("How much will I earn today?", ChatIntent.EARNINGS_QUERY),
    ("total earnings from deliveries", ChatIntent.EARNINGS_QUERY),
    ("Is it raining in Adyar?", ChatIntent.WEATHER_QUERY),
    ("How is Ravi doing?", ChatIntent.AGENT_PERFORMANCE),
    ("Which orders should be postponed?", ChatIntent.POSTPONE_QUERY),
])
def test_other_questions_keep_their_own_reply(ask, message, intent):
    assert ask(message, intent)[0]["intent"] == intent
