"""Regression: the first question after a restart failed on the live server,
because it and the background sync loaded chromadb at the same time."""

import os
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).parents[2]

# In its own process: eventlet has to patch threading before anything loads.
_SCRIPT = """
import eventlet; eventlet.monkey_patch(os=False)
import threading
from app.rag import vectorstore

got = []
def first_use():
    try:
        got.append(vectorstore.get_vectorstore("sop_policy"))
    except Exception as exc:
        got.append(repr(exc))

threads = [threading.Thread(target=first_use) for _ in range(3)]
[t.start() for t in threads]
[t.join() for t in threads]
assert len(got) == 3 and all(s is got[0] for s in got), got
assert not isinstance(got[0], str), got
"""

# Stands in for chromadb, pausing halfway through loading.
_FAKE_CHROMADB = """
import eventlet
eventlet.sleep(0.05)

class PersistentClient:
    def __init__(self, **_): pass
    def get_or_create_collection(self, *_, **__): return object()
"""


def test_stores_opened_at_the_same_moment_after_a_restart(tmp_path):
    fake = tmp_path / "chromadb"
    fake.mkdir()
    (fake / "__init__.py").write_text(_FAKE_CHROMADB)
    (fake / "config.py").write_text("def Settings(**_): return None\n")
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(tmp_path), str(BACKEND)]),
        "RAG_VECTOR_BACKEND": "chroma",
        "CHROMA_HOST": "",
        "GEMINI_API_KEY": "unused",
        "RAG_EMBEDDING_PROVIDER": "gemini",
    }
    done = subprocess.run(
        [sys.executable, "-c", _SCRIPT], cwd=BACKEND, env=env,
        capture_output=True, text=True, timeout=60,
    )
    assert done.returncode == 0, done.stderr[-1500:]
