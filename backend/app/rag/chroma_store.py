"""
Chroma-backed vector store — same surface as the numpy VectorStore.

Runs embedded in this process by default, or against a Chroma server when
CHROMA_HOST is set.
"""

from __future__ import annotations

import hashlib

from langchain_core.documents import Document

# Records per request.
_PAGE = 100

_client = None


def _get_client():
    global _client
    if _client is None:
        from app.config import Config
        from app.lazy_import import load

        chromadb = load("chromadb")
        settings = load("chromadb.config").Settings(anonymized_telemetry=False)
        if Config.CHROMA_HOST:
            _client = chromadb.HttpClient(
                host=Config.CHROMA_HOST, port=Config.CHROMA_PORT, settings=settings
            )
        else:
            _client = chromadb.PersistentClient(path=Config.RAG_CHROMA_DIR, settings=settings)
    return _client


class ChromaStore:
    def __init__(self, name: str, signature: str):
        from app.config import Config

        self.name = name
        self.version = 0
        # The embedding model is part of the name, so vectors from two models
        # can never end up in one collection, and switching back is free.
        digest = hashlib.sha1(signature.encode()).hexdigest()[:8]
        self._collection = _get_client().get_or_create_collection(
            f"{Config.RAG_CHROMA_PREFIX}-{name}-{digest}",
            metadata={"hnsw:space": "cosine", "embedding": signature},
            embedding_function=None,
        )

    def add_documents(self, docs: list[Document], ids: list[str]) -> None:
        from app.rag.vectorstore import get_embeddings

        for start in range(0, len(docs), _PAGE):
            batch = docs[start:start + _PAGE]
            texts = [d.page_content for d in batch]
            self._collection.upsert(
                ids=ids[start:start + _PAGE],
                documents=texts,
                metadatas=[d.metadata for d in batch],
                embeddings=get_embeddings().embed_documents(texts),
            )
        self.version += 1

    def delete(self, ids: list[str]) -> None:
        for start in range(0, len(ids), _PAGE):
            self._collection.delete(ids=ids[start:start + _PAGE])
        self.version += 1

    def get(self, ids: list[str] | None = None) -> dict:
        out = {"ids": [], "documents": [], "metadatas": []}
        offset = 0
        while True:
            page = self._collection.get(
                ids=ids, limit=_PAGE, offset=offset, include=["documents", "metadatas"]
            )
            for key in out:
                out[key].extend(page[key])
            if len(page["ids"]) < _PAGE:
                return out
            offset += _PAGE

    def count(self) -> int:
        return self._collection.count()

    def similarity_search_with_score(self, query: str, k: int = 4, filter: dict | None = None):
        from app.rag.vectorstore import get_embeddings

        if k <= 0:
            return []
        hits = self._collection.query(
            query_embeddings=[get_embeddings().embed_query(query)],
            n_results=k,
            where=filter or None,
            include=["documents", "metadatas", "distances"],
        )
        return [
            (Document(page_content=text, metadata=dict(meta)), float(distance))
            for text, meta, distance in zip(
                hits["documents"][0], hits["metadatas"][0], hits["distances"][0]
            )
        ]

    def similarity_search(self, query: str, k: int = 4, filter: dict | None = None) -> list[Document]:
        return [doc for doc, _ in self.similarity_search_with_score(query, k=k, filter=filter)]
