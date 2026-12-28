"""
LangSmith tracing, with personal details masked before anything is sent.

Record answers (records.py), and any that quote typed failure reasons, are
withheld altogether rather than masked: alerts, comments, activity and reasons
are free text, and no pattern can be trusted to find every personal detail in
them.

Always wrap the pipeline in trace_context(), including when tracing is off:
LangChain otherwise reads LANGSMITH_TRACING from the environment by itself and
would send the same data through its own client, unmasked.
"""

from __future__ import annotations

import logging
import re
import time

from app.rag.analytics import quotes_reasons
from app.rag.service import RECORDS_ROUTE

log = logging.getLogger(__name__)

_PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?\d{5}[\s-]?\d{5}(?!\d)")
# Addresses appear only in the record answers, always behind this label.
_ADDRESS_RE = re.compile(r"(Address: )[^\n]+")
# Alerts quote customers' tracking links, which open without a login.
_LINK_RE = re.compile(r"https?://\S+")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_NAMES_TTL = 300
_WITHHELD = "[withheld]"

_client = None
_names_re: re.Pattern | None = None
_names_loaded_at = 0.0


def _refresh_names() -> None:
    """Names of every user and customer, compiled into one pattern."""
    global _names_re, _names_loaded_at
    if _names_re is not None and time.monotonic() - _names_loaded_at < _NAMES_TTL:
        return
    from app.extensions import db
    from app.models import Order, User

    names: set[str] = set()
    # First names too: "agent Ravi" identifies someone as well as the full name.
    for name, username in db.session.query(User.name, User.username):
        names.update({name, *name.split()[:1], username})
    for (name,) in db.session.query(Order.customer_name).distinct():
        names.update({name, *name.split()[:1]})
    # "manager" is a username here, but masking the word would gut the traces.
    names = {n for n in names if n and len(n) > 2 and n.lower() not in {"manager", "operations"}}
    longest_first = sorted(names, key=len, reverse=True)
    _names_re = re.compile(
        r"\b(?:" + "|".join(map(re.escape, longest_first)) + r")\b" if names else r"(?!)",
        re.IGNORECASE,
    )
    _names_loaded_at = time.monotonic()


def mask_contacts(text: str) -> str:
    text = _LINK_RE.sub("[link]", _ADDRESS_RE.sub(r"\1[address]", text))
    return _EMAIL_RE.sub("[email]", _PHONE_RE.sub("[phone]", text))


def redact(value):
    if isinstance(value, str):
        value = mask_contacts(value)
        return _names_re.sub("[name]", value) if _names_re else value
    if isinstance(value, dict):
        if value.get("answer") and (value.get("route") == RECORDS_ROUTE or quotes_reasons(value.get("plan"))):
            value = {**value, "answer": _WITHHELD}
        if value.get("role") == "assistant":  # an earlier answer, perhaps a record
            value = {**value, "text": _WITHHELD}
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if hasattr(value, "page_content"):
        return {"page_content": redact(value.page_content), "metadata": redact(value.metadata)}
    # Unknown objects could carry anything, so only their type is sent.
    return f"<{type(value).__name__}>"


def trace_context():
    from langsmith import tracing_context

    from app.config import Config

    if not (Config.LANGSMITH_TRACING and Config.LANGSMITH_API_KEY):
        return tracing_context(enabled=False)

    global _client
    try:
        _refresh_names()
        if _client is None:
            from langsmith import Client
            _client = Client(
                api_url=Config.LANGSMITH_ENDPOINT, api_key=Config.LANGSMITH_API_KEY,
                hide_inputs=redact, hide_outputs=redact
            )
    except Exception as exc:
        # Without the name list nothing can be masked, so send nothing.
        log.warning("LangSmith tracing skipped: %s", exc)
        return tracing_context(enabled=False)
    return tracing_context(enabled=True, client=_client, project_name=Config.LANGSMITH_PROJECT)
