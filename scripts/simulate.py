"""Plays a busy evening against a running server, only through its API.

    python scripts/simulate.py --url http://localhost:8000
    python scripts/simulate.py --url ... --orders 300 --seconds 120

Needs WEBHOOK_SECRET (same as the server) in the environment, and
EVAL_ACTORS_ENABLED=true on the server.

Riders move, ping every 5 seconds, and send every accept request TWICE at the
same moment, to try to provoke a double assignment.
"""
import argparse
import asyncio
import hashlib
import hmac
import json
import os
import random
import time
import uuid
from collections import Counter, defaultdict

import httpx

CENTRE = {"lat": 12.9716, "lng": 77.5946}


class Simulation:
    def __init__(self, http, options):
        self.http = http
        self.options = options
        self.http_codes = Counter()
        self.accepted_by = defaultdict(list)  # order id -> riders told "accepted"
        self.ready_at = {}
        self.waits = []  # seconds from READY to an accepted offer
        self.delivered = set()
        self.mine = set()  # orders created by this run
        self.stop = False

    async def call(self, method, path, actor=None, **extra):
        headers = extra.pop("headers", {})
        if actor:
            headers["Authorization"] = f"Bearer {actor['token']}"
        try:
            response = await self.http.request(method, path, headers=headers, **extra)
        except httpx.HTTPError as exc:
            self.http_codes[type(exc).__name__] += 1
            return None
        self.http_codes[response.status_code] += 1
        return response

    async def set_status(self, order_id, status, actor):
        response = await self.call(
            "POST", f"/api/orders/{order_id}/status", actor, json={"status": status}
        )
        return response is not None and response.status_code == 200

    # ---------- riders ----------

    async def rider(self, rider):
        await asyncio.sleep(random.random())  # do not all start together
        position = {k: v + random.uniform(-0.02, 0.02) for k, v in CENTRE.items()}
        next_ping = 0
        deliveries = set()
        while not self.stop:
            if time.monotonic() >= next_ping:
                position = {k: v + random.uniform(-0.0005, 0.0005) for k, v in position.items()}
                await self.call("POST", f"/api/riders/{rider['id']}/location", rider, json=position)
                next_ping = time.monotonic() + 5
            response = await self.call("GET", f"/api/riders/{rider['id']}/offers", rider)
            if response is not None and response.status_code == 200:
                for offer in response.json()["offers"]:
                    if offer["order_id"] in self.mine and await self.accept(rider, offer):
                        task = asyncio.create_task(self.deliver(rider, offer["order_id"]))
                        deliveries.add(task)
                        task.add_done_callback(deliveries.discard)
            await asyncio.sleep(1)

    async def accept(self, rider, offer):
        path = f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept"
        results = await asyncio.gather(*[self.call("POST", path, rider) for _ in range(2)])
        wins = sum(r is not None and r.status_code == 200 for r in results)
        order_id = offer["order_id"]
        self.accepted_by[order_id] += [rider["id"]] * wins
        if wins:
            self.waits.append(time.monotonic() - self.ready_at.get(order_id, time.monotonic()))
        return wins > 0

    async def deliver(self, rider, order_id):
        await asyncio.sleep(random.uniform(2, 5))
        if await self.set_status(order_id, "PICKED_UP", rider):
            await asyncio.sleep(random.uniform(5, 10))
            if await self.set_status(order_id, "DELIVERED", rider):
                self.delivered.add(order_id)

    # ---------- orders ----------

    async def order(self, customer, restaurant):
        response = await self.call(
            "POST", "/api/orders", customer,
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json={
                "restaurant_id": restaurant["id"],
                "items": [{"name": "Veg Biryani", "quantity": random.randint(1, 3)}],
                "dropoff": {k: v + random.uniform(-0.02, 0.02) for k, v in CENTRE.items()},
            },
        )
        if response is None or response.status_code != 201:
            return
        order = response.json()
        self.mine.add(order["id"])
        raw = json.dumps({
            "id": str(uuid.uuid4()), "type": "payment.succeeded",
            "data": {"order_id": order["id"], "amount": order["total"]},
        }).encode()
        t = int(time.time())
        secret = os.environ["WEBHOOK_SECRET"].encode()
        digest = hmac.new(secret, f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
        await self.call(
            "POST", "/api/payments/webhook", content=raw,
            headers={"X-Signature": f"t={t},v1={digest}"},
        )
        await self.set_status(order["id"], "ACCEPTED", restaurant)
        self.ready_at[order["id"]] = time.monotonic()
        await self.set_status(order["id"], "READY", restaurant)

    # ---------- the whole run ----------

    async def run(self):
        o = self.options
        response = await self.call("POST", "/api/eval/actors", json={
            "riders": o.riders, "restaurants": 20, "customers": 50,
            "near": CENTRE, "rider_capacity": 2,
        })
        if response is None or response.status_code != 200:
            raise SystemExit("Could not create actors. Is EVAL_ACTORS_ENABLED=true on the server?")
        actors = response.json()
        riders = [asyncio.create_task(self.rider(rider)) for rider in actors["riders"]]

        started = time.monotonic()
        orders = []
        for number in range(o.orders):  # spread evenly over the time given
            await asyncio.sleep(max(0, started + number * o.seconds / o.orders - time.monotonic()))
            pair = random.choice(actors["customers"]), random.choice(actors["restaurants"])
            orders.append(asyncio.create_task(self.order(*pair)))
        await asyncio.gather(*orders)
        placed_in = time.monotonic() - started

        deadline = time.monotonic() + o.finish_seconds
        while len(self.delivered) < len(self.mine) and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
        self.stop = True
        await asyncio.gather(*riders)
        return self.report(placed_in)

    def report(self, placed_in):
        doubles = sum(len(riders) > 1 for riders in self.accepted_by.values())
        waits = sorted(self.waits) or [0]
        server_errors = sum(
            n for code, n in self.http_codes.items() if not isinstance(code, int) or code >= 500
        )
        print(f"Orders created:      {len(self.mine)} of {self.options.orders} in {placed_in:.0f}s")
        print(f"Orders assigned:     {len(self.accepted_by_someone())}")
        print(f"Orders delivered:    {len(self.delivered)}")
        print(f"Double assignments:  {doubles}")
        print(f"READY to assigned:   median {waits[len(waits) // 2]:.1f}s, slowest {waits[-1]:.1f}s")
        print(f"Requests by result:  {dict(self.http_codes)}")
        print(f"Server/network errors: {server_errors}")
        return doubles == 0 and len(self.delivered) == self.options.orders and server_errors == 0

    def accepted_by_someone(self):
        return [order for order, riders in self.accepted_by.items() if riders]


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--seconds", type=float, default=30, help="time over which orders arrive")
    parser.add_argument("--finish-seconds", type=float, default=90, help="extra time to deliver")
    options = parser.parse_args()
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=200)
    async with httpx.AsyncClient(base_url=options.url, timeout=30, limits=limits) as http:
        passed = await Simulation(http, options).run()
    print("PASSED" if passed else "FAILED")
    raise SystemExit(0 if passed else 1)


if __name__ == "__main__":
    asyncio.run(main())
