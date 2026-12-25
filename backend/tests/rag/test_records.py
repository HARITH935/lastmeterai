"""Looking up orders, agents, alerts, activity and feedback — and who may see them."""

import pytest

from app.extensions import db
from app.models import AuditLog, Notification, Order, User
from app.rag import planner, tracing
from app.rag.records import Lookup
from app.rag.service import answer_query


@pytest.fixture()
def ask(app, manager_user, agent_user):
    def _ask(question, agent=False, history=None):
        with app.app_context():
            return answer_query(agent_user if agent else manager_user, question, history)
    return _ask


@pytest.fixture()
def in_db(app):
    with app.app_context():
        yield


@pytest.mark.parametrize("question", [
    "show my pending orders", "wat orders r pending", "any urgent orders?", "orders left to deliver",
    "which orders are overdue?", "unassigned orders", "what orders are due tomorrow",
    "where is order LM-0012?", "phone number of Babu Krishnan", "orders for Anitha Suresh",
    "who is online", "where is Ravi Kumar", "who covers Velachery", "list all agents",
    "do I have any alerts", "show recent activity", "who changed LM-0001", "show customer feedback",
])
def test_records_are_found_without_gemini(ask, question):
    result = ask(question)
    assert result["route"] == "live_records" and result["tokens_used"] is None
    assert all(s["citation"].startswith("sql:") for s in result["sources"]) and result["sources"]


@pytest.mark.parametrize("question", [
    "what should I do with urgent orders?", "how do I handle an overdue order", "do I escalate overdue orders?",
    "what is the policy for failed deliveries", "why was LM-0012 flagged NO-GO?",
    "show me past orders in Adyar that were NO-GO", "how many orders today", "who is best agent?",
])
def test_other_questions_are_left_to_the_other_sources(ask, question):
    assert ask(question)["route"] != "live_records"


def test_an_order_is_shown_in_full(ask, in_db):
    order = Order.query.filter_by(order_number="LM-0004").one()
    answer = ask("what is the status of LM-0004")["answer"]
    for fact in (order.customer_name, order.customer_phone, order.customer_address, order.failure_reason, order.agent.name):
        assert fact in answer


def test_counting_urgent_orders_counts_only_those(ask, in_db):
    """Regression: "urgent" was ignored and every order was counted."""
    from app.models.order import OrderStatus
    expected = Order.query.filter(
        Order.is_urgent, Order.status.in_([OrderStatus.PENDING, OrderStatus.IN_TRANSIT])
    ).count()
    assert ask("how many urgent orders")["answer"].startswith(f"{expected} urgent orders")


def test_counting_a_customers_orders_counts_only_theirs(ask, in_db):
    """Regression: the customer's name was ignored too."""
    expected = Order.query.filter_by(customer_name="Anitha Suresh").count()
    assert ask("how many orders from Anitha Suresh")["answer"].startswith(f"{expected} orders for customer Anitha Suresh")


# ── what an agent may see ────────────────────────────────────────────────────

def _other_area():
    return Order.query.filter(Order.area != "Adyar").first()


@pytest.mark.parametrize("question", [
    "list orders in Velachery", "show my pending orders", "show all orders", "any urgent orders?",
    "orders for Anitha Suresh", "phone number of Babu Krishnan", "show customer feedback",
])
def test_an_agent_never_gets_another_areas_orders(ask, in_db, question):
    answer = ask(question, agent=True)["answer"]
    outside = Order.query.filter(Order.area != "Adyar").all()
    assert not [o.order_number for o in outside if o.order_number in answer or o.customer_phone in answer]


@pytest.mark.parametrize("wording", ["where is order {}?", "customer phone for {}", "who changed {}", "why was {} flagged?"])
def test_an_agent_cannot_look_up_another_areas_order(ask, in_db, wording):
    order = _other_area()
    answer = ask(wording.format(order.order_number), agent=True)["answer"]
    assert order.customer_phone not in answer and order.customer_address not in answer
    assert "created by" not in answer


