"""Shortcuts that act like the real apps, only through the public API."""
import hashlib
import hmac
import json
import time
import uuid

SECRET = "whsec_aiopen_r2_test"


def auth(actor):
    return {"Authorization": f"Bearer {actor['token']}"}


def sign(raw: bytes, timestamp=None, secret=SECRET) -> str:
    t = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(secret.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
    return f"t={t},v1={digest}"


class World:
    def __init__(self, client, near):
        self.client = client
        self.near = near
        made = self.actors(customers=1, restaurants=1)
        self.customer = made["customers"][0]
        self.restaurant = made["restaurants"][0]

    def actors(self, **counts):
        response = self.client.post("/api/eval/actors", json={"near": self.near, **counts})
        assert response.status_code == 200, response.text
        return response.json()

    def riders(self, count=1, capacity=2):
        return self.actors(riders=count, rider_capacity=capacity)["riders"]

    def move_rider(self, rider, lat_offset=0.0):
        body = {"lat": self.near["lat"] + lat_offset, "lng": self.near["lng"]}
        response = self.client.post(
            f"/api/riders/{rider['id']}/location", json=body, headers=auth(rider)
        )
        assert response.status_code == 200, response.text

    def order_body(self, **extra):
        return {
            "restaurant_id": self.restaurant["id"],
            "items": [{"name": "Paneer Tikka", "quantity": 2}],
            **extra,
        }

    def post_order(self, body=None, key=None, actor=None):
        return self.client.post(
            "/api/orders",
            json=body or self.order_body(),
            headers={**auth(actor or self.customer), "Idempotency-Key": key or str(uuid.uuid4())},
        )

    def webhook(self, event, **sign_args):
        raw = json.dumps(event).encode()
        return self.client.post(
            "/api/payments/webhook", content=raw, headers={"X-Signature": sign(raw, **sign_args)}
        )

    def pay(self, order, amount=None, event_id=None):
        return self.webhook({
            "id": event_id or str(uuid.uuid4()),
            "type": "payment.succeeded",
            "data": {
                "order_id": order["id"],
                "amount": order["total"] if amount is None else amount,
            },
        })

    def set_status(self, order, status, actor=None):
        return self.client.post(
            f"/api/orders/{order['id']}/status",
            json={"status": status},
            headers=auth(actor or self.restaurant),
        )

    def get_order(self, order, actor=None):
        return self.client.get(f"/api/orders/{order['id']}", headers=auth(actor or self.customer))

    def ready_order(self):
        order = self.post_order().json()
        assert self.pay(order).status_code == 200
        assert self.set_status(order, "ACCEPTED").status_code == 200
        assert self.set_status(order, "READY").status_code == 200
        return order

    def offers(self, rider):
        response = self.client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider))
        assert response.status_code == 200, response.text
        return response.json()["offers"]

    def accept(self, rider, offer_id):
        return self.client.post(
            f"/api/riders/{rider['id']}/offers/{offer_id}/accept", headers=auth(rider)
        )
