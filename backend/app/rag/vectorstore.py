"""
Vector indexes for the two retrieval sources.

Index A ("sop_policy")   — chunked SOP/policy markdown docs (ml/rag/docs/).
Index B ("decision_log") — one document per historical Decision row, with
                            structured metadata for hybrid (semantic + filter)
                            retrieval.

Two backends, chosen by RAG_VECTOR_BACKEND, with the same methods:

- "numpy" (VectorStore below): a matrix with brute-force cosine similarity,
  mirrored to RAG_CHROMA_DIR as `<name>.npy` + `<name>.json`. Well under a
  millisecond at a few hundred vectors and no extra memory, but Render has no
  persistent disk, so it's rebuilt after every restart.
- "chroma" (chroma_store.ChromaStore): ChromaDB, embedded in this process or on
  a server. Embedded, it is rebuilt after a Render restart just like numpy.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

from langchain_core.documents import Document

log = logging.getLogger(__name__)

SOP_COLLECTION = "sop_policy"
DECISION_COLLECTION = "decision_log"

_SYNC_BATCH = 40

_embeddings = None
_stores: dict[str, "VectorStore"] = {}
_stores_lock = threading.Lock()


def get_embeddings():
    """The configured embedding backend, cached per process so a local model
    is loaded into memory once rather than per request."""
    global _embeddings
    if _embeddings is None:
        from app.rag.embeddings import build_embeddings
        _embeddings = build_embeddings()
    return _embeddings


def _embedding_signature() -> str:
    """Identifies which model produced a set of vectors. Vectors from different
    models aren't comparable (different dimensions, different geometry), so an
    index written by another model is discarded rather than silently queried —
    the failure mode a provider switch would otherwise hit."""
    from app.config import Config

    emb = get_embeddings()
    return getattr(emb, "signature", None) or f"local:{Config.RAG_EMBEDDING_MODEL}"


_OPERATORS = {
    "$eq": lambda have, want: have == want,
    "$in": lambda have, want: have in want,
    "$gte": lambda have, want: have is not None and have >= want,
    "$lte": lambda have, want: have is not None and have <= want,
}


def matches(metadata: dict, where: dict | None) -> bool:
    """Evaluate a Chroma-style `where` filter in Python, so the numpy store and
    the keyword index obey exactly the filter a Chroma server is given."""
    if not where:
        return True
    for key, want in where.items():
        if key == "$and":
            if not all(matches(metadata, clause) for clause in want):
                return False
        elif isinstance(want, dict):
            if not all(_OPERATORS[op](metadata.get(key), value) for op, value in want.items()):
                return False
        elif metadata.get(key) != want:
            return False
    return True


class VectorStore:
    """In-memory vectors for one collection, mirrored to disk on every write."""

    def __init__(self, name: str):
        import numpy as np

        from app.config import Config

        self.name = name
        self.version = 0  # bumped on every write; the keyword index watches it
        self._dir = Path(Config.RAG_CHROMA_DIR)
        self._ids: list[str] = []
        self._texts: list[str] = []
        self._metadatas: list[dict] = []
        self._vectors = np.zeros((0, 0), dtype=np.float32)
        self._signature = _embedding_signature()
        self._load()

    # ── persistence ──────────────────────────────────────────────────────────

    @property
    def _vec_path(self) -> Path:
        return self._dir / f"{self.name}.npy"

    @property
    def _meta_path(self) -> Path:
        return self._dir / f"{self.name}.json"

    def _load(self) -> None:
        import numpy as np

        if not (self._vec_path.exists() and self._meta_path.exists()):
            return
        try:
            meta = json.loads(self._meta_path.read_text(encoding="utf-8"))
            if meta.get("signature") != self._signature:
                log.info(
                    "Index %s was built with %s, now using %s — discarding it.",
                    self.name, meta.get("signature"), self._signature,
                )
                return
            vectors = np.load(self._vec_path)
            if len(vectors) != len(meta["ids"]):
                log.warning("Index %s is inconsistent on disk — discarding it.", self.name)
                return
            self._ids, self._texts, self._metadatas = meta["ids"], meta["texts"], meta["metadatas"]
            self._vectors = vectors.astype(np.float32, copy=False)
        except Exception as exc:
            log.warning("Could not load index %s (%s) — starting empty.", self.name, exc)

    def _save(self) -> None:
        self.version += 1
        self._write()

    def _write(self) -> None:
        """Write both files to temporary names, then rename into place, so a
        crash mid-write can't leave vectors and metadata out of step."""
        import numpy as np

        self._dir.mkdir(parents=True, exist_ok=True)
        vec_tmp = self._vec_path.with_name(self._vec_path.name + ".tmp")
        meta_tmp = self._meta_path.with_name(self._meta_path.name + ".tmp")
        with open(vec_tmp, "wb") as fh:
            np.save(fh, self._vectors)
        meta_tmp.write_text(json.dumps({
            "signature": self._signature,
            "ids": self._ids,
            "texts": self._texts,
            "metadatas": self._metadatas,
        }), encoding="utf-8")
        os.replace(vec_tmp, self._vec_path)
        os.replace(meta_tmp, self._meta_path)

    # ── writes ───────────────────────────────────────────────────────────────

    @staticmethod
    def _normalise(vectors):
        import numpy as np

        arr = np.asarray(vectors, dtype=np.float32)
        if arr.ndim == 1:
            arr = arr[None, :]
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return arr / norms

    def add_documents(self, docs: list[Document], ids: list[str]) -> None:
        """Upsert: an id that already exists is replaced, not duplicated."""
        import numpy as np

        if not docs:
            return
        new_vectors = self._normalise(get_embeddings().embed_documents([d.page_content for d in docs]))

        replacing = set(ids)
        keep = [i for i, existing in enumerate(self._ids) if existing not in replacing]
        self._ids = [self._ids[i] for i in keep] + list(ids)
        self._texts = [self._texts[i] for i in keep] + [d.page_content for d in docs]
        self._metadatas = [self._metadatas[i] for i in keep] + [dict(d.metadata) for d in docs]
        kept = self._vectors[keep] if len(self._vectors) else np.zeros((0, new_vectors.shape[1]), dtype=np.float32)
        self._vectors = np.vstack([kept, new_vectors]) if len(kept) else new_vectors
        self._save()

    def delete(self, ids: list[str]) -> None:
        drop = set(ids)
        keep = [i for i, existing in enumerate(self._ids) if existing not in drop]
        self._ids = [self._ids[i] for i in keep]
        self._texts = [self._texts[i] for i in keep]
        self._metadatas = [self._metadatas[i] for i in keep]
        self._vectors = self._vectors[keep] if len(self._vectors) else self._vectors
        self._save()

    # ── reads ────────────────────────────────────────────────────────────────

    def get(self, ids: list[str] | None = None) -> dict:
        if ids is None:
            picked = range(len(self._ids))
        else:
            wanted = set(ids)
            picked = [i for i, existing in enumerate(self._ids) if existing in wanted]
        return {
            "ids": [self._ids[i] for i in picked],
            "documents": [self._texts[i] for i in picked],
            "metadatas": [self._metadatas[i] for i in picked],
        }

    def count(self) -> int:
        return len(self._ids)

    def similarity_search_with_score(self, query: str, k: int = 4, filter: dict | None = None):
        """(Document, distance) pairs, nearest first. Distance is 1 - cosine
        similarity, so lower is closer — the same convention Chroma used."""
        import numpy as np

        candidates = [i for i, meta in enumerate(self._metadatas) if matches(meta, filter)]
        if not candidates or k <= 0:
            return []
        query_vec = self._normalise(get_embeddings().embed_query(query))[0]
        sims = self._vectors[candidates] @ query_vec
        order = np.argsort(-sims)[:k]
        return [
            (Document(page_content=self._texts[candidates[j]], metadata=dict(self._metadatas[candidates[j]])),
             float(1.0 - sims[j]))
            for j in order
        ]

    def similarity_search(self, query: str, k: int = 4, filter: dict | None = None) -> list[Document]:
        return [doc for doc, _ in self.similarity_search_with_score(query, k=k, filter=filter)]


