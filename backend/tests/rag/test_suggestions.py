"""AI Chat's suggestion buttons, "were all …?", earnings, performance and who should take which order."""

import re
import shutil
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.extensions import db
from app.models import Order, User
from app.models.chat_history import ChatIntent
from app.models.order import OrderStatus
from app.models.user import UserRole
from app.rag import records
from app.rag.analytics import Plan
from app.rag.records import Lookup
from app.rag.router import extract_filters
from app.rag.service import answer_query, database_query
from app.services import chat_service, order_service

CHAT_PAGE = Path(__file__).parents[3] / "frontend/src/pages/Chat.tsx"
OPEN = (OrderStatus.PENDING, OrderStatus.IN_TRANSIT)


@pytest.fixture()
def data(app):
    """The seeded database, put back as it was afterwards."""
    with app.app_context():
        path = db.engine.url.database
        shutil.copy(path, f"{path}.before")
        yield
        db.session.remove()
        db.engine.dispose()
        shutil.copy(f"{path}.before", path)


@pytest.fixture()
def ask(data, manager_user, agent_user):
    return lambda question, agent=False: answer_query(agent_user if agent else manager_user, question)["answer"]


def _user(username):
    return User.query.filter_by(username=username).one()


def _colleague(area="Adyar", name="Anu Second"):
    """A second agent in an area: the seed has one in each."""
    agent = User(username=name.split()[0].lower(), password_hash="x", role=UserRole.AGENT, name=name, area=area)
    db.session.add(agent)
    db.session.commit()
    return agent


def _parse(question):
    return records.parse(question, extract_filters(question))


# ── the buttons ──────────────────────────────────────────────────────────────

def _buttons():
    page = CHAT_PAGE.read_text()
    return [
        (username, text)
        for username, name in (("ravi.kumar", "AGENT"), ("manager", "MANAGER"))
        for text in re.findall(r"'([^']+)'", re.search(rf"{name}_SUGGESTIONS = \[(.*?)\]", page, re.S).group(1))
    ]


@pytest.mark.parametrize("username, question", _buttons())
def test_every_button_is_answered_from_the_database(data, username, question):
    """Regression: some were answered with policy documents, or that there wasn't enough information."""
    reply = chat_service.handle_chat_message(_user(username), question)
    assert "[sql:" in reply["reply"] or reply["intent"] == ChatIntent.POSTPONE_QUERY
    assert "SOP:" not in reply["reply"]


@pytest.mark.parametrize("username, question, intent, says", [
    ("manager", "Suggest reassignments for today", ChatIntent.REASSIGN_SUGGESTION, "reassignments to suggest"),
    ("manager", "How are my agents performing this week?", ChatIntent.AGENT_PERFORMANCE, "Delivery success by agent"),
    ("ravi.kumar", "How much will I earn today?", ChatIntent.EARNINGS_QUERY, "Your earnings on"),
    ("manager", "Were all orders delivered?", ChatIntent.GENERAL, "No, "),
])
def test_both_chats_give_the_same_answer(data, username, question, intent, says):
    user = _user(username)
    reply = chat_service.handle_chat_message(user, question)
    assert reply["intent"] == intent and says in reply["reply"]
    assert reply["reply"] == answer_query(user, question)["answer"]
    assert reply["context_data"]["rag_route"] in ("analytics", "live_records")


# ── "were all orders delivered?" ─────────────────────────────────────────────

