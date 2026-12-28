"""
Follow-up questions. "What about Adyar?" can't be searched or routed on its
own, so it's rewritten into a full question using the conversation so far.

Only runs when a question looks like a follow-up, since each rewrite spends one
of the free tier's 20 daily Gemini calls.
"""

from __future__ import annotations

import logging
import re

log = logging.getLogger(__name__)

MAX_TURNS = 4
MAX_CHARS = 500

_FOLLOW_UP_RE = re.compile(
    r"^\s*(?:and|but|also|ok(?:ay)?|what about|how about|same|then|because|due to|why(?:\s+(?:not|so))?\s*\??$)\b"
    r"|^\s*why\s*\?*\s*$"
    r"|\b(?:it|its|that|those|them|they|this one|the same|that one)\b",
    re.IGNORECASE,
)


def clean_history(raw) -> list[dict]:
    """Validate client-supplied turns, keeping the last few and capping length."""
    if not isinstance(raw, list):
        return []
    turns = [
        {"role": t["role"], "text": t["text"].strip()[:MAX_CHARS]}
        for t in raw[-MAX_TURNS:]
        if isinstance(t, dict) and t.get("role") in ("user", "assistant")
        and isinstance(t.get("text"), str) and t["text"].strip()
    ]
    return turns


def _previous_question(history: list[dict]) -> str | None:
    return next((t["text"] for t in reversed(history) if t["role"] == "user"), None)


def rewrite(query: str, history: list[dict]) -> tuple[str, str | None]:
    """(question to answer, earlier question to inherit filters from).

    The second value is set only when Gemini couldn't do the rewrite: the
    question is then left alone, and the router fills in whatever filters it
    lacks from the previous one.
    """
    previous = _previous_question(history)
    if not previous or not _FOLLOW_UP_RE.search(query):
        return query, None

    from app.rag.generation import cached_call
    from app.rag.tracing import mask_contacts
    from app.services.gemini_service import _get_api_key

    api_key = _get_api_key()
    if api_key:
        turns = "\n".join(f"{t['role']}: {mask_contacts(t['text'])}" for t in history)
        prompt = (
            "Rewrite the last question so it makes sense without the conversation. "
            "Keep its meaning, and carry over any order number, area, agent, date or "
            "GO/NO-GO it depends on. If it already stands alone, return it unchanged. "
            "Reply with the question only.\n\n"
            f"Conversation:\n{turns}\n\nLast question: {query}\n\nRewritten:"
        )
        try:
            reply, _ = cached_call(prompt, api_key)
            reply = reply.strip().strip('"').splitlines()[0][:MAX_CHARS]
            if reply:
                return reply, None
        except Exception as exc:
            log.warning("Follow-up rewrite failed (%s) — reusing earlier filters.", exc)
    return query, previous
