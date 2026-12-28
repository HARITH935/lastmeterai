"""
Chat service — AI Chat pipeline (spec §2.11).

Pipeline per message:
  1. NLP intent classifier → (intent, confidence)
  2. If confidence < CONFIDENCE_THRESHOLD → reclassify as "general"
  3. Persist user ChatHistory row (intent + confidence stored)
  4. Fetch relevant context data for the detected intent
  5. Generate Gemini reply (falls back to intent template on any error)
  6. Persist assistant ChatHistory row (context_data + reply + token count)
  7. Return response dict

Role-scoping rules (mirrors the pattern in analytics_service.py):
  - Agent user  → data fetches filtered to their area (Order.area == user.area)
  - Manager     → unfiltered / full-team view
"""

from __future__ import annotations

import uuid
import logging

from app.extensions import db
from app.models import Order, Decision, User
from app.models.chat_history import ChatHistory, MessageRole, ChatIntent
from app.models.decision import DecisionType
from app.models.order import OrderStatus
from app.ml import intent_predictor
from app.ml.intent_predictor import CONFIDENCE_THRESHOLD

log = logging.getLogger(__name__)


# ── Context fetchers (one per intent) ─────────────────────────────────────────

def _ctx_order_status(user) -> dict:
    """
    Return the 5 most recent orders scoped by role.
    Agent: own area only.  Manager: all areas.
    """
    q = db.session.query(Order).order_by(Order.created_at.desc())
    if not user.is_manager:
        q = q.filter(Order.area == user.area)
    orders = q.limit(5).all()
    return {
        "scope": "all_areas" if user.is_manager else f"own_area ({user.area})",
        "recent_orders": [
            {
                "id": o.id,
                "order_number": o.order_number,
                "customer_name": o.customer_name,
                "area": o.area,
                "status": o.status.value,
                "time_window": o.time_window.value,
                "is_urgent": o.is_urgent,
            }
            for o in orders
        ],
    }


def _ctx_earnings_query(user) -> dict:
    from app.services import analytics_service
    return analytics_service.get_cost_savings(user, "week")


def _ctx_area_risk(_user) -> dict:
    from app.services import analytics_service
    return analytics_service.get_heatmap()


def _ctx_weather_query(user, message_text: str) -> dict:
    """An agent gets their own area only; a manager any area or agent they name."""
    from app.rag import weather
    from app.rag.router import extract_filters, resolve_agent
    return weather.impact(resolve_agent(message_text, extract_filters(message_text)), user)


def _ctx_postpone_query(user) -> dict:
    """
    Return recent NO-GO orders still in a PENDING or IN_TRANSIT state —
    these are the clearest candidates for postponement.
    Agent: own area.  Manager: all areas.
    """
    q = (
        db.session.query(Order)
        .join(Decision, Decision.order_id == Order.id)
        .filter(Decision.decision == DecisionType.NO_GO)
        .filter(Order.status.in_([OrderStatus.PENDING]))
        .order_by(Decision.created_at.desc())
    )
    if not user.is_manager:
        q = q.filter(Order.area == user.area)
    orders = q.limit(10).all()
    return {
        "scope": "all_areas" if user.is_manager else f"own_area ({user.area})",
        "no_go_candidates": [
            {
                "id": o.id,
                "order_number": o.order_number,
                "area": o.area,
                "status": o.status.value,
                "time_window": o.time_window.value,
                "risk_level": (
                    o.latest_decision.risk_level.value if o.latest_decision else None
                ),
                "success_probability": (
                    o.latest_decision.success_probability if o.latest_decision else None
                ),
            }
            for o in orders
        ],
    }


def _ctx_general(_user) -> dict:
    return {}


_CONTEXT_FETCHERS = {
    ChatIntent.ORDER_STATUS:          _ctx_order_status,
    ChatIntent.EARNINGS_QUERY:        _ctx_earnings_query,
    ChatIntent.AREA_RISK:             _ctx_area_risk,
    ChatIntent.POSTPONE_QUERY:        _ctx_postpone_query,
    ChatIntent.GENERAL:               _ctx_general,
}


