"""
Second chance for numbers questions the wording rules in analytics.py miss.

Runs only when an answer is about to be refused. Gemini picks one of the fixed
queries, or none; it never writes SQL, and anything outside the allowed values
is discarded.
"""

from __future__ import annotations

import json
import logging
import re

from app.rag import wording
from app.rag.analytics import GROUPS, METRICS, STATUSES, Plan
from app.rag.records import STATES, Lookup

log = logging.getLogger(__name__)

_PROMPT = """A delivery company's database can answer questions by filling in this form:

metric: count | rate (share with the given status or decision; use it to compare how well groups do) | avg_risk (AI risk score) | factors (what pushes orders toward NO-GO) | performance (delivery success, best to worst) | payment_total (order value) | avg_rating (customer stars) | list (show the records themselves)
subject: orders | decisions (AI GO/NO-GO decisions) | agents (where they are, phone, online) | alerts (the asker's notifications) | activity (who changed what) | feedback (customer comments)
state: {states} | null (overdue, urgent, unassigned and open describe orders)
status: {statuses} | null
decision: GO | NO-GO | null
group: {groups} | null (failure_reason answers why deliveries fail)
ascending: true only when asked for the least, fewest or lowest; otherwise false

The question may be misspelled. If the form can answer exactly what is asked, reply with
the form as JSON on one line, like:
{{"metric": "count", "subject": "orders", "state": null, "status": "delivered", "decision": null, "group": "area", "ascending": false}}
The form can't tell who did something first, fastest or earliest, how long
anything took, or who finished everything: reply null for those rather than the nearest
match. If it can't answer, or the question isn't about this company's deliveries, reply null.
Reply with JSON only.

Question: {question}"""


def plan(question: str) -> tuple[Plan | Lookup, str | None] | None:
    """(query to run, GO/NO-GO filter), or None if no query fits."""
    from app.rag.generation import cached_call
    from app.services.gemini_service import _get_api_key

    api_key = _get_api_key()
    if not api_key:
        return None
    try:
        reply, _ = cached_call(
            _PROMPT.format(
                states=" | ".join(sorted(STATES)), statuses=" | ".join(sorted(STATUSES)), groups=" | ".join(sorted(GROUPS)),
                question=json.dumps(question, ensure_ascii=False),
            ),
            api_key,
        )
        return _validate(_read_form(reply))
    except Exception as exc:
        log.warning("Query planning failed: %s", exc)
        return None


def _read_form(reply: str) -> dict:
    """The form's fields, read one by one: small models sometimes return JSON
    with stray line breaks or quotes that a strict parser rejects whole."""
    form = dict(re.findall(
        r"(metric|subject|state|status|decision|group|ascending)\W+([A-Za-z_-]+)", reply
    ))
    return {
        key: {"null": None, "true": True, "false": False}.get(value, value)
        for key, value in form.items()
    }


def _validate(form: dict) -> tuple[Plan | Lookup, str | None] | None:
    metric, subject = form.get("metric"), form.get("subject")
    status, group, decision = form.get("status"), form.get("group"), form.get("decision")
    state = form.get("state")
    if state not in (None, *STATES) or status not in (None, *STATUSES) or decision not in (None, "GO", "NO-GO"):
        return None
    if subject in ("agents", "alerts", "activity", "feedback"):
        return Lookup(subject, state=state), None
    if state in ("online", "offline", "unread"):  # these describe the other subjects
        return None
    if state == wording.OPEN:
        status, state = status or wording.OPEN, None
    if subject == "orders" and (metric == "list" or ((state or status == wording.OPEN) and not group)):
        return Lookup("orders", status, state), decision
    if (
        metric not in METRICS or subject not in ("orders", "decisions")
        or group not in (None, *GROUPS)
    ):
        return None
    if metric == "factors" or (metric == "avg_risk" and not (status or state)):
        subject = "decisions"
    elif metric in ("performance", "payment_total", "avg_rating") or status or state:
        subject = "orders"
    if metric == "performance" and group not in ("agent", "area"):
        group = "agent"
    if metric == "rate" and subject == "orders" and not status:
        return None
    if subject == "decisions" and group in ("status", "failure_reason"):
        return None
    return Plan(metric, subject, status, group, form.get("ascending") is True, state=state), decision
