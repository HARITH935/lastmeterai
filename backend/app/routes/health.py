"""
Health blueprint  ·  /health

Answers "is the app usable?" for the frontend, which waits on it while the
server wakes up, and for the daily keep-alive in frontend/api/keep-awake.mjs.
"""

import logging
import time
from datetime import datetime, timezone

from flask import Blueprint, jsonify

from app.extensions import db
from app.models import User

log = logging.getLogger(__name__)

bp = Blueprint("health", __name__)


@bp.get("/health")
def health():
    """
    🔓 Public

    Only the database decides the result, because nothing works without it.
    Gemini and the weather service have fallbacks, and calling them here would
    let anyone spend their free quota.

    It reads a real table rather than running SELECT 1: Supabase pauses a free
    project that has had no database activity for a week.
    """
    started = time.monotonic()
    try:
        db.session.query(User.id).limit(1).all()
        database = {"status": "ok", "latency_ms": round((time.monotonic() - started) * 1000)}
    except Exception as exc:
        # Logged, not returned: the message can name the database host and user.
        log.error("Health check could not reach the database: %s", exc)
        db.session.rollback()
        database = {"status": "error"}

    healthy = database["status"] == "ok"
    response = jsonify({
        "status": "ok" if healthy else "degraded",
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "checks": {"database": database},
    })
    response.headers["Cache-Control"] = "no-store"
    return response, 200 if healthy else 503