@pytest.mark.parametrize("question, expected", [
    ("Were all orders delivered?", Plan("all", "orders", "delivered")),
    ("have all my orders been delivered", Plan("all", "orders", "delivered")),
    ("did Ravi deliver all his orders?", Plan("all", "orders", "delivered")),
    ("Weren't all orders delivered?", Plan("all", "orders", "delivered")),
    ("is everything delivered?", Plan("all", "orders", "delivered")),
    ("Are all urgent orders delivered?", Plan("all", "orders", "delivered", state="urgent")),
    ("were all orders due yesterday delivered?", Plan("all", "orders", "delivered", by_deadline=True)),
    # Lists, and orders already said to be of one status.
    ("what are all the delivered orders?", Lookup("orders", "delivered")),
    ("show all delivered orders", Lookup("orders", "delivered")),
    ("all orders delivered today", Lookup("orders", "delivered")),
    ("Were all the failed orders postponed?", Lookup("orders", "failed or postponed")),
])
def test_yes_or_no_questions(question, expected):
    assert _parse(question) == expected


def test_no_says_how_many_and_what_became_of_the_rest(ask):
    total, delivered = Order.query.count(), Order.query.filter_by(status=OrderStatus.DELIVERED).count()
    answer = ask("Were all orders delivered?")
    assert answer.startswith(f"No, {delivered} of {total} orders are delivered. The other {total - delivered}: ")
    assert "LM-" not in answer


def test_yes_only_when_it_is_true(ask):
    adyar = Order.query.filter_by(area="Adyar").all()
    for order in adyar:
        order.status = OrderStatus.DELIVERED
    db.session.commit()
    assert ask("Were all orders in Adyar delivered?").startswith(f"Yes, all {len(adyar)} orders in Adyar are delivered.")
    assert ask("Were all orders delivered?", agent=True).startswith("Yes, ")
    adyar[0].status = OrderStatus.FAILED
    db.session.commit()
    assert ask("Were all orders delivered?", agent=True).startswith(f"No, {len(adyar) - 1} of {len(adyar)} orders in Adyar")
    assert ask("Were all orders on 1 January 2020 delivered?").startswith("There are no orders on 2020-01-01.")


# ── earnings ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("question, metric", [
    ("How much will I earn today?", "earnings"), ("how much have I made today", "earnings"),
    ("What is my pay for this month?", "earnings"), ("How much did the team earn this week?", "earnings"),
    ("which agent earned the most?", "payment_total"), ("agent earnings this month", "payment_total"),
    ("how can I earn more?", None), ("when do I get my earnings", None), ("how much progress have we made", None),
    ("how much did we save this week?", None),
])
def test_questions_about_earnings(question, metric):
    assert getattr(_parse(question), "metric", None) == metric


def _rupees(text):
    return [int(n.replace(",", "")) for n in re.findall(r"₹([\d,]+)", text)]


def test_earnings_today_are_todays_and_the_askers_own(ask, agent_user):
    colleague, now = _colleague(), datetime.now(timezone.utc)
    mine = Order.query.filter_by(agent_id=agent_user.id).order_by(Order.id).all()
    for i, order in enumerate(mine):
        order.created_at, order.payment_amount = now - timedelta(days=3), 10 ** i
        order.status = OrderStatus.DELIVERED
    mine[0].created_at = mine[1].created_at = now   # delivered, placed today: 1 + 10
    mine[2].status = OrderStatus.PENDING            # still to deliver, from days ago: 100
    mine[3].created_at, mine[3].agent_id = now, colleague.id
    db.session.commit()

    answer = ask("How much will I earn today?", agent=True)
    assert _rupees(answer) == [11, 100]
    assert "from 2 delivered orders" in answer and "the 1 open order" in answer
    assert date.today().isoformat() in answer and "sav" not in answer.lower().replace("doesn't save", "")
    assert _rupees(ask(f"how much did {colleague.name} earn today")) == [1000]


def test_no_earnings_yet_is_said_with_what_is_still_to_come(ask, agent_user):
    Order.query.update({"created_at": datetime.now(timezone.utc) - timedelta(days=2)})
    db.session.commit()
    waiting = Order.query.filter(Order.agent_id == agent_user.id, Order.status.in_(OPEN)).all()
    answer = ask("How much will I earn today?", agent=True)
    assert _rupees(answer) == [0, sum(o.payment_amount for o in waiting)] and "yet" in answer