def get_vectorstore(collection_name: str):
    """One store per collection per process, so the vectors are read from disk
    once and every write is visible to the next query immediately."""
    from app.config import Config

    # A question and the background sync both open the stores after a restart.
    with _stores_lock:
        store = _stores.get(collection_name)
        if store is None:
            if Config.RAG_VECTOR_BACKEND == "numpy":
                store = VectorStore(collection_name)
            else:
                from app.rag.chroma_store import ChromaStore
                store = ChromaStore(collection_name, _embedding_signature())
            _stores[collection_name] = store
        return store


def sync_collection(store, docs: list[Document], ids: list[str]) -> int:
    """Make the store hold exactly `docs`, embedding only new or changed ones.
    Returns how many were embedded."""
    existing = store.get()
    current = {
        i: (text, meta)
        for i, text, meta in zip(existing["ids"], existing["documents"], existing["metadatas"])
    }
    wanted = set(ids)
    stale = [i for i in current if i not in wanted]
    changed = [
        (doc, i) for doc, i in zip(docs, ids) if current.get(i) != (doc.page_content, doc.metadata)
    ]
    if stale:
        store.delete(stale)
    # In batches, so records become searchable as they go.
    for start in range(0, len(changed), _SYNC_BATCH):
        batch = changed[start:start + _SYNC_BATCH]
        store.add_documents([doc for doc, _ in batch], ids=[i for _, i in batch])
    if stale or changed:
        log.info("Synced %s: %d embedded, %d removed.", store.name, len(changed), len(stale))
    return len(changed)


def collection_count(collection_name: str) -> int:
    try:
        return get_vectorstore(collection_name).count()
    except Exception as exc:
        log.warning("Could not read collection count for %s: %s", collection_name, exc)
        return 0