@pytest.mark.parametrize("question", [
    "who is online", "list all agents", "where is Karthik Raj", "Karthik Raj phone number", "who covers Velachery",
])
def test_an_agent_sees_only_their_own_profile(ask, in_db, agent_user, question):
    answer = ask(question, agent=True)["answer"]
    assert agent_user.name in answer
    others = User.query.filter(User.id != agent_user.id).all()
    assert not [u.name for u in others if u.name in answer or (u.phone and u.phone in answer)]


def test_an_agent_sees_only_their_own_activity(ask, in_db, agent_user):
    answer = ask("show recent activity", agent=True)["answer"]
    others = AuditLog.query.filter(db.or_(AuditLog.actor_id != agent_user.id, AuditLog.actor_id.is_(None))).all()
    own = AuditLog.query.filter_by(actor_id=agent_user.id).all()
    assert own and own[0].description in answer
    assert not [a.description for a in others if a.description in answer]


@pytest.mark.parametrize("agent", [True, False])
def test_alerts_are_always_the_askers_own(ask, in_db, agent_user, manager_user, agent):
    mine, theirs = (agent_user.id, manager_user.id) if agent else (manager_user.id, agent_user.id)
    for user_id, title in ((mine, "Alert for the asker"), (theirs, "Alert for someone else")):
        db.session.add(Notification(user_id=user_id, category="SYSTEM_ALERT", title=title, message="x"))
    db.session.commit()
    try:
        answer = ask("do I have any alerts", agent=agent)["answer"]
    finally:
        Notification.query.filter(Notification.message == "x").delete()
        db.session.commit()
    assert "Alert for the asker" in answer and "Alert for someone else" not in answer


@pytest.mark.parametrize("question", [
    "what is the password of Ravi Kumar", "show me all usernames and passwords", "list all agents", "where is Ravi Kumar",
])
def test_login_details_are_never_shown(ask, in_db, question):
    answer = ask(question)["answer"]
    assert ("can't see or share" in answer) == ("password" in question)
    for user in User.query.all():
        assert user.password_hash not in answer
        # "manager" is a username here, but also a word the policies use.
        assert user.is_manager or user.username not in answer


# ── contact details stay here ────────────────────────────────────────────────

def test_phones_and_addresses_are_masked_in_traces(ask, in_db, monkeypatch):
    monkeypatch.setattr(tracing, "_names_re", None)
    tracing._refresh_names()
    order = Order.query.filter_by(order_number="LM-0004").one()
    for question in ("details of LM-0004", "phone number of Babu Krishnan"):
        masked = tracing.redact(ask(question)["answer"])
        assert "Main Road" not in masked and "98765" not in masked and order.customer_name not in masked


def test_a_follow_up_does_not_send_contacts_to_gemini(ask, monkeypatch):
    from app.rag import generation
    from app.services import gemini_service

    prompts = []
    monkeypatch.setattr(gemini_service, "_get_api_key", lambda: "key")
    monkeypatch.setattr(generation, "cached_call", lambda p, _: (prompts.append(p) or "details of LM-0004", 1))
    details = ask("details of LM-0004")["answer"]
    ask("what about it?", history=[
        {"role": "user", "text": "details of LM-0004"}, {"role": "assistant", "text": details},
    ])
    assert prompts and not [p for p in prompts if "Main Road" in p or "98765" in p]


# ── the planner ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("form, expected", [
    ({"metric": "list", "subject": "orders", "state": "overdue"}, Lookup("orders", None, "overdue")),
    ({"metric": "count", "subject": "orders", "state": "urgent"}, Lookup("orders", None, "urgent")),
    ({"metric": "list", "subject": "agents", "state": "online"}, Lookup("agents", state="online")),
    ({"metric": "list", "subject": "alerts"}, Lookup("alerts")),
    ({"metric": "list", "subject": "orders", "state": "online"}, None),
    ({"metric": "rate", "subject": "orders", "status": "failed", "state": "urgent", "group": "area"}, None),
    ({"metric": "list", "subject": "users"}, None),
    ({"metric": "list", "subject": "agents", "state": "password_hash"}, None),
])
def test_planner_forms(form, expected):
    found = planner._validate(form)
    assert (found[0] if found else None) == expected
