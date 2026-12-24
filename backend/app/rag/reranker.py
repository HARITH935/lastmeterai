"""
Reranking: put the blocks that best answer the question first.

- Cohere (COHERE_API_KEY set): hosted, so it costs no memory here.
- Local cross-encoder (RAG_RERANK_ENABLED=true): needs torch, for machines
  with the dev requirements installed.
- Neither: blocks keep their retrieval order.

A failure in either falls back to retrieval order, never to an error.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)

_COHERE_URL = "https://api.cohere.com/v2/rerank"

_model = None


def is_enabled() -> bool:
    from app.config import Config
    return bool(Config.COHERE_API_KEY or Config.RAG_RERANK_ENABLED)


def _get_model():
    global _model
    if _model is None:
        from sentence_transformers import CrossEncoder
        from app.config import Config
        from app.rag import load_model_offline_first
        _model = load_model_offline_first(lambda: CrossEncoder(Config.RAG_RERANK_MODEL))
    return _model


def _cohere_order(query: str, blocks: list[str], top_n: int) -> list[int]:
    # Plain REST rather than the cohere SDK: one endpoint, and requests is
    # already loaded and known to behave under the eventlet worker.
    import requests

    from app.config import Config

    response = requests.post(
        _COHERE_URL,
        headers={"Authorization": f"Bearer {Config.COHERE_API_KEY}"},
        json={
            "model": Config.COHERE_RERANK_MODEL,
            "query": query,
            "documents": blocks,
            "top_n": min(top_n, len(blocks)),
        },
        timeout=8,
    )
    response.raise_for_status()
    return [r["index"] for r in response.json()["results"]]


def _local_order(query: str, blocks: list[str], top_n: int) -> list[int]:
    scores = _get_model().predict([(query, b) for b in blocks])
    return sorted(range(len(blocks)), key=lambda i: -scores[i])[:top_n]


def rerank(query: str, blocks: list[str], sources: list[dict], top_n: int) -> tuple[list[str], list[dict]] | None:
    """The top_n blocks and sources, best first — or None if reranking failed
    or is off, leaving the caller to pick its own fallback order."""
    from app.config import Config

    if not blocks or not is_enabled():
        return None
    try:
        rank = _cohere_order if Config.COHERE_API_KEY else _local_order
        order = rank(query, blocks, top_n)
        return [blocks[i] for i in order], [sources[i] for i in order]
    except Exception as exc:
        log.warning("Reranker unavailable (%s) — keeping retrieval order.", exc)
        return None
