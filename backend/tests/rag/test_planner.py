"""Gemini's second chance: a checked form in, a fixed query out."""

import json

import pytest

from app.rag import generation, planner
from app.rag.analytics import GROUPS, METRICS, Plan, answer
from app.rag.service import answer_query


@pytest.fixture()
def gemini(monkeypatch):
    """Refuses the RAG prompt, then answers the planning prompt with `.form`."""
    import app.services.gemini_service as gs

    class Fake:
        form = "null"

        def __call__(self, prompt, api_key):
            return (self.form if "filling in this form" in prompt else generation._REFUSAL_TOKEN), 5

    fake = Fake()
    monkeypatch.setattr(gs, "_get_api_key", lambda: "key")
    monkeypatch.setattr(gs, "_call_gemini", fake)
    generation._answers.clear()
    yield fake
    generation._answers.clear()


QUESTION = "tell me the kind of parcel we carry out for past orders"


def test_would_be_refusal_is_answered_from_the_database(app, manager_user, gemini):
    gemini.form = '```json\n{"metric":"count","subject":"orders","group":"package_size"}\n```'
    with app.app_context():
        result = answer_query(manager_user, QUESTION)
    assert result["route"] == "analytics" and "Orders by package size" in result["answer"]


def test_refusal_stands_when_no_query_fits(app, manager_user, gemini):
    with app.app_context():
        result = answer_query(manager_user, QUESTION)
    assert result["answer"] == generation._NO_CONTEXT_REFUSAL and result["sources"] == []


def test_planned_query_is_still_limited_to_the_agents_area(app, agent_user, gemini):
    gemini.form = '{"metric":"count","subject":"orders","group":"area"}'
    with app.app_context():
        text = answer_query(agent_user, QUESTION)["answer"]
    assert "Adyar" in text and "Velachery" not in text


@pytest.mark.parametrize("form", [
    {"metric": "DROP TABLE orders", "subject": "orders"},
    {"metric": "count", "subject": "users"},
    {"metric": "count", "subject": "orders", "group": "password_hash"},
    {"metric": "count", "subject": "orders", "status": "x"},
    {"metric": "rate", "subject": "orders"},
])
def test_anything_outside_the_form_is_discarded(form):
    assert planner._validate(form) is None


def test_every_allowed_form_runs(app, manager_user):
    with app.app_context():
        for metric in METRICS:
            for subject in ("orders", "decisions"):
                for group in (None, *GROUPS):
                    for status in (None, "failed"):
                        form = {"metric": metric, "subject": subject, "group": group, "status": status}
                        found = planner._validate(json.loads(json.dumps(form)))
                        if found:
                            text, _ = answer(found[0], {}, manager_user)
                            assert "[sql:" in text, form


@pytest.mark.parametrize("reply, expected", [
    ('{"metric": "count", "subject": "orders", "status": null, "ascending": true}',
     {"metric": "count", "subject": "orders", "status": None, "ascending": True}),
    ('```json\n{\n  "\nmetric": "rate",\n "decision": "NO-GO"}```', {"metric": "rate", "decision": "NO-GO"}),
    ("null", {}),
])
def test_form_is_read_even_when_the_json_is_malformed(reply, expected):
    assert planner._read_form(reply) == expected
