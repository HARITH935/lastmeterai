"""
Per-route retrieval.

- retrieve_policy            → Index A, vectors + keywords (no structured
                                filters apply to policy text).
- retrieve_historical         → Index B, vectors + keywords, both restricted
                                by one `where` filter: the question's area,
                                agent, decision and dates, always intersected
                                with the caller's role scope (agent → own
                                area only, mirroring chat_service.py).
- build_live_decision_context → No retrieval at all — queries Order/Decision
                                directly and returns the SHAP breakdown
                                verbatim, per the "SHAP fed directly into
                                context, not retrieved" requirement.

Every function returns (context_blocks, sources) where context_blocks is a
list of plain-text strings to feed the generation prompt and sources is a
list of {citation, description} dicts for the response's cited-sources list.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)


NO_AREA = "(no area assigned)"


def area_scope(user) -> str | None:
    """The one area this user may see, or None for no restriction. An agent
    without an area gets a value matching nothing: not knowing what they may
    see must not mean they see everything."""
    if user is None or user.is_manager:
        return None
    return user.area or NO_AREA


def _search(collection: str, query: str, k: int, where: dict | None, describe):
    """(blocks, sources, best similarity) — similarity is None if unknown."""
    from app.rag.search import HybridRetriever

    docs = HybridRetriever(collection=collection, k=k, where=where).invoke(query)
    blocks = [f"[{d.metadata['citation']}] {d.page_content}" for d in docs]
    sources = [{"citation": d.metadata["citation"], "description": describe(d.metadata)} for d in docs]
    return blocks, sources, docs[0].metadata["best_similarity"] if docs else 0.0


def search_policy(query: str, k: int):
    from app.rag.vectorstore import SOP_COLLECTION

    return _search(
        SOP_COLLECTION, query, k, None,
        lambda m: m.get("source_title") or m.get("source", "SOP"),
    )


def _where(filters: dict, user) -> dict | None:
    """Every condition is applied before ranking, so the top results are drawn
    from matching records only — never ranked first and filtered down after,
    which returned nothing whenever the best matches fell outside the filter."""
    clauses = []
    area = area_scope(user) or filters.get("area")
    if area:
        clauses.append({"area": area})
    if filters.get("agent_ids"):
        clauses.append({"agent_id": {"$in": filters["agent_ids"]}})
    if filters.get("decision"):
        clauses.append({"decision": filters["decision"]})
    if filters.get("date_from"):
        clauses.append({"date_int": {"$gte": date_int(filters["date_from"])}})
    if filters.get("date_to"):
        clauses.append({"date_int": {"$lte": date_int(filters["date_to"])}})
    if not clauses:
        return None
    return clauses[0] if len(clauses) == 1 else {"$and": clauses}


def date_int(iso_date: str) -> int:
    """2026-12-24 → 20261224. Chroma only range-compares numbers."""
    return int(iso_date.replace("-", ""))


def search_historical(query: str, filters: dict, k: int, user=None):
    from app.rag.vectorstore import DECISION_COLLECTION

    if filters.get("agent_ids") == []:  # an agent was named, but doesn't exist
        return [], [], 0.0
    return _search(
        DECISION_COLLECTION, query, k, _where(filters, user),
        lambda m: f"Order {m.get('order_number', '?')} — {m.get('decision', '?')}",
    )


def retrieve_policy(query: str, k: int) -> tuple[list[str], list[dict]]:
    return search_policy(query, k)[:2]


def retrieve_historical(query: str, filters: dict, k: int, user=None) -> tuple[list[str], list[dict]]:
    return search_historical(query, filters, k, user)[:2]


def build_live_decision_context(filters: dict, user=None) -> tuple[list[str], list[dict]]:
    """Direct DB lookup — no vector retrieval. Finds the single most relevant
    Order/Decision matching the filters and returns its SHAP breakdown
    verbatim, exactly as computed by the model (not paraphrased/retrieved)."""
    from sqlalchemy import func
    from app.extensions import db
    from app.models import Order, Decision
    from app.rag.tracing import mask_contacts

    q = db.session.query(Order).join(Decision, Decision.order_id == Order.id)

    if filters.get("order_number"):
        q = q.filter(Order.order_number == filters["order_number"])
        # One order's decision is wanted whatever it was: "is LM-0002 a GO?"
        # must find it when the answer is no.
        filters = {}
    if "agent_ids" in filters:
        q = q.filter(Order.agent_id.in_(filters["agent_ids"]))
    if filters.get("area"):
        q = q.filter(Order.area == filters["area"])
    if filters.get("decision"):
        from app.models.decision import DecisionType
        q = q.filter(Decision.decision == DecisionType(filters["decision"]))
    if filters.get("date_from"):
        q = q.filter(func.date(Decision.created_at) >= filters["date_from"])
    if filters.get("date_to"):
        q = q.filter(func.date(Decision.created_at) <= filters["date_to"])

    own_area = area_scope(user)
    if own_area:
        q = q.filter(Order.area == own_area)

    order = q.order_by(Decision.created_at.desc()).first()
    if not order:
        return [], []

    decision = order.latest_decision
    if decision is None:
        return [], []

    top_factors = decision.top_shap_factors
    factors_text = "; ".join(
        f"{name}: {'+' if val >= 0 else ''}{val:.1f}% toward NO-GO" for name, val in top_factors
    ) or "no individually significant factors (all under 5% contribution)"

    citation = f"decision_log:{decision.id}"
    block = (
        f"[{citation}] LIVE DECISION — Order {order.order_number}, {order.area}, "
        f"agent {order.agent.name if order.agent else 'unassigned'}. "
        f"Decision: {decision.decision.value} "
        f"(risk_score={decision.risk_score}, {decision.risk_level.value} risk, "
        f"success_probability={round(decision.success_probability, 2)}). "
        f"SHAP factor breakdown (signed % contribution toward NO-GO): {factors_text}. "
        f"Decided {decision.created_at.date().isoformat()}. "
        f"Order status now: {order.status.value.replace('_', ' ')}"
        f"{f' ({mask_contacts(order.failure_reason)})' if order.failure_reason else ''}."
    )

    return [block], [{
        "citation": citation,
        "description": f"Live SHAP explanation — Order {order.order_number}",
    }]
