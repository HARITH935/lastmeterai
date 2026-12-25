"""
Index A — SOP/policy docs. Loads markdown files from RAG_SOP_DIR, chunks
them, and writes them into the "sop_policy" collection.

sync() embeds only new or edited chunks and is what runs in normal use;
reindex() rebuilds everything and backs `flask rag-reindex`.
"""

from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)

_CHUNK_SIZE = 800
_CHUNK_OVERLAP = 120


def _sop_dir() -> Path:
    from app.config import Config
    return Path(Config.RAG_SOP_DIR)


def _split(text: str) -> list[str]:
    """Split at headings and paragraphs first, mid-sentence only as a last
    resort. Every current SOP fits in one chunk; this matters as they grow."""
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    return RecursiveCharacterTextSplitter.from_language(
        "markdown", chunk_size=_CHUNK_SIZE, chunk_overlap=_CHUNK_OVERLAP
    ).split_text(text)


def load_and_chunk() -> list:
    """Read every .md file in RAG_SOP_DIR, split into chunks, return a list
    of Documents with source metadata."""
    from app.rag.vectorstore import Document

    sop_dir = _sop_dir()
    if not sop_dir.exists():
        log.warning("SOP directory %s does not exist — Index A will be empty.", sop_dir)
        return []

    docs: list[Document] = []
    md_files = sorted(sop_dir.glob("*.md"))
    for path in md_files:
        text = path.read_text(encoding="utf-8")
        # Use the first line ("# Title") as a human-readable section label,
        # falling back to the filename.
        title_line = text.splitlines()[0].lstrip("# ").strip() if text.strip() else path.stem
        chunks = _split(text)
        for i, chunk in enumerate(chunks):
            docs.append(Document(
                page_content=chunk,
                metadata={
                    "source": path.stem,
                    "source_title": title_line,
                    "chunk_index": i,
                    "citation": f"SOP:{path.stem}#{i}",
                },
            ))
    log.info("Loaded %d SOP chunks from %d files in %s.", len(docs), len(md_files), sop_dir)
    return docs


def _ids(docs: list) -> list[str]:
    return [f"sop-{d.metadata['source']}-{d.metadata['chunk_index']}" for d in docs]


def sync() -> int:
    """Bring Index A in line with the files, embedding only what changed."""
    from app.rag.vectorstore import get_vectorstore, sync_collection, SOP_COLLECTION

    docs = load_and_chunk()
    return sync_collection(get_vectorstore(SOP_COLLECTION), docs, _ids(docs))


def reindex() -> int:
    """Full rebuild of Index A. Returns the number of chunks indexed."""
    from app.rag.vectorstore import get_vectorstore, SOP_COLLECTION

    docs = load_and_chunk()
    store = get_vectorstore(SOP_COLLECTION)
    existing = store.get()["ids"]
    if existing:
        store.delete(ids=existing)
    if docs:
        store.add_documents(docs, ids=_ids(docs))

    log.info("Index A (sop_policy) rebuilt: %d chunks.", len(docs))
    return len(docs)
