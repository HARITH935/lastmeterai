"""
RAG orchestrator — public entrypoint for the /api/rag/query route.

A LangChain pipeline, one step per function below:

    rewrite → route → (database | retrieve → rank) → generate

Each step takes and returns the same state dict, and each is its own span in
LangSmith. A step that settles the answer sets `answer`, and later steps pass
it through untouched.

The indexes are synced in the background, on first use and every few minutes
after: Render has no
persistent disk, so the numpy index starts empty after a restart, and either
backend can miss a decision whose incremental upsert failed.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from types import SimpleNamespace

from langchain_core.runnables import RunnableLambda

from app.rag.router import QueryRoute, classify, extract_filters, resolve_agent, resolve_customer

log = logging.getLogger(__name__)

ANALYTICS_ROUTE = "analytics"   # counts, rates and rankings
RECORDS_ROUTE = "live_records"  # specific orders, agents, alerts, activity

_SYNC_INTERVAL = 300
_synced_at: float | None = None
_sync_lock = threading.Lock()

_STILL_INDEXING = (
    "Note: past decisions are still being indexed after a restart, so this may "
    "be incomplete. Try again in a few minutes."
)

_LOGIN_RE = re.compile(r"\b(passwords?|passcodes?|usernames?|credentials?|login (?:details?|info\w*|id))\b", re.I)
_LOGIN_REFUSAL = "I can't see or share passwords or login details."

# Filters that already restrict history to relevant records, so a low text
# similarity ("anything in Adyar yesterday?") says nothing about relevance.
_NARROWING = ("area", "agent_ids", "date_from", "date_to", "order_number")


def is_syncing() -> bool:
    return _sync_lock.locked()


def _sync(app) -> None:
    """Refresh both indexes. The caller holds _sync_lock; this releases it."""
    global _synced_at
    from app.rag import sop_loader, decision_indexer

    try:
        with app.app_context():
            sop_loader.sync()
            decision_indexer.sync()
    except Exception as exc:
        log.warning("Index sync failed (%s) — searching what is already indexed.", exc)
    finally:
        _synced_at = time.monotonic()
        _sync_lock.release()


def _ensure_indexed() -> None:
    """Start a sync if one is due, without making the question wait for it.

    Embedding every decision takes minutes at the API's rate limit. Until it
    finishes, questions search what is indexed so far. Only the handful of
    policy chunks is waited for, so there is always something to search. The
    lock keeps two questions from embedding the same records twice.
    """
    from flask import current_app

    from app.config import Config
    from app.rag import sop_loader
    from app.rag.vectorstore import collection_count, SOP_COLLECTION

    due = _synced_at is None or time.monotonic() - _synced_at >= _SYNC_INTERVAL
    if due and _sync_lock.acquire(blocking=False):
        app = current_app._get_current_object()
        if Config.RAG_SYNC_IN_BACKGROUND:
            threading.Thread(target=_sync, args=(app,), daemon=True).start()
        else:
            _sync(app)
    if collection_count(SOP_COLLECTION) == 0:
        sop_loader.sync()


# ── steps ────────────────────────────────────────────────────────────────────

def _rewrite(state: dict) -> dict:
    from app.rag.rewrite import rewrite

    question, inherit_from = rewrite(state["query"], state["history"])
    return {**state, "question": question, "inherit_from": inherit_from}


def _database_route(plan) -> str:
    from app.rag.records import Lookup

    return RECORDS_ROUTE if isinstance(plan, Lookup) else ANALYTICS_ROUTE


def database_query(question: str, filters: dict, user):
    """(fixed query answering this question or None, filters with names resolved)"""
    from app.rag import records

    filters = resolve_customer(question, resolve_agent(question, filters), user)
    return records.parse(question, filters), filters


def _route(state: dict) -> dict:
    from app.rag import dates, reasons

    question, earlier = state["question"], state["inherit_from"]
    if _LOGIN_RE.search(question):
        return {
            **state, "filters": {}, "plan": None, "answer": _LOGIN_REFUSAL, "sources": [],
            "route": QueryRoute.POLICY_LOOKUP.value,
        }
    filters = extract_filters(question)
    if earlier:
        inherited = extract_filters(earlier)
        if filters.get("agent_id") or filters.get("agent_name"):
            inherited.pop("agent_id", None)
            inherited.pop("agent_name", None)
        if dates.given(filters):
            inherited = dates.undated(inherited)
        filters = {**inherited, **filters}

    plan, filters = database_query(question, filters, state["viewer"])
    if earlier and "agent_ids" not in filters:
        filters = resolve_agent(earlier, filters)
    if plan is None and earlier:
        plan, filters = database_query(earlier, filters, state["viewer"])
        plan = reasons.follow_up(plan, question, filters)
    plan = plan or state["otherwise"]
    route = _database_route(plan) if plan else classify(question, filters).value
    return {**state, "filters": filters, "route": route, "plan": plan}


def _database(state: dict) -> dict:
    from app.rag import analytics, reasons, records, wording
    from app.rag.retrievers import area_scope

    if state["plan"] is None:
        return state
    plan, filters = analytics.settle(state["plan"], state["filters"])
    source = records if isinstance(plan, records.Lookup) else analytics
    answer, sources = source.answer(plan, filters, state["viewer"])
    unknown = wording.no_such_status(state["question"])
    if unknown and state["plan"].status and not state["plan"].reasons:
        answer = f'The app has no "{unknown}" status. An order that can\'t be delivered is saved as failed or postponed.\n\n{answer}'
    note = reasons.overlooked(state["plan"], state["question"], state["filters"])
    if note:
        answer = f"{answer}\n\n{note}"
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
    # Only the first sync since startup: later ones refresh a complete index.
    state = {**state, "still_indexing": _synced_at is None and is_syncing()}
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


def _plan_from_database(state: dict) -> dict | None:
    from app.rag import planner, reasons

    found = planner.plan(state["question"])
    if not found:
        return None
    plan, decision = found
    filters = {**state["filters"], **({"decision": decision} if decision else {})}
    plan = reasons.narrow(plan, state["question"], filters)
    return _database({**state, "plan": plan, "filters": filters, "route": _database_route(plan)}) if plan else None


def _generate(state: dict) -> dict:
    if state.get("answer"):
        return state
    if state.get("missing_order"):
        return {**state, "answer": _missing_order_answer(state)}
    from app.rag.generation import _NO_CONTEXT_REFUSAL, cited_sources, generate_answer

    answer, tokens = generate_answer(state["question"], state["blocks"], state["sources"])
    if answer == _NO_CONTEXT_REFUSAL:
        # The text sources don't hold it, but the database might.
        planned = _plan_from_database(state)
        if planned:
            return {**planned, "tokens_used": tokens}
    # Listing sources under "I don't know" would suggest they held the answer.
    sources = [] if answer == _NO_CONTEXT_REFUSAL else cited_sources(answer, state["sources"])
    used_history = not sources or any(s["citation"].startswith("decision_log:") for s in sources)
    if state.get("still_indexing") and used_history:
        answer = f"{answer}\n\n{_STILL_INDEXING}"
    return {**state, "answer": answer, "tokens_used": tokens, "sources": sources}


def _step(fn, name: str):
    return RunnableLambda(fn).with_config(run_name=name)


_pipeline = (
    _step(_rewrite, "rewrite")
    | _step(_route, "route")
    | _step(_database, "database")
    | _step(_retrieve, "retrieve")
    | _step(_rank, "rank")
    | _step(_generate, "generate")
).with_config(run_name="rag")


def answer_query(user, query: str, history: list[dict] | None = None, otherwise=None) -> dict:
    """
    Parameters
    ----------
    user    : authenticated User ORM object (role-scopes everything retrieved)
    query   : raw natural-language question
    history : earlier turns, oldest first, as {"role", "text"} — used only to
              make sense of follow-up questions
    otherwise : the fixed query to run if the wording rules find none, for a
                caller that knows what the question is about

    Returns
    -------
    dict with keys: answer, route, filters_applied, sources, tokens_used
    """
    from app.rag.tracing import trace_context

    # Only what scoping needs, so the ORM user never travels through the chain.
    viewer = SimpleNamespace(
        id=getattr(user, "id", None),
        is_manager=user is None or user.is_manager,
        area=getattr(user, "area", None),
    )
    state = {"query": query, "history": history or [], "viewer": viewer, "otherwise": otherwise}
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
