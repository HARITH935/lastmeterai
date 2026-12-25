"""
Hybrid search over one collection: vectors (meaning) + BM25 (exact words),
merged with reciprocal rank fusion.

Vectors miss exact tokens — an order number or a field name means little to an
embedding model — and BM25 misses paraphrases. RRF merges the two by rank, so
their incomparable scores never have to be put on one scale.
"""

from __future__ import annotations

import logging
import re

from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever

log = logging.getLogger(__name__)

_RRF_K = 60       # standard constant; damps the gap between top ranks
_CANDIDATES = 20  # taken from each side before merging

_STOPWORDS = frozenset(
    "a an and are as at be been by can did do does for from had has have how i if in is it its "
    "me my of on or our should so that the their them then there these they this to us was we "
    "were what when where which who why will with you your".split()
)

_keyword_indexes: dict[str, tuple] = {}


def tokenize(text: str) -> list[str]:
    """Lowercase words, keeping joined tokens (lm-0043, weather_risk) whole as
    well as split, so either way of typing them matches."""
    tokens = []
    for word in re.findall(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", text.lower()):
        parts = re.split(r"[-_]", word)
        tokens.extend([word, *parts] if len(parts) > 1 else parts)
    # Crude plural folding: "overrides" should match "override".
    return [
        t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t
        for t in tokens if t not in _STOPWORDS
    ]


def _keyword_index(store):
    """BM25 over the store's texts, rebuilt only after the store changes."""
    from app.lazy_import import load
    BM25Okapi = load("rank_bm25").BM25Okapi

    cached = _keyword_indexes.get(store.name)
    if cached and cached[0] is store and cached[1] == store.version:
        return cached[2:]
    version = store.version
    data = store.get()
    corpus = [tokenize(t) for t in data["documents"]]
    bm25 = BM25Okapi(corpus) if any(corpus) else None
    _keyword_indexes[store.name] = (store, version, bm25, [set(c) for c in corpus], data)
    return _keyword_indexes[store.name][2:]


def keyword_search(store, query: str, k: int, where: dict | None) -> list[Document]:
    from app.rag.vectorstore import matches

    bm25, token_sets, data = _keyword_index(store)
    terms = tokenize(query)
    if bm25 is None or not terms:
        return []
    scores = bm25.get_scores(terms)
    wanted = set(terms)
    hits = [
        i for i, meta in enumerate(data["metadatas"])
        if wanted & token_sets[i] and matches(meta, where)
    ]
    hits.sort(key=lambda i: -scores[i])
    return [
        Document(page_content=data["documents"][i], metadata=dict(data["metadatas"][i]))
        for i in hits[:k]
    ]


def fuse(rankings: list[list[Document]], k: int) -> list[Document]:
    scores: dict[str, float] = {}
    docs: dict[str, Document] = {}
    for ranking in rankings:
        for rank, doc in enumerate(ranking):
            key = doc.metadata["citation"]
            docs.setdefault(key, doc)
            scores[key] = scores.get(key, 0.0) + 1.0 / (_RRF_K + rank + 1)
    return [docs[key] for key in sorted(scores, key=scores.get, reverse=True)[:k]]


def hybrid_search(collection: str, query: str, k: int, where: dict | None = None):
    """(documents, best cosine similarity). Similarity is None when the vector
    side was unavailable and only keywords were searched."""
    from app.rag.vectorstore import get_vectorstore

    store = get_vectorstore(collection)
    best, by_meaning = None, []
    try:
        scored = store.similarity_search_with_score(query, k=max(k, _CANDIDATES), filter=where)
        by_meaning = [doc for doc, _ in scored]
        best = 1.0 - scored[0][1] if scored else 0.0
    except Exception as exc:
        log.warning("Vector search on %s failed (%s) — keywords only.", collection, exc)
    by_keyword = keyword_search(store, query, max(k, _CANDIDATES), where)
    return fuse([by_meaning, by_keyword], k), best


class HybridRetriever(BaseRetriever):
    """LangChain face of hybrid_search, so each search is its own trace span."""

    collection: str
    k: int = 6
    where: dict | None = None

    def _get_relevant_documents(self, query: str, *, run_manager=None) -> list[Document]:
        docs, best = hybrid_search(self.collection, query, self.k, self.where)
        for doc in docs:
            doc.metadata["best_similarity"] = best
        return docs


# Below this, the closest document in either index is unrelated to the question.
# Similarity scales differ by model, so each has its own floor, set in the gap
# measured by tests/rag/eval (best unrelated vs. worst real question):
# gemini 0.570 vs 0.649, local 0.176 vs 0.213.
_MIN_SIMILARITY = {"gemini": 0.61, "local": 0.19}


def min_similarity() -> float:
    from app.config import Config
    from app.rag.vectorstore import get_embeddings

    if Config.RAG_MIN_SIMILARITY is not None:
        return float(Config.RAG_MIN_SIMILARITY)
    # Asks the live backend, not the config: "gemini" falls back to the local
    # model when no key is set.
    signature = getattr(get_embeddings(), "signature", "local")
    return _MIN_SIMILARITY["gemini" if signature.startswith("gemini") else "local"]
