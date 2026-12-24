"""Filters must narrow the search itself, for vectors and keywords alike."""

from types import SimpleNamespace

from app.rag.retrievers import search_historical
from app.rag.router import extract_filters, resolve_agent


def _records(sources):
    from app.extensions import db
    from app.models import Decision
    return [db.session.get(Decision, int(s["citation"].split(":")[1])) for s in sources]


def test_date_filter_finds_records_ranking_outside_the_top_k(app):
    """Regression: dates were applied after taking the top k, so a day whose
    records weren't among the k best matches came back empty."""
    from datetime import datetime, timezone
    from app.extensions import db
    from app.models import Decision
    from app.rag import decision_indexer

    with app.app_context():
        target = Decision.query.order_by(Decision.id.desc()).first()
        original = target.created_at
        target.created_at = datetime(2020, 1, 15, 9, tzinfo=timezone.utc)
        db.session.commit()
        try:
            decision_indexer.sync()
            day = {"date_from": "2020-01-15", "date_to": "2020-01-15"}
            _, sources, _ = search_historical("deliveries", day, 1)
            assert [s["citation"] for s in sources] == [f"decision_log:{target.id}"]
        finally:
            target.created_at = original
            db.session.commit()
            decision_indexer.sync()


def test_agent_name_restricts_history(app):
    """Regression: a named agent was detected, then ignored."""
    with app.app_context():
        for question in ["past orders for agent Ravi", "orders for ravi kumar"]:
            filters = resolve_agent(question, extract_filters(question))
            _, sources, _ = search_historical(question, filters, 6)
            assert sources
            assert {r.order.agent.name for r in _records(sources)} == {"Ravi Kumar"}


def test_unknown_agent_yields_nothing_rather_than_everything(app):
    with app.app_context():
        filters = resolve_agent("orders for agent Zed", extract_filters("orders for agent Zed"))
        assert search_historical("orders", filters, 6)[1] == []


def test_agent_without_an_area_sees_no_records(app):
    from app.rag import analytics

    with app.app_context():
        viewer = SimpleNamespace(is_manager=False, area=None)
        assert search_historical("orders", {}, 6, viewer)[1] == []
        plan = analytics.parse("how many orders", {})
        assert "no matching records" in analytics.answer(plan, {}, viewer)[0]


def test_keyword_search_finds_an_exact_order_number(app):
    from app.rag.search import keyword_search
    from app.rag.vectorstore import DECISION_COLLECTION, get_vectorstore

    with app.app_context():
        hits = keyword_search(get_vectorstore(DECISION_COLLECTION), "LM-0007", 3, None)
    assert hits[0].metadata["order_number"] == "LM-0007"


def test_search_survives_embedding_outage(app, monkeypatch):
    from app.rag import vectorstore

    def _down():
        raise RuntimeError("embedding API down")

    with app.app_context():
        monkeypatch.setattr(vectorstore, "get_embeddings", _down)
        _, sources, best = search_historical("LM-0007", {}, 3)
    assert sources and best is None


def test_sync_embeds_only_what_changed(app):
    from app.rag import decision_indexer, sop_loader

    with app.app_context():
        decision_indexer.sync()
        assert decision_indexer.sync() == 0
        assert sop_loader.sync() == 0
