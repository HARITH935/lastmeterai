"""
RAG orchestrator — public entrypoint for the /api/rag/query route.

A LangChain pipeline, one step per function below:

    rewrite → route → (analytics | retrieve → rank) → generate

Each step takes and returns the same state dict, and each is its own span in
LangSmith. A step that settles the answer sets `answer`, and later steps pass
it through untouched.

The indexes are synced on first use and every few minutes after: Render has no
persistent disk, so the numpy index starts empty after a restart, and either
backend can miss a decision whose incremental upsert failed.
"""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace

from langchain_core.runnables import RunnableLambda

from app.rag.router import QueryRoute, classify, extract_filters, resolve_agent

log = logging.getLogger(__name__)

ANALYTICS_ROUTE = "analytics"

_SYNC_INTERVAL = 300
_synced_at: float | None = None

# Filters that already restrict history to relevant records, so a low text
# similarity ("anything in Adyar yesterday?") says nothing about relevance.
_NARROWING = ("area", "agent_ids", "date_from", "order_number")


def _ensure_indexed() -> None:
    global _synced_at
    if _synced_at is not None and time.monotonic() - _synced_at < _SYNC_INTERVAL:
        return
    from app.rag import sop_loader, decision_indexer
    from app.rag.vectorstore import collection_count, DECISION_COLLECTION, SOP_COLLECTION

    try:
        sop_loader.sync()
        decision_indexer.sync()
    except Exception as exc:
        # A failed refresh shouldn't take down search over what is already
        # indexed. With nothing indexed there is nothing to fall back to.
        if not (collection_count(SOP_COLLECTION) or collection_count(DECISION_COLLECTION)):
            raise
        log.warning("Index sync failed (%s) — searching the existing index.", exc)
    _synced_at = time.monotonic()


# ── steps ────────────────────────────────────────────────────────────────────

def _rewrite(state: dict) -> dict:
    from app.rag.rewrite import rewrite

    question, inherit_from = rewrite(state["query"], state["history"])
    return {**state, "question": question, "inherit_from": inherit_from}


def _route(state: dict) -> dict:
    from app.rag import analytics

    question, earlier = state["question"], state["inherit_from"]
    filters = extract_filters(question)
    if earlier:
        inherited = extract_filters(earlier)
        if filters.get("agent_id") or filters.get("agent_name"):
            inherited.pop("agent_id", None)
            inherited.pop("agent_name", None)
        filters = {**inherited, **filters}

    filters = resolve_agent(question, filters)
    if earlier and "agent_ids" not in filters:
        filters = resolve_agent(earlier, filters)
    plan = analytics.parse(question, filters)
    if plan is None and earlier:
        plan = analytics.parse(earlier, filters)
    route = ANALYTICS_ROUTE if plan else classify(question, filters).value
    return {**state, "filters": filters, "route": route, "plan": plan}


def _analytics(state: dict) -> dict:
    from app.rag import analytics
    from app.rag.retrievers import area_scope

    if state["plan"] is None:
        return state
    answer, sources = analytics.answer(state["plan"], state["filters"], state["viewer"])
    asked, own = state["filters"].get("area"), area_scope(state["viewer"])
    if own and asked and asked != own:
        answer = f"You can only see your own area, so this covers {own} and not {asked}.\n\n{answer}"
    return {**state, "answer": answer, "sources": sources}


def _retrieve(state: dict) -> dict:
    """Collect candidate blocks. A named order answers from its own stored
    record; everything else searches both indexes, because the wording can't
    reliably say which one holds the answer."""
    if state.get("answer"):
        return state
    from app.config import Config
    from app.rag import reranker, search
    from app.rag.generation import _NO_CONTEXT_REFUSAL
    from app.rag.retrievers import build_live_decision_context, search_historical, search_policy

    question, filters, viewer = state["question"], state["filters"], state["viewer"]
    missing_order = None
    if state["route"] == QueryRoute.LIVE_DECISION_EXPLANATION.value and filters.get("order_number"):
        blocks, sources = build_live_decision_context(filters, viewer)
        if blocks:
            return {**state, "blocks": blocks, "sources": sources}
        missing_order = filters["order_number"]

    _ensure_indexed()
    # A reranker can sort a wider pool; without one, extra candidates are noise.
    k = Config.RAG_TOP_K * 2 if reranker.is_enabled() else Config.RAG_TOP_K
    p_blocks, p_sources, p_best = search_policy(question, k)
    h_blocks, h_sources, h_best = search_historical(question, filters, k, viewer)

    narrowed = h_blocks and any(filters.get(key) for key in _NARROWING)
    known = [s for s in (p_best, h_best) if s is not None]
    if known and not narrowed and max(known) < search.min_similarity():
        return {**state, "answer": _NO_CONTEXT_REFUSAL, "sources": []}

    return {
        **state,
        "missing_order": missing_order,
        "blocks": p_blocks + h_blocks,
        "sources": p_sources + h_sources,
        "policy_count": len(p_blocks),
    }