# ── Main handler ───────────────────────────────────────────────────────────────

# These read from sources the numbers queries don't have, unless the question is
# about what was earned, orders or decisions in some weather, or orders stopped
# for some reason. "How much did we save?" is an earnings query too.
_KEEPS_OWN_REPLY = (ChatIntent.EARNINGS_QUERY, ChatIntent.WEATHER_QUERY)


def _topic(plan) -> str:
    """The intent shown for a question that one of RAG's fixed queries answers."""
    from app.rag.records import Lookup

    if isinstance(plan, Lookup):
        return ChatIntent.REASSIGN_SUGGESTION if plan.kind == "reassign" else ChatIntent.GENERAL
    if plan.metric == "earnings" or (plan.metric == "payment_total" and plan.status == "delivered"):
        return ChatIntent.EARNINGS_QUERY
    return ChatIntent.AGENT_PERFORMANCE if plan.metric == "performance" and plan.group == "agent" else ChatIntent.GENERAL


def _query_for(intent: str, question: str, filters: dict):
    """The fixed query for a question the classifier places but no wording rule
    knows, unless it asks for a policy."""
    from app.rag import analytics
    from app.rag.records import Lookup

    if filters.get("order_number") or analytics.is_policy_question(question) or analytics.names_rule(question):
        return None
    if intent == ChatIntent.REASSIGN_SUGGESTION:
        return Lookup("reassign")
    return analytics.Plan("performance", "orders", group="agent", everyone=True)


def _recent_turns(user, session_id: str, before_id: int) -> list[dict]:
    """The last few messages of this user's session, oldest first."""
    from app.rag.rewrite import MAX_TURNS, clean_history

    rows = (
        ChatHistory.query
        .filter(
            ChatHistory.user_id == user.id,
            ChatHistory.session_id == session_id,
            ChatHistory.id < before_id,
        )
        .order_by(ChatHistory.id.desc())
        .limit(MAX_TURNS)
        .all()
    )
    return clean_history([{"role": r.role.value, "text": r.message} for r in reversed(rows)])