def test_an_agent_cannot_ask_what_a_colleague_earned(ask, agent_user):
    mine = sum(o.payment_amount for o in Order.query.filter_by(agent_id=agent_user.id, status=OrderStatus.DELIVERED))
    answer = ask("how much did Karthik Raj earn?", agent=True)
    assert answer.startswith("You can only see your own earnings.")
    assert _rupees(answer)[0] == mine and "Karthik" not in answer


def test_savings_are_not_called_earnings_or_deliveries(data, monkeypatch):
    monkeypatch.setattr(chat_service.intent_predictor, "predict_intent", lambda _: (ChatIntent.EARNINGS_QUERY, 0.9))
    reply = chat_service.handle_chat_message(_user("manager"), "How much did we save this week?")["reply"]
    assert "AI savings over the last 7 days" in reply and "deliveries completed" not in reply


# ── performance ──────────────────────────────────────────────────────────────

EVERY_AGENT = Plan("performance", "orders", group="agent", everyone=True)


@pytest.mark.parametrize("question, expected", [
    ("How are my agents performing this week?", EVERY_AGENT), ("how is the team doing?", EVERY_AGENT),
    ("how well are the drivers performing", EVERY_AGENT), ("agent performance report", EVERY_AGENT),
    ("How is Ravi performing?", EVERY_AGENT), ("show me Ravi's delivery stats", EVERY_AGENT),
    ("how am I doing?", EVERY_AGENT),
    ("how are my areas performing?", Plan("performance", "orders", group="area", everyone=True)),
    ("who is the best agent?", Plan("performance", "orders", group="agent")),
    ("how is the traffic doing?", None), ("how do I reassign an order", None), ("how is business doing?", None),
])
def test_questions_about_performance(data, manager_user, question, expected):
    assert database_query(question, extract_filters(question), manager_user)[0] == expected


def test_every_agent_is_named(ask):
    idle = _colleague()
    answer = ask("How are my agents performing?")
    for agent in User.query.filter_by(role=UserRole.AGENT):
        assert agent.name in answer
    assert f"Nothing delivered or failed: {idle.name}" in answer


def test_a_week_with_nothing_finished_yet_goes_back_seven_days(ask):
    Order.query.update({"created_at": datetime.now(timezone.utc) - timedelta(days=2)})
    db.session.commit()
    answer = ask("how are my agents performing today?")
    assert "so this covers the last 7 days" in answer and "Highest" in answer
    Order.query.update({"created_at": datetime.now(timezone.utc) - timedelta(days=40)})
    db.session.commit()
    assert "last 7 days" not in ask("how are my agents performing today?")


@pytest.mark.parametrize("question", [
    "How are the agents performing?", "How is Karthik Raj performing?", "how am I performing?", "who needs training?",
])
def test_an_agent_never_sees_a_colleagues_results(data, agent_user, monkeypatch, question):
    """Regression: AI Chat told agents who the best and the worst were."""
    _colleague()
    monkeypatch.setattr(chat_service.intent_predictor, "predict_intent", lambda _: (ChatIntent.AGENT_PERFORMANCE, 0.9))
    reply = chat_service.handle_chat_message(_user("ravi.kumar"), question)["reply"]
    others = User.query.filter(User.id != agent_user.id, User.role == UserRole.AGENT)
    assert "You delivered" in reply and not [u.name for u in others if u.name in reply]


# ── who should take which order ──────────────────────────────────────────────

@pytest.mark.parametrize("question, suggests", [
    ("Suggest reassignments for today", True), ("Which orders should be reassigned?", True),
    ("Who should take over the Velachery deliveries?", True), ("Which orders should I move to another agent?", True),
    ("Help me redistribute the orders", True), ("Reassign the workload to less loaded agents", True),
    ("When should I reassign an order?", False), ("What is the policy for reassigning orders?", False),
    ("should we postpone or reassign?", False), ("how do I reassign an order", False), ("who can reassign orders?", False),
    ("who reassigned orders today", False), ("which orders were reassigned today", False),
    ("who is available to take more orders", False), ("who should take over LM-0012?", False),
])
def test_questions_about_reassigning(question, suggests):
    assert (_parse(question) == Lookup("reassign")) == suggests