def _rank(state: dict) -> dict:
    """Cut the candidates down to what the model will read."""
    if state.get("answer") or "policy_count" not in state:
        return state
    from app.config import Config
    from app.rag.reranker import rerank

    blocks, sources, top_k = state["blocks"], state["sources"], Config.RAG_TOP_K
    ranked = rerank(state["question"], blocks, sources, top_k)
    if ranked is None:
        # Truncating the combined list would hand every slot to policy docs,
        # which come first. Split the budget so both sources reach the model.
        half, split = max(1, top_k // 2), state["policy_count"]
        keep = [*range(min(half, split)), *range(split, min(split + half, len(blocks)))]
        ranked = [blocks[i] for i in keep], [sources[i] for i in keep]
    return {**state, "blocks": ranked[0], "sources": ranked[1]}


def _missing_order_answer(state: dict) -> str:
    """Without this, someone asking about an order outside their area gets a
    confident answer about a different order, with nothing saying so.

    The related records are listed, not synthesized: asking the model about an
    order that isn't there, over *other* orders, produces either a second
    refusal or prose about the wrong order."""
    from app.rag.generation import _fallback_answer

    order = state["missing_order"]
    is_agent = not state["viewer"].is_manager
    notice = (
        f"I don't have a decision record for {order} that you can "
        f"access — it may not exist, or it may be outside your area."
        if is_agent
        else f"I couldn't find a decision record for {order}."
    )
    if not state["sources"]:
        return notice
    heading = "Related decisions from your area:" if is_agent else "Related decisions:"
    return f"{notice}\n\n{heading}\n\n{_fallback_answer(state['blocks'], state['sources'], lead_in=False)}"


def _generate(state: dict) -> dict:
    if state.get("answer"):
        return state
    if state.get("missing_order"):
        return {**state, "answer": _missing_order_answer(state)}
    from app.rag.generation import _NO_CONTEXT_REFUSAL, cited_sources, generate_answer

    answer, tokens = generate_answer(state["question"], state["blocks"], state["sources"])
    # Listing sources under "I don't know" would suggest they held the answer.
    sources = [] if answer == _NO_CONTEXT_REFUSAL else cited_sources(answer, state["sources"])
    return {**state, "answer": answer, "tokens_used": tokens, "sources": sources}


def _step(fn, name: str):
    return RunnableLambda(fn).with_config(run_name=name)


_pipeline = (
    _step(_rewrite, "rewrite")
    | _step(_route, "route")
    | _step(_analytics, "analytics")
    | _step(_retrieve, "retrieve")
    | _step(_rank, "rank")
    | _step(_generate, "generate")
).with_config(run_name="rag")


def answer_query(user, query: str, history: list[dict] | None = None) -> dict:
    """
    Parameters
    ----------
    user    : authenticated User ORM object (role-scopes everything retrieved)
    query   : raw natural-language question
    history : earlier turns, oldest first, as {"role", "text"} — used only to
              make sense of follow-up questions

    Returns
    -------
    dict with keys: answer, route, filters_applied, sources, tokens_used
    """
    from app.rag.tracing import trace_context

    # Only what scoping needs, so the ORM user never travels through the chain.
    viewer = SimpleNamespace(
        is_manager=user is None or user.is_manager, area=getattr(user, "area", None)
    )
    state = {"query": query, "history": history or [], "viewer": viewer}
    try:
        with trace_context():
            state = _pipeline.invoke(state)
    except Exception as exc:
        log.warning("RAG pipeline failed: %s", exc, exc_info=True)
        filters = extract_filters(query)
        return {
            "answer": "Search is temporarily unavailable — please try again shortly.",
            "route": classify(query, filters).value,
            "filters_applied": filters,
            "sources": [],
            "tokens_used": None,
        }
    return {
        "answer": state["answer"],
        "route": state["route"],
        "filters_applied": state["filters"],
        "sources": state["sources"],
        "tokens_used": state.get("tokens_used"),
    }
