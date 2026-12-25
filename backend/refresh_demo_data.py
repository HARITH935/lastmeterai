"""
Bring the LOCAL demo database up to date.

Demo orders are dated when they were seeded, so after a few weeks every "today"
and "last 7 days" view reads 0. This moves existing orders and decisions forward
to end now, then adds recent finished orders until every agent has enough to
compare. Users, chat history and audit logs are left alone.

    cd backend && python3 refresh_demo_data.py

Safe to rerun. Backs the database up first, and refuses anything but SQLite, so
it can never touch the live Postgres.
"""

from __future__ import annotations

import random
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from seed import (
    AREA_COORDS, AREA_N_BAD, ORDER_TEMPLATES, app, db, make_decision, make_order_number,
    AgentLocation, Decision, Order, OrderStatus, User,
)
from app.models.user import UserRole

SEEDED_ORDERS = 120        # ids up to here come from seed.py
MIN_FINISHED = 10          # per agent; matches _SMALL_SAMPLE in app/rag/analytics.py
FINISHED = (OrderStatus.DELIVERED, OrderStatus.FAILED)
FAILURES = ["Customer not available", "Address not found", "Heavy rain", "Customer refused the package"]


def utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def shift(orders: list, now: datetime) -> int:
    """Move these orders and their decisions forward by whole days, so the
    newest order is less than a day old. Later edits and re-runs stay after
    their order but are held at the present, never in the future."""
    if not orders:
        return 0
    days = max((now - max(utc(o.created_at) for o in orders)).days, 0)
    if not days:
        return 0
    delta = timedelta(days=days)
    for o in orders:
        o.created_at, o.deadline = utc(o.created_at) + delta, utc(o.deadline) + delta
        o.updated_at = min(utc(o.updated_at) + delta, now)
        for d in o.decisions:
            d.created_at = min(utc(d.created_at) + delta, now)
            suggestion = dict(d.reschedule_suggestion or {})
            if suggestion.get("suggested_date"):
                moved = datetime.fromisoformat(suggestion["suggested_date"]) + delta
                suggestion["suggested_date"] = moved.date().isoformat()
                d.reschedule_suggestion = suggestion
    return days


def add_orders(agent, manager_id: int, now: datetime, rng: random.Random) -> int:
    """Ten finished orders over the past two weeks, plus three from today."""
    success = 0.92 - 0.09 * AREA_N_BAD[agent.area] + rng.uniform(-0.08, 0.08)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    since_midnight = (now - midnight).total_seconds()
    # Past days: placed 03:00-10:00 UTC, i.e. a morning to mid-afternoon in Chennai.
    created = [
        midnight - timedelta(days=rng.randint(1, 13)) + timedelta(minutes=rng.randint(180, 600))
        for _ in range(10)
    ] + [midnight + timedelta(seconds=since_midnight * f) for f in (0.1, 0.3, 0.6)]

    for i, placed in enumerate(created):
        still_open = i == len(created) - 1
        delivered = rng.random() < success
        status = (OrderStatus.IN_TRANSIT if still_open
                  else OrderStatus.DELIVERED if delivered else OrderStatus.FAILED)
        name, residence, package, window, _, payment, *_ = rng.choice(ORDER_TEMPLATES)
        lat, lon = AREA_COORDS[agent.area]
        seq = (db.session.query(db.func.max(Order.id)).scalar() or 0) + 1
        took = min(timedelta(minutes=rng.randint(45, 180)), (now - placed) * 0.9)
        order = Order(
            order_number=make_order_number(seq), customer_name=name,
            customer_phone=f"98765{seq:05d}",
            customer_address=f"{seq * 7} Main Road, {agent.area}, Chennai",
            area=agent.area, city="Chennai",
            latitude=round(lat + rng.uniform(-0.01, 0.01), 6),
            longitude=round(lon + rng.uniform(-0.01, 0.01), 6),
            residence_type=residence, agent_id=agent.id, package_size=package,
            time_window=window, deadline=placed + timedelta(days=1), status=status,
            failure_reason=rng.choice(FAILURES) if status == OrderStatus.FAILED else None,
            payment_amount=payment, created_by=manager_id,
            rating=rng.choices([5, 4, 3], [5, 3, 2])[0] if status == OrderStatus.DELIVERED else None,
            created_at=placed, updated_at=placed + took,
        )
        db.session.add(order)
        db.session.flush()
        # The model is usually but not always right: GO mostly delivers.
        go = rng.random() < (0.85 if delivered else 0.25)
        decision = make_decision(order, 0 if go else 1)
        decision.created_at = placed + min(timedelta(minutes=5), took / 2)
        db.session.add(decision)
    return len(created)


def main() -> None:
    with app.app_context():
        if db.engine.dialect.name != "sqlite":
            sys.exit("Refusing to run: this is not a local SQLite database.")
        path = Path(db.engine.url.database)
        if not path.is_absolute():
            path = Path(app.instance_path) / path
        now = datetime.now(timezone.utc)
        backup = path.with_name(f"{path.stem}.backup-{now:%Y%m%d-%H%M%S}.db")
        shutil.copy2(path, backup)
        print(f"Backup: {backup}")

        orders = Order.query.all()
        for label, group in (
            ("sample", [o for o in orders if o.id <= SEEDED_ORDERS]),
            ("later", [o for o in orders if o.id > SEEDED_ORDERS]),
        ):
            print(f"Moved {len(group)} {label} orders forward {shift(group, now)} days")

        manager = User.query.filter_by(role=UserRole.MANAGER).first()
        rng, added = random.Random(now.date().toordinal()), 0
        for agent in User.query.filter_by(role=UserRole.AGENT, is_active=True):
            finished = Order.query.filter(Order.agent_id == agent.id, Order.status.in_(FINISHED)).count()
            if finished < MIN_FINISHED:
                added += add_orders(agent, manager.id, now, rng)
        AgentLocation.query.update({"last_updated": now})
        db.session.commit()
        print(f"Added {added} orders. Now {Order.query.count()} orders, {Decision.query.count()} decisions.")


if __name__ == "__main__":
    main()