def handle_chat_message(user, message_text: str, session_id: str | None = None) -> dict:
    """
    Process one chat message.

    Parameters
    ----------
    user        : authenticated User ORM object
    message_text: raw message string from the request body
    session_id  : optional UUID string (frontend groups messages by session).
                  If None, a new session UUID is generated.

    Returns
    -------
    dict with keys:
        user_message_id : int    — ChatHistory.id of the stored user row
        session_id      : str    — UUID used (generated if not supplied)
        intent          : str    — detected intent label (may be "general" via threshold)
        intent_confidence: float — raw classifier confidence (before threshold reclassification)
        threshold_applied: bool  — True if raw_intent was overridden to "general"
        context_data    : dict   — intent-relevant data fetched from the DB
        reply           : str    — Gemini-generated reply, or intent fallback template if Gemini unavailable
        model_loaded    : bool   — whether the intent classifier was available
    """
    from app.rag import reasons, weather
    from app.rag.router import extract_filters
    from app.rag.service import database_query

    if not session_id:
        session_id = str(uuid.uuid4())

    # 1. Classify intent
    raw_intent, confidence = intent_predictor.predict_intent(message_text)
    model_loaded = raw_intent is not None

    if raw_intent is None:
        # model absent — fall through to general
        effective_intent = ChatIntent.GENERAL
        confidence = 0.0
        threshold_applied = False
    elif confidence < CONFIDENCE_THRESHOLD:
        # low confidence — reclassify as general
        effective_intent = ChatIntent.GENERAL
        threshold_applied = True
    else:
        effective_intent = raw_intent
        threshold_applied = False

    # Counts, rankings and record lookups go to RAG's fixed queries whatever the
    # intent, so this chat and the dashboard assistant never give two answers to
    # one question.
    filters, by_rag, otherwise = extract_filters(message_text), False, None
    if weather.asks_for_numbers(message_text, filters):
        if effective_intent != ChatIntent.WEATHER_QUERY:
            # The wording decided this, so the classifier's score isn't about it.
            effective_intent, confidence, threshold_applied = ChatIntent.WEATHER_QUERY, 0.0, False
    elif (plan := database_query(message_text, filters, user)[0]) is not None and (
        reasons.covered(plan) or effective_intent not in _KEEPS_OWN_REPLY or _topic(plan) != ChatIntent.GENERAL
    ):
        by_rag, topic = True, _topic(plan)
        if topic not in (effective_intent, ChatIntent.GENERAL):
            confidence, threshold_applied = 0.0, False
        effective_intent = topic
    elif effective_intent in (ChatIntent.AGENT_PERFORMANCE, ChatIntent.REASSIGN_SUGGESTION):
        by_rag, otherwise = True, _query_for(effective_intent, message_text, filters)
        effective_intent = effective_intent if otherwise else ChatIntent.GENERAL
    elif effective_intent == ChatIntent.WEATHER_QUERY and (
        weather.asks_for_rule(message_text)
        # "How bad is the traffic?", which the classifier takes for weather.
        or (reasons.named(message_text) and not weather.mentioned(message_text))
    ):
        effective_intent = ChatIntent.GENERAL

    # 2. Persist user message
    user_row = ChatHistory(
        user_id=user.id,
        role=MessageRole.USER,
        message=message_text,
        intent=effective_intent,
        intent_confidence=round(confidence, 4) if confidence else None,
        session_id=session_id,
    )
    db.session.add(user_row)
    # Committed before the reply is generated, which can take many seconds: an
    # open write would lock every other request out of SQLite meanwhile.
    db.session.commit()

    # 3. Fetch context data
    try:
        if by_rag:
            context_data = {}  # filled in with the answer below
        elif effective_intent == ChatIntent.WEATHER_QUERY:
            context_data = _ctx_weather_query(user, message_text)
        else:
            context_data = _CONTEXT_FETCHERS.get(effective_intent, _ctx_general)(user)
    except Exception as exc:
        log.warning("Context fetch failed for intent %r: %s", effective_intent, exc)
        context_data = {"error": "context fetch failed", "detail": str(exc)}

    # 4. Generate reply. "general" (no confident intent match), and anything
    #    a fixed query answers, goes to the RAG pipeline instead of a static
    #    canned reply — grounded, cited answers from the database / SOP docs /
    #    decision history / live SHAP data.
    #    Every other intent keeps its existing fast, structured Gemini reply.
    user_role = "manager" if user.is_manager else "agent"
    if by_rag or effective_intent == ChatIntent.GENERAL:
        from app.rag.service import answer_query
        rag_result = answer_query(user, message_text, _recent_turns(user, session_id, user_row.id), otherwise)
        reply = rag_result["answer"]
        gemini_tokens = rag_result["tokens_used"]
        context_data = {
            "rag_route": rag_result["route"],
            "rag_sources": rag_result["sources"],
        }
    else:
        from app.services import gemini_service
        reply, gemini_tokens = gemini_service.generate_reply(
            user_role, effective_intent, context_data, message_text
        )

    # 5. Persist assistant row
    assistant_row = ChatHistory(
        user_id=user.id,
        role=MessageRole.ASSISTANT,
        message=reply,
        intent=None,
        intent_confidence=None,
        context_data=context_data,
        gemini_tokens_used=gemini_tokens,
        session_id=session_id,
    )
    db.session.add(assistant_row)
    db.session.commit()

    return {
        "user_message_id":   user_row.id,
        "session_id":        session_id,
        "intent":            effective_intent,
        "intent_confidence": round(confidence, 4) if confidence else 0.0,
        "threshold_applied": threshold_applied,
        "context_data":      context_data,
        "reply":             reply,
        "model_loaded":      model_loaded,
    }
