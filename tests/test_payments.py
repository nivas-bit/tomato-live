import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.helpers import sign


def payment_status(world, order):
    return world.get_order(order).json()["payment_status"]


def test_payment_marks_the_order_paid(world):
    order = world.post_order().json()
    response = world.pay(order)
    assert response.status_code == 200 and response.json() == {"status": "processed"}
    assert payment_status(world, order) == "paid"


def test_replayed_event_does_nothing(world, db):
    order = world.post_order().json()
    event_id = str(uuid.uuid4())
    with ThreadPoolExecutor(10) as threads:
        responses = list(threads.map(lambda _: world.pay(order, event_id=event_id), range(10)))
    statuses = sorted(response.json()["status"] for response in responses)
    assert statuses == ["duplicate"] * 9 + ["processed"]


def test_event_id_cannot_pay_a_second_order(world):
    first, second = world.post_order().json(), world.post_order().json()
    event_id = str(uuid.uuid4())
    world.pay(first, event_id=event_id)
    assert world.pay(second, event_id=event_id).json() == {"status": "duplicate"}
    assert payment_status(world, second) == "pending"


@pytest.mark.parametrize("amount", [1, 497.99, 498.01, 100_000])
def test_wrong_amount_is_rejected(world, amount):
    order = world.post_order().json()
    event_id = str(uuid.uuid4())
    response = world.pay(order, amount=amount, event_id=event_id)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "amount_mismatch"
    assert payment_status(world, order) == "pending"
    # The failed event was not stored, so a corrected one still works.
    assert world.pay(order, event_id=event_id).json() == {"status": "processed"}


def test_bad_signatures(client, world):
    order = world.post_order().json()
    raw = json.dumps({
        "id": "evt", "type": "payment.succeeded",
        "data": {"order_id": order["id"], "amount": order["total"]},
    }).encode()
    now = int(time.time())
    good = sign(raw)
    bad_headers = [
        "", "nonsense", f"t={now}", "t=abc,v1=00", good.replace("v1=", "v1=0"),
        sign(raw, secret="wrong-secret"),
        sign(raw, timestamp=now - 3600), sign(raw, timestamp=now + 3600),
        good.replace(f"t={good[2:12]}", f"t={int(good[2:12]) - 1}"),  # changed time
    ]
    for header in bad_headers:
        response = client.post("/api/payments/webhook", content=raw, headers={"X-Signature": header})
        assert response.status_code == 401, header
    assert client.post("/api/payments/webhook", content=raw).status_code == 401
    # One extra space: same JSON, but not the bytes that were signed.
    response = client.post("/api/payments/webhook", content=raw + b" ", headers={"X-Signature": good})
    assert response.status_code == 401
    assert payment_status(world, order) == "pending"


@pytest.mark.parametrize("event", [
    {}, [], {"id": "x", "type": "payment.succeeded"},
    {"id": "x", "type": "payment.succeeded", "data": {}},
    {"id": "x", "type": "payment.succeeded", "data": {"order_id": "no", "amount": 1}},
    {"id": "\u0000", "type": "payment.succeeded",
     "data": {"order_id": "00000000-0000-0000-0000-000000000000", "amount": 1}},
])
def test_signed_but_malformed_events(world, event):
    assert world.webhook(event).status_code in (404, 422)


def test_unknown_order_and_other_event_types(world):
    assert world.pay({"id": str(uuid.uuid4()), "total": 5}).status_code == 404
    response = world.webhook({"id": "y", "type": "payment.failed", "data": {}})
    assert response.json() == {"status": "ignored"}


def test_payment_for_a_cancelled_order_is_refunded(world):
    order = world.post_order().json()
    world.set_status(order, "CANCELLED", world.customer)
    world.pay(order)
    assert payment_status(world, order) == "refund_due"