def _moves(answer):
    return re.findall(r"(LM-\d+) \(.*?Give it to ([\w ]+), who", answer)


def _carry_out(answer):
    """Make the suggested moves, each checked by the rule the app itself applies."""
    for number, name in _moves(answer):
        order = Order.query.filter_by(order_number=number).one()
        order.agent_id = order_service._validate_agent_assignment(order.area, User.query.filter_by(name=name).one().id).id
    db.session.commit()


def test_nothing_is_suggested_that_the_app_would_refuse(ask):
    """Regression: it advised moving orders to other areas, which the app doesn't allow."""
    answer = ask("Suggest reassignments for today")
    assert "no reassignments to suggest" in answer and "Busiest now" in answer and not _moves(answer)

    unassigned = Order.query.filter(Order.status.in_(OPEN)).limit(3).all()
    for order in unassigned:
        order.agent_id = None
    db.session.commit()
    answer = ask("Suggest reassignments for today")
    assert {number for number, _ in _moves(answer)} == {o.order_number for o in unassigned}
    _carry_out(answer)
    assert "no reassignments to suggest" in ask("Suggest reassignments for today")


def test_work_is_evened_out_within_an_area(ask, agent_user):
    colleague = _colleague()
    on_its_way = Order.query.filter_by(area="Adyar", status=OrderStatus.IN_TRANSIT).one().order_number
    answer = ask("Suggest reassignments for today")
    assert _moves(answer) and {name for _, name in _moves(answer)} == {colleague.name}
    assert on_its_way not in answer
    _carry_out(answer)
    has = [Order.query.filter(Order.agent_id == i, Order.status.in_(OPEN)).count() for i in (agent_user.id, colleague.id)]
    assert abs(has[0] - has[1]) <= 1
    assert "In Adyar, agents already have about the same number" in ask("Suggest reassignments in Adyar")


def test_the_reason_nothing_can_move_is_the_real_one(ask):
    """Regression: with one shared area, it said agents had about the same number whatever the reason was."""
    everywhere = Order.query.filter(Order.status.in_(OPEN)).with_entities(Order.area).distinct().count()
    answer = ask("Suggest reassignments for today")
    assert "every area with open orders has only one." in answer and "In Adyar" not in answer

    _colleague()
    Order.query.filter(Order.area == "Adyar", Order.status.in_(OPEN)).update({"status": OrderStatus.IN_TRANSIT})
    db.session.commit()
    answer = ask("Suggest reassignments for today")
    assert f"{everywhere - 1} of the {everywhere} areas with open orders have only one." in answer
    assert "In Adyar, the orders that could have moved are already on their way." in answer
    assert "about the same number" not in answer and not _moves(answer)


def test_orders_of_an_agent_who_left_are_given_to_someone(ask, agent_user):
    _user("ravi.kumar").is_active = False
    db.session.commit()
    assert "no active agent covers Adyar" in ask("Suggest reassignments for today")
    colleague = _colleague()
    answer = ask("Suggest reassignments for today")
    waiting = Order.query.filter(Order.agent_id == agent_user.id, Order.status.in_(OPEN)).count()
    assert len(_moves(answer)) == waiting and {name for _, name in _moves(answer)} == {colleague.name}


def test_only_a_manager_is_told_who_should_take_an_order(ask, agent_user):
    answer = ask("Suggest reassignments for today", agent=True)
    assert answer.startswith("Only a manager can reassign orders")
    assert not [u.name for u in User.query.filter(User.id != agent_user.id) if u.name in answer]
