import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.config import settings
from app.orders import MOVES, check_move
from app.errors import AppError
from tests.helpers import auth


def test_create_order(world):
    response = world.post_order()
    assert response.status_code == 201
    order = response.json()
    assert order["status"] == "PLACED"
    assert order["total"] == 498  # 2 x 249, from the menu


def test_menu_price_wins_over_the_price_sent(world):
    body = world.order_body(items=[{"name": "Paneer Tikka", "quantity": 1, "price": 1}])
    assert world.post_order(body).json()["total"] == 249


def test_unknown_item(world, monkeypatch):
    body = world.order_body(items=[{"name": "Test dish", "quantity": 2, "price": 10.5}])
    assert world.post_order(body).json()["total"] == 21  # allowed in eval mode
    monkeypatch.setattr(settings, "eval_actors_enabled", False)
    assert world.post_order(body).status_code == 422


@pytest.mark.parametrize("item", [
    {"item_id": "a1", "qty": 2, "price": 50},
    {"sku": "a1", "quantity": 2, "unit_price": 50},
    {"id": 1, "quantity": 2, "price": 50},
    {"id": 1, "name": "Dosa", "quantity": 2, "price": 50},
])
def test_other_item_field_names(world, item):
    response = world.post_order(world.order_body(items=[item]))
    assert response.status_code == 201
    assert response.json()["total"] == 100
    assert response.json()["items"][0]["name"] == str(item.get("name", item.get("id", "a1")))


@pytest.mark.parametrize("change", [
    {"items": []},
    {"items": [{"name": "Paneer Tikka", "quantity": 0}]},
    {"items": [{"name": "Paneer Tikka", "quantity": -1}]},
    {"items": [{"name": "bad\u0000name", "price": 1}]},
    {"restaurant_id": "not-an-id"},
    {"dropoff": {"lat": 200, "lng": 0}},
])
def test_invalid_orders_are_rejected(world, change):
    response = world.post_order(world.order_body(**change))
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_broken_json_is_rejected(client, world):
    headers = {**auth(world.customer), "Idempotency-Key": "k"}
    for content_type in ("application/json", "text/plain"):
        response = client.post(
            "/api/orders", content=b"{oops", headers={**headers, "Content-Type": content_type}
        )
        assert response.status_code == 422


def test_unknown_restaurant(world):
    assert world.post_order(world.order_body(restaurant_id=str(uuid.uuid4()))).status_code == 404


def test_only_customers_order(world):
    assert world.post_order(actor=world.restaurant).status_code == 403


def test_idempotency_key_is_required(client, world):
    response = client.post("/api/orders", json=world.order_body(), headers=auth(world.customer))
    assert response.status_code == 422


def test_repeat_returns_the_same_order(world):
    first = world.post_order(key="same")
    second = world.post_order(key="same")
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json()["id"] == second.json()["id"]


def test_same_key_with_different_body_conflicts(world):
    world.post_order(key="same")
    other = world.order_body(items=[{"name": "Veg Biryani", "quantity": 1}])
    response = world.post_order(other, key="same")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "idempotency_conflict"


def test_keys_of_two_customers_do_not_clash(world):
    other = world.actors(customers=1)["customers"][0]
    assert world.post_order(key="same").json()["id"] != world.post_order(key="same", actor=other).json()["id"]


def test_twenty_parallel_repeats_create_one_order(world, db):
    with ThreadPoolExecutor(20) as threads:
        responses = list(threads.map(lambda _: world.post_order(key="race"), range(20)))
    assert len({response.json()["id"] for response in responses}) == 1
    assert sorted(response.status_code for response in responses) == [200] * 19 + [201]
    count = db.execute("SELECT count(*) FROM orders WHERE customer_id = %s", (world.customer["id"],))
    assert count.fetchone() == (1,)


def test_users_only_see_their_own_orders(world):
    order = world.post_order().json()
    others = world.actors(customers=1, restaurants=1, riders=1)
    for group in ("customers", "restaurants", "riders"):
        assert world.get_order(order, others[group][0]).status_code == 403
        assert world.set_status(order, "CANCELLED", others[group][0]).status_code == 403
    assert world.get_order(order, world.restaurant).status_code == 200


def test_accepting_needs_payment(world):
    order = world.post_order().json()
    response = world.set_status(order, "ACCEPTED")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "payment_required"
    world.pay(order)
    assert world.set_status(order, "ACCEPTED").json()["status"] == "ACCEPTED"


STATES = ["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


def test_every_move_not_in_the_table_is_rejected():
    for role in ("customer", "restaurant", "rider", "admin"):
        for old in STATES:
            for new in STATES[1:]:
                if role in MOVES.get((old, new), ()):
                    check_move(role, old, new)
                else:
                    with pytest.raises(AppError) as error:
                        check_move(role, old, new)
                    assert error.value.status in (403, 409)


def test_illegal_moves_over_http(world):
    order = world.post_order().json()
    world.pay(order)
    assert world.set_status(order, "READY").status_code == 409  # skips ACCEPTED
    assert world.set_status(order, "DELIVERED").status_code == 403  # not a restaurant's job
    assert world.set_status(order, "ACCEPTED", world.customer).status_code == 403
    assert world.set_status(order, "EATEN").status_code == 422


def test_customer_cancels_only_before_acceptance(world):
    order = world.post_order().json()
    assert world.set_status(order, "CANCELLED", world.customer).json()["status"] == "CANCELLED"

    order = world.post_order().json()
    world.pay(order)
    world.set_status(order, "ACCEPTED")
    assert world.set_status(order, "CANCELLED", world.customer).status_code == 409


def test_cancelling_a_paid_order_marks_a_refund(world):
    order = world.post_order().json()
    world.pay(order)
    cancelled = world.set_status(order, "CANCELLED", world.customer).json()
    assert cancelled["payment_status"] == "refund_due"
