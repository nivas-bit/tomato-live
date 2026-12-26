from types import SimpleNamespace as Obj

import anthropic
import pytest

from app import support
from app.auth import create_token
from app.config import settings
from tests.helpers import auth


def ask(world, question="Where is my order?", actor=None, **extra):
    return world.client.post(
        "/api/support/ask", json={"question": question, **extra}, headers=auth(actor or world.customer)
    )


def test_plain_answer_without_llm(world):
    order = world.post_order().json()
    data = ask(world).json()  # no order_id: the latest order is used
    assert data["order_id"] == order["id"]
    assert data["source"] == "database"
    assert "has been placed" in data["answer"]


def test_other_peoples_orders_stay_private(world):
    order = world.post_order().json()
    stranger = world.actors(customers=1)["customers"][0]
    assert ask(world, actor=stranger, order_id=order["id"]).status_code == 403
    assert ask(world, actor=stranger).status_code == 404  # has no orders


@pytest.mark.parametrize("changes, reason", [
    ("placed_at = now() - interval '6 min'", "PAYMENT_PENDING"),
    ("payment_status = 'paid', paid_at = now() - interval '6 min'", "RESTAURANT_NOT_ACCEPTED"),
    ("status = 'ACCEPTED', accepted_at = now() - interval '21 min'", "KITCHEN_SLOW"),
    ("status = 'READY', ready_at = now() - interval '4 min'", "NO_RIDER_AVAILABLE"),
    ("status = 'PICKED_UP', picked_up_at = now() - interval '31 min'", "DELIVERY_SLOW"),
    ("status = 'ACCEPTED', accepted_at = now()", None),
    ("status = 'DELIVERED'", None),
])
def test_delay_reasons(world, db, changes, reason):
    order = world.post_order().json()
    db.execute(f"UPDATE orders SET {changes} WHERE id = %s", (order["id"],))
    data = ask(world, "Why is it late?").json()
    assert data["delay_reason"] == reason
    assert ("running late" in data["answer"]) == (reason is not None)


def test_delay_report_is_for_admins(client, world, db):
    order = world.post_order().json()
    db.execute("UPDATE orders SET placed_at = now() - interval '6 min' WHERE id = %s", (order["id"],))
    assert client.get("/api/support/delays", headers=auth(world.customer)).status_code == 403
    admin = db.execute("INSERT INTO users (role, name) VALUES ('admin', 'Ops') RETURNING id").fetchone()[0]
    report = client.get("/api/support/delays", headers=auth({"token": create_token(admin, "admin")})).json()
    assert {"order_id": order["id"], "status": "PLACED", "reason": "PAYMENT_PENDING"} in report["orders"]
    assert report["counts"]["PAYMENT_PENDING"] >= 1


class FakeLLM:
    """Stands in for the Anthropic client and plays back prepared replies."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []
        self.messages = self

    def __call__(self, **options):
        return self

    def create(self, **request):
        self.requests.append({**request, "messages": list(request["messages"])})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def use(monkeypatch, *replies):
    fake = FakeLLM(*replies)
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    monkeypatch.setattr(anthropic, "Anthropic", fake)
    return fake


TOOL_CALL = Obj(stop_reason="tool_use", content=[Obj(type="tool_use", id="t1", name="get_order", input={})])


def text(words, stop_reason="end_turn"):
    return Obj(stop_reason=stop_reason, content=[Obj(type="text", text=words)])


def test_llm_answers_from_the_tool_result(world, monkeypatch):
    order = world.post_order().json()
    fake = use(monkeypatch, TOOL_CALL, text("It was just placed!"))
    data = ask(world).json()
    assert (data["source"], data["answer"]) == ("llm", "It was just placed!")
    tool_result = fake.requests[1]["messages"][-1]["content"][0]
    assert order["id"] in tool_result["content"] and "PLACED" in tool_result["content"]


@pytest.mark.parametrize("replies", [
    [anthropic.AnthropicError("no connection")],
    [text("Probably fine!")],  # answered without looking at the order
    [TOOL_CALL, text("", "refusal")],
    [TOOL_CALL, text("It is on", "max_tokens")],
    [TOOL_CALL] * 4,
])
def test_llm_failure_falls_back_to_the_database(world, monkeypatch, replies):
    world.post_order()
    use(monkeypatch, *replies)
    data = ask(world).json()
    assert data["source"] == "database" and "has been placed" in data["answer"]
