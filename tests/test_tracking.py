import json
import threading
import time

import pytest

from app import dispatch
from app.tracking import eta_seconds, haversine_km, hub
from tests.helpers import auth


def test_haversine():
    delhi, mumbai = (28.6139, 77.2090), (19.0760, 72.8777)
    assert haversine_km(delhi, mumbai) == pytest.approx(1148, abs=10)
    assert haversine_km(delhi, delhi) == 0


def test_eta_goes_through_the_restaurant_before_pickup():
    order = {"pickup_lat": 0, "pickup_lng": 0, "dropoff_lat": 0, "dropoff_lng": 0.1}
    rider = {"lat": 0, "lng": 0.1}  # already at the customer's door
    assert eta_seconds({**order, "status": "PICKED_UP"}, rider) == 0
    # there and back: 22.2 km at 20 km/h
    assert eta_seconds({**order, "status": "READY"}, rider) == pytest.approx(4003, abs=10)
    assert eta_seconds({**order, "status": "READY"}, None) is None


def test_track_needs_access(client, world):
    order = world.post_order().json()
    stranger = world.actors(customers=1)["customers"][0]
    assert client.get(f"/api/orders/{order['id']}/track", headers=auth(stranger)).status_code == 403
    assert client.get(f"/api/orders/{order['id']}/track").status_code == 401


class Viewer:
    """Reads the stream in a thread, like the customer's app."""

    def __init__(self, client, order, customer):
        self.updates, self.finished = [], threading.Event()
        self.args = (client, order, customer)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        client, order, customer = self.args
        with client.stream("GET", f"/api/orders/{order['id']}/track", headers=auth(customer)) as r:
            self.content_type = r.headers["content-type"]
            for line in r.iter_lines():
                if line.startswith("data: "):
                    self.updates.append(json.loads(line[6:]))
        self.finished.set()

    def wait_for(self, check, seconds=5):
        deadline = time.time() + seconds
        while time.time() < deadline:
            for update in self.updates:
                if check(update):
                    return update
            time.sleep(0.02)
        raise AssertionError(f"not seen in {self.updates}")


def test_live_updates_until_delivered(client, world):
    rider = world.riders()[0]
    order = world.post_order(world.order_body(
        dropoff={"lat": world.near["lat"] + 0.02, "lng": world.near["lng"]}
    )).json()
    viewer = Viewer(client, order, world.customer)
    viewer.wait_for(lambda u: u["status"] == "PLACED")
    assert viewer.content_type.startswith("text/event-stream")

    world.pay(order)
    world.set_status(order, "ACCEPTED")
    viewer.wait_for(lambda u: u["status"] == "ACCEPTED")
    world.set_status(order, "READY")
    dispatch.process_order(order["id"])
    world.accept(rider, world.offers(rider)[0]["offer_id"])
    viewer.wait_for(lambda u: u["rider_id"] == rider["id"] and u["eta_seconds"] > 0)

    world.set_status(order, "PICKED_UP", rider)
    viewer.wait_for(lambda u: u["status"] == "PICKED_UP")
    world.move_rider(rider, 0.0123)  # a location ping reaches the customer
    seen = viewer.wait_for(
        lambda u: u["rider_location"]
        and abs(u["rider_location"]["lat"] - world.near["lat"] - 0.0123) < 1e-4
    )
    assert seen["rider_location"]["online"] is True

    world.set_status(order, "DELIVERED", rider)
    viewer.wait_for(lambda u: u["status"] == "DELIVERED")
    assert viewer.finished.wait(5), "the stream must end after delivery"
    assert f"order:{order['id']}" not in hub.listeners  # nothing left behind
