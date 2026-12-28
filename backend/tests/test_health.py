"""
Smoke tests — Health check (GET /health).

Covers:
  1. Database reachable → 200, status ok, no login needed
  2. Database down → 503, status degraded, and the reason is not leaked
  3. The next check after an outage → 200 again

Run from backend/:
    python3 tests/test_health.py
"""

import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ.setdefault("FLASK_ENV", "development")

from sqlalchemy.exc import OperationalError

from app import create_app
from app.extensions import db

app = create_app("development")

PASS = "\033[92m✓\033[0m"
FAIL = "\033[91m✗\033[0m"
_failures: list[str] = []


def check(label: str, condition: bool, detail: str = ""):
    if condition:
        print(f"  {PASS}  {label}")
    else:
        print(f"  {FAIL}  {label}" + (f" — {detail}" if detail else ""))
        _failures.append(label)


def run():
    with app.test_client() as c:
        print("\n── 1. Database reachable ──")
        r = c.get("/health")
        body = r.get_json()
        check("200 without a login", r.status_code == 200, r.data[:200])
        check("status is ok", body["status"] == "ok", str(body))
        check("database is ok", body["checks"]["database"]["status"] == "ok", str(body))
        check("never cached", r.headers.get("Cache-Control") == "no-store")

        print("\n── 2. Database down ──")
        down = OperationalError("SELECT 1", {}, Exception("tenant/user postgres.secret-ref not found"))
        with patch.object(db.session, "query", side_effect=down):
            r = c.get("/health")
        body = r.get_json()
        check("503", r.status_code == 503, r.data[:200])
        check("status is degraded", body["status"] == "degraded", str(body))
        check("the database's own message is not shown", b"secret-ref" not in r.data, r.data[:200])

        print("\n── 3. Database back ──")
        r = c.get("/health")
        check("200 again", r.status_code == 200, r.data[:200])

    print("\n" + "─" * 50)
    if _failures:
        print(f"  {FAIL}  {len(_failures)} check(s) failed.")
        sys.exit(1)
    print(f"  {PASS}  All smoke tests passed.")


if __name__ == "__main__":
    run()
