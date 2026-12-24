"""Follow-ups, refusal, citation checking, caching, reranking and trace masking."""

import pytest

from app.rag import generation, reranker, rewrite, tracing
from app.rag.service import answer_query

SOURCES = [{"citation": "SOP:a#0", "description": ""}, {"citation": "decision_log:1", "description": ""}]
BLOCKS = ["[SOP:a#0] Policy A.", "[decision_log:1] Order LM-0001."]


@pytest.fixture()
def gemini(monkeypatch):
    """A fake Gemini: set `.reply`, read `.prompts`."""
    import app.services.gemini_service as gs

    class Fake:
        reply, prompts = "", []

        def __call__(self, prompt, api_key):
            self.prompts.append(prompt)
            return self.reply, 7

    fake = Fake()
    fake.prompts = []
    monkeypatch.setattr(gs, "_get_api_key", lambda: "key")
    monkeypatch.setattr(gs, "_call_gemini", fake)
    generation._answers.clear()
    yield fake
    generation._answers.clear()


# ── citations ──

def test_invented_citations_are_removed(gemini):
    gemini.reply = "True [SOP:a#0]. False [decision_log:999]. Both [SOP:a#0, decision_log:1]."
    answer, _ = generation.generate_answer("q", BLOCKS, SOURCES)
    assert answer == "True [SOP:a#0]. False. Both [SOP:a#0] [decision_log:1]."


def test_uncited_answer_is_replaced_by_the_sources(gemini):
    gemini.reply = "Trust me."
    answer, _ = generation.generate_answer("q", BLOCKS, SOURCES)
    assert "Trust me" not in answer and "[SOP:a#0]" in answer


def test_model_refusal_becomes_the_standard_refusal(gemini):
    gemini.reply = "NOT_ENOUGH_INFORMATION"
    assert generation.generate_answer("q", BLOCKS, SOURCES)[0] == generation._NO_CONTEXT_REFUSAL


def test_only_cited_sources_are_listed(app, manager_user, gemini):
    gemini.reply = "Rain is one factor [SOP:weather-override-policy#0]."
    with app.app_context():
        result = answer_query(manager_user, "what is our weather override policy")
    assert [s["citation"] for s in result["sources"]] == ["SOP:weather-override-policy#0"]


# ── cache ──

def test_identical_prompt_is_answered_once(gemini):
    gemini.reply = "Yes [SOP:a#0]."
    first = generation.generate_answer("q", BLOCKS, SOURCES)
    second = generation.generate_answer("q", BLOCKS, SOURCES)
    assert len(gemini.prompts) == 1 and first[0] == second[0] and second[1] == 0


def test_users_with_different_records_never_share_an_answer(app, manager_user, agent_user, gemini):
    gemini.reply = "x"
    with app.app_context():
        for user in (manager_user, agent_user):
            answer_query(user, "show me recent delivery decisions")
    assert len(gemini.prompts) == 2
    assert "Velachery" not in gemini.prompts[1] and "T Nagar" not in gemini.prompts[1]


# ── refusal ──

def test_unrelated_question_is_refused_without_calling_gemini(app, manager_user, gemini):
    with app.app_context():
        result = answer_query(manager_user, "what is the capital of France?")
    assert result["answer"] == generation._NO_CONTEXT_REFUSAL
    assert result["sources"] == [] and gemini.prompts == []


# ── follow-ups ──

HISTORY = [{"role": "user", "text": "How many NO-GOs in Adyar?"}, {"role": "assistant", "text": "4"}]


def test_follow_up_is_rewritten(app, manager_user, gemini):
    gemini.reply = "How many NO-GOs in Velachery?"
    with app.app_context():
        result = answer_query(manager_user, "what about Velachery?", HISTORY)
    assert result["route"] == "analytics" and result["filters_applied"]["area"] == "Velachery"


def test_follow_up_works_without_gemini(app, manager_user):
    with app.app_context():
        result = answer_query(manager_user, "what about Velachery?", HISTORY)
    assert result["route"] == "analytics" and "NO-GO" in result["answer"] and "Velachery" in result["answer"]


def test_standalone_question_spends_no_rewrite(gemini):
    assert rewrite.rewrite("what are the risk bands", HISTORY) == ("what are the risk bands", None)
    assert gemini.prompts == []


def test_malformed_history_is_ignored():
    assert rewrite.clean_history("x") == []
    assert rewrite.clean_history([1, {"role": "system", "text": "x"}, {"role": "user", "text": 5}]) == []
    assert len(rewrite.clean_history([{"role": "user", "text": "a" * 9999}])[0]["text"]) == rewrite.MAX_CHARS


# ── reranking ──

def test_cohere_order_is_used_and_failure_is_harmless(monkeypatch):
    import requests
    from app.config import Config

    class Response:
        def raise_for_status(self): pass
        def json(self): return {"results": [{"index": 1}, {"index": 0}]}

    monkeypatch.setattr(Config, "COHERE_API_KEY", "key")
    monkeypatch.setattr(requests, "post", lambda *a, **k: Response())
    assert reranker.rerank("q", BLOCKS, SOURCES, 2)[0] == BLOCKS[::-1]

    def _down(*a, **k):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(requests, "post", _down)
    assert reranker.rerank("q", BLOCKS, SOURCES, 2) is None


# ── tracing ──

def test_traces_carry_every_step_and_no_personal_details(app, manager_user, monkeypatch):
    """Captures what would be sent to LangSmith and looks for real names."""
    import json
    from langsmith import Client
    from app.config import Config
    from app.models import Order

    sent = []

    class Session:
        """Stands in for the HTTP session, below the client's own masking."""
        def request(self, method, url, **kwargs):
            sent.append(kwargs.get("data") or b"")
            raise ConnectionError("not sending")
        def mount(self, *a): pass
        def close(self): pass

    monkeypatch.setattr(Config, "LANGSMITH_TRACING", True)
    monkeypatch.setattr(Config, "LANGSMITH_API_KEY", "key")
    client = Client(api_key="key", session=Session(), auto_batch_tracing=False,
                    hide_inputs=tracing.redact, hide_outputs=tracing.redact)
    monkeypatch.setattr(tracing, "_client", client)

    with app.app_context():
        customer = Order.query.first().customer_name
        answer_query(manager_user, f"orders for Ravi Kumar, customer {customer}, 98765 43210")
    body = b"".join(d if isinstance(d, bytes) else json.dumps(d).encode() for d in sent).decode()
    for step in ("rewrite", "route", "retrieve", "rank", "generate"):
        assert f'"{step}"' in body, step
    assert "[name]" in body and "[phone]" in body
    for private in ("Ravi", customer, "98765"):
        assert private not in body, private


def test_tracing_stays_off_without_a_key(monkeypatch):
    """Even with LANGSMITH_TRACING in the environment, which LangChain reads."""
    from langsmith.utils import tracing_is_enabled
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    with tracing.trace_context():
        assert not tracing_is_enabled()
