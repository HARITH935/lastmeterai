"""
Index B — historical GO/NO-GO decision logs. One document per
Decision row, with structured metadata (date, agent_id, area, decision,
risk_level, order_number) for hybrid semantic + filter retrieval.

Supports a full backfill (reindex_all) and incremental upsert of a single
decision (upsert_decision), so new decisions can be indexed as they're
created without a full rebuild.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)


def _decision_to_document(decision):
    """Build a retrievable Document from a Decision row + its parent Order."""
    from app.rag.retrievers import date_int
    from app.rag.vectorstore import Document

    order = decision.order
    top_factors = decision.top_shap_factors
    factors_text = "; ".join(
        f"{name} {'+' if val >= 0 else ''}{val:.1f}%" for name, val in top_factors
    ) or "no individually significant factors (all |contribution| < 5%)"

    reschedule = decision.reschedule_suggestion or {}
    reschedule_text = ""
    if reschedule:
        reschedule_text = (
            f" Reschedule suggested: {reschedule.get('suggested_date', '?')}"
            f" ({reschedule.get('suggested_window', '?')}),"
            f" predicted success {round((reschedule.get('predicted_success_probability') or 0) * 100)}%"
            f" — {reschedule.get('reason', '')}"
        )

    weather = decision.weather_snapshot or {}
    weather_text = f" Weather at prediction time: {weather.get('description', 'unknown')}." if weather else ""

    text = (
        f"Order {order.order_number} in {order.area}, {order.city}. "
        f"Agent: {order.agent.name if order.agent else 'unassigned'}"
        f" (agent_id={order.agent_id}). "
        f"Decision: {decision.decision.value}, risk_score={decision.risk_score}"
        f" ({decision.risk_level.value} risk), "
        f"success_probability={round(decision.success_probability, 2)}. "
        f"Package: {order.package_size.value}, time window: {order.time_window.value},"
        f" residence: {order.residence_type.value}. "
        f"Top contributing factors: {factors_text}."
        f"{weather_text}{reschedule_text} "
        f"Decision made {decision.created_at.date().isoformat()} "
        f"(model {decision.model_name} v{decision.model_version})."
    )

    return Document(
        page_content=text,
        metadata={
            "decision_id": decision.id,
            "order_id": order.id,
            "order_number": order.order_number,
            "agent_id": order.agent_id or 0,
            "area": order.area,
            "decision": decision.decision.value,
            "risk_level": decision.risk_level.value,
            "date": decision.created_at.date().isoformat(),
            "date_int": date_int(decision.created_at.date().isoformat()),
            "citation": f"decision_log:{decision.id}",
        },
    )


def upsert_decision(decision) -> None:
    """Incrementally index a single decision — call this after a new
    Decision row is created, so Index B stays current without a full
    reindex. Silently no-ops on any embedding/index failure so it can never
    break the actual GO/NO-GO prediction pipeline."""
    from app.rag.service import is_syncing
    from app.rag.vectorstore import get_vectorstore, DECISION_COLLECTION

    if is_syncing():
        # Would queue behind the sync for the embedding rate limit and hold up
        # whoever is saving the decision. The next sync picks it up.
        return
    try:
        store = get_vectorstore(DECISION_COLLECTION)
        doc = _decision_to_document(decision)
        store.add_documents([doc], ids=[f"decision-{decision.id}"])
    except Exception as exc:
        log.warning("Could not index decision %s into RAG Index B: %s", decision.id, exc)


def _current_documents() -> tuple[list, list[str]]:
    """Documents and ids for every decision that belongs in the index.

    Newest first, capped. With API embeddings the cost of building the index
    scales with the row count — at the free tier's ~90 texts/minute an
    unbounded backfill would eventually take longer than anyone will wait for
    their first answer. Questions are mostly about recent patterns, so older
    rows earn their keep least. RAG_MAX_INDEXED_DECISIONS=0 indexes everything.
    """
    from sqlalchemy.orm import joinedload

    from app.config import Config
    from app.models import Decision, Order

    query = Decision.query.options(
        joinedload(Decision.order).joinedload(Order.agent)
    ).order_by(Decision.id.desc())
    if Config.RAG_MAX_INDEXED_DECISIONS:
        query = query.limit(Config.RAG_MAX_INDEXED_DECISIONS)
    decisions = query.all()
    return [_decision_to_document(d) for d in decisions], [f"decision-{d.id}" for d in decisions]


def sync() -> int:
    """Bring Index B in line with the database: embed new and changed
    decisions, drop ones that were deleted or aged out."""
    from app.rag.vectorstore import get_vectorstore, sync_collection, DECISION_COLLECTION

    return sync_collection(get_vectorstore(DECISION_COLLECTION), *_current_documents())


def reindex_all() -> int:
    """Full rebuild of Index B. Returns the number of decisions indexed."""
    from app.rag.vectorstore import get_vectorstore, DECISION_COLLECTION

    store = get_vectorstore(DECISION_COLLECTION)
    existing = store.get()["ids"]
    if existing:
        store.delete(ids=existing)
    docs, ids = _current_documents()
    if docs:
        store.add_documents(docs, ids=ids)

    log.info("Index B (decision_log) rebuilt: %d decisions.", len(docs))
    return len(docs)
