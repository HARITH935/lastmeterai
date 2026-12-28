"""Questions must not wait for the index, nor lock the database while waiting."""

import threading

import pytest

from app.rag import decision_indexer, service


@pytest.fixture()
def slow_sync(monkeypatch):
    """A first sync since startup that runs until the test releases it."""
    from app.config import Config

    release, runs = threading.Event(), []

    def _slow():
        runs.append(1)
        release.wait(20)

    monkeypatch.setattr(Config, "RAG_SYNC_IN_BACKGROUND", True)
    monkeypatch.setattr(service, "_synced_at", None)
    monkeypatch.setattr(decision_indexer, "sync", _slow)
    yield runs
    release.set()
    with service._sync_lock:  # wait for the thread to finish
        pass


def test_questions_are_answered_during_a_sync_which_runs_once(app, manager_user, slow_sync):
    with app.app_context():
        first = service.answer_query(manager_user, "show me recent NO-GO decisions")
        policy = service.answer_query(manager_user, "how is risk_score calculated")
    assert first["sources"] and service._STILL_INDEXING in first["answer"]
    assert policy["sources"]
    assert slow_sync == [1]


def test_saving_a_decision_does_not_queue_behind_a_sync(app, manager_user, slow_sync, monkeypatch):
    from app.models import Decision
    from app.rag import vectorstore

    with app.app_context():
        service.answer_query(manager_user, "show me recent NO-GO decisions")
        monkeypatch.setattr(vectorstore, "get_vectorstore", lambda *_: pytest.fail("embedded anyway"))
        decision_indexer.upsert_decision(Decision.query.first())


def test_chat_does_not_hold_the_database_while_answering(app, monkeypatch):
    """Regression: a second message failed with "database is locked"."""
    import sqlite3
    from app.extensions import db
    from app.models import User
    from app.services import chat_service

    def _answer(user, question, history, otherwise=None):
        other = sqlite3.connect(db.engine.url.database, timeout=0.2)
        other.execute("UPDATE users SET name = name WHERE id = 1")
        other.commit()
        other.close()
        return {"answer": "ok", "tokens_used": None, "route": "x", "sources": []}

    monkeypatch.setattr(service, "answer_query", _answer)
    monkeypatch.setattr(chat_service.intent_predictor, "predict_intent", lambda _: ("general", 1.0))
    with app.app_context():
        user = User.query.filter_by(username="manager").first()
        assert chat_service.handle_chat_message(user, "hello")["reply"] == "ok"
