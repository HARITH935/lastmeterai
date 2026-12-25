"""
Load a heavy library on first use, one caller at a time.

Under the eventlet worker, requests and background threads share one OS thread,
so Python's own import lock does not hold them apart: if loading pauses halfway,
the next caller is handed a half-loaded module and fails with "partially
initialized module ... has no attribute ...". This lock makes it wait instead.
"""

import importlib
import threading

_lock = threading.RLock()


def load(name: str):
    with _lock:
        return importlib.import_module(name)
