"""Dispatch rules and races. The worker process is not running here; the
tests call its functions directly, so they decide exactly when things happen."""
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from app import dispatch
from app.auth import create_token
from app.redis_client import (
    DISPATCH_QUEUE_KEY, RIDER_LAST_SEEN_KEY, redis_client,
)
from tests.helpers import auth


def assigned_rider(db, order):
    rider_id = db.execute("SELECT rider_id FROM orders WHERE id = %s", (order["id"],)).fetchone()[0]
    return str(rider_id) if rider_id else None


def load(db, rider):
    return db.execute("SELECT active_orders FROM riders WHERE id = %s", (rider["id"],)).fetchone()[0]


def expire_offers(db, order):
    db.execute("UPDATE offers SET expires_at = now() - interval '1 second' WHERE order_id = %s", (order["id"],))


def at_once(*calls):
    with ThreadPoolExecutor(len(calls)) as threads:
        return [future.result() for future in [threads.submit(call) for call in calls]]


# ---------- choosing a rider ----------

def test_full_flow(world, db):
    rider = world.riders()[0]
    order = world.ready_order()
    dispatch.run_due_jobs()  # READY put the order in the queue
    offers = world.offers(rider)
    assert [set(offer) for offer in offers] == [{"offer_id", "order_id"}]
    assert offers[0]["order_id"] == order["id"]
    assert world.accept(rider, offers[0]["offer_id"]).status_code == 200
    assert world.offers(rider) == []
    assert load(db, rider) == 1
    assert world.set_status(order, "PICKED_UP", rider).status_code == 200
    assert world.set_status(order, "DELIVERED", rider).json()["status"] == "DELIVERED"
    assert load(db, rider) == 0


def test_nearest_rider_first_then_the_next_after_timeout(world, db):
    near, far = world.riders(2)
    world.move_rider(near, 0.005)
    world.move_rider(far, 0.02)
    order = world.ready_order()
    dispatch.process_order(order["id"])
    first = world.offers(near)
    assert len(first) == 1 and world.offers(far) == []

    expire_offers(db, order)
    assert world.offers(near) == []
    dispatch.process_order(order["id"])
    assert world.offers(near) == [] and len(world.offers(far)) == 1
    assert world.accept(near, first[0]["offer_id"]).status_code == 409


def test_out_of_radius_and_silent_riders_get_nothing(world, db):
    away, silent = world.riders(2)
    world.move_rider(away, 0.1)  # about 11 km
    redis_client.zadd(RIDER_LAST_SEEN_KEY, {silent["id"]: time.time() - 61})
    order = world.ready_order()
    assert dispatch.process_order(order["id"]) == dispatch.settings.dispatch_retry_seconds
    assert world.offers(away) == world.offers(silent) == []

    world.move_rider(silent)  # one ping and the rider is online again
    dispatch.process_order(order["id"])
    assert len(world.offers(silent)) == 1


def test_offer_lasts_thirty_seconds(world, db):
    world.riders()
    order = world.ready_order()
    dispatch.process_order(order["id"])
    seconds = db.execute(
        "SELECT extract(epoch FROM expires_at - created_at)::float FROM offers WHERE order_id = %s",
        (order["id"],),
    ).fetchone()[0]
    assert seconds == pytest.approx(30, abs=0.5)


def test_rush_is_spread_over_riders(world):
    near, far = world.riders(2, capacity=1)
    world.move_rider(near, 0.001)
    world.move_rider(far, 0.01)
    for order in (world.ready_order(), world.ready_order()):
        dispatch.process_order(order["id"])
    assert len(world.offers(near)) == len(world.offers(far)) == 1


def test_full_rider_gives_up_other_offers_quickly(world):
    near = world.riders(1, capacity=1)[0]
    first, second = world.ready_order(), world.ready_order()
    dispatch.run_due_jobs()
    offers = {offer["order_id"]: offer["offer_id"] for offer in world.offers(near)}
    assert set(offers) == {first["id"], second["id"]}
    late = world.riders(1)[0]  # comes online after both offers went out
    assert world.accept(near, offers[first["id"]]).status_code == 200
    dispatch.run_due_jobs()  # no waiting for the 30 seconds
    assert [offer["order_id"] for offer in world.offers(late)] == [second["id"]]


# ---------- races ----------

def test_accepting_twice_at_once_assigns_once(world, db):
    rider = world.riders()[0]
    order = world.ready_order()
    dispatch.process_order(order["id"])
    offer_id = world.offers(rider)[0]["offer_id"]
    responses = at_once(*[lambda: world.accept(rider, offer_id)] * 10)
    assert sorted(r.status_code for r in responses) == [200] + [409] * 9
    assert load(db, rider) == 1


def test_capacity_holds_when_accepting_many_at_once(world, db):
    rider = world.riders(capacity=2)[0]
    for order in [world.ready_order() for _ in range(5)]:
        dispatch.process_order(order["id"])
    offers = world.offers(rider)
    assert len(offers) == 5
    responses = at_once(*[lambda o=o: world.accept(rider, o["offer_id"]) for o in offers])
    assert sorted(r.status_code for r in responses) == [200, 200, 409, 409, 409]
    assert load(db, rider) == 2
    count = db.execute("SELECT count(*) FROM orders WHERE rider_id = %s", (rider["id"],)).fetchone()
    assert count == (2,)


def test_accept_against_timeout_has_one_winner(new_world, db):
    """The late rider and the timeout job run together, many times."""
    for round_number in range(12):
        world = new_world()
        riders = world.riders(2)
        order = world.ready_order()
        dispatch.process_order(order["id"])
        first = next(rider for rider in riders if world.offers(rider))
        offer_id = world.offers(first)[0]["offer_id"]
        # The offer runs out at slightly different moments in each round.
        seconds = 0.005 * round_number
        db.execute(
            "UPDATE offers SET expires_at = clock_timestamp() + make_interval(secs => %s)"
            " WHERE id = %s", (seconds, offer_id),
        )
        accepted, *_ = at_once(
            lambda: world.accept(first, offer_id),
            *[lambda: (time.sleep(seconds), dispatch.process_order(order["id"]))] * 3,
        )
        pending = db.execute(
            "SELECT count(*) FROM offers WHERE order_id = %s AND status = 'pending'", (order["id"],)
        ).fetchone()[0]
        if accepted.status_code == 200:
            assert assigned_rider(db, order) == first["id"] and pending == 0
        else:
            assert accepted.status_code == 409
            assert assigned_rider(db, order) is None and pending == 1


def test_same_job_ten_times_at_once_makes_one_offer(world, db):
    world.riders(5)
    order = world.ready_order()
    at_once(*[lambda: dispatch.process_order(order["id"])] * 10)
    count = db.execute("SELECT count(*) FROM offers WHERE order_id = %s", (order["id"],)).fetchone()
    assert count == (1,)


def test_cancel_against_accept(new_world, db):
    row = db.execute("INSERT INTO users (role, name) VALUES ('admin', 'Ops') RETURNING id").fetchone()
    admin = {"token": create_token(row[0], "admin")}
    for _ in range(12):
        world = new_world()
        rider = world.riders()[0]
        order = world.ready_order()
        dispatch.process_order(order["id"])
        offer_id = world.offers(rider)[0]["offer_id"]
        accepted, cancelled = at_once(
            lambda: world.accept(rider, offer_id),
            lambda: world.set_status(order, "CANCELLED", admin),
        )
        assert cancelled.status_code == 200 and accepted.status_code in (200, 409)
        assert load(db, rider) == 0  # accepted first or not, the slot is free again


def test_database_refuses_a_second_pending_offer(world, db):
    first, second = world.riders(2)
    order = world.ready_order()
    insert = "INSERT INTO offers (order_id, rider_id, expires_at) VALUES (%s, %s, now())"
    db.execute(insert, (order["id"], first["id"]))
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.execute(insert, (order["id"], second["id"]))


# ---------- access, recovery ----------

def test_riders_only_act_for_themselves(client, world):
    mine, other = world.riders(2)
    order = world.ready_order()
    dispatch.process_order(order["id"])
    owner = mine if world.offers(mine) else other
    thief = other if owner is mine else mine
    offer_id = world.offers(owner)[0]["offer_id"]
    assert world.accept(thief, offer_id).status_code == 404
    url = f"/api/riders/{owner['id']}"
    assert client.get(f"{url}/offers", headers=auth(thief)).status_code == 403
    assert client.post(f"{url}/offers/{offer_id}/accept", headers=auth(thief)).status_code == 403
    location = {"lat": 0, "lng": 0}
    assert client.post(f"{url}/location", json=location, headers=auth(thief)).status_code == 403
    assert client.post(f"{url}/location", json={"lat": 99, "lng": 0}, headers=auth(owner)).status_code == 422


def test_sweeper_recovers_a_lost_job(world):
    rider = world.riders()[0]
    order = world.ready_order()
    redis_client.delete(DISPATCH_QUEUE_KEY)  # as if Redis lost everything
    dispatch.sweep()
    dispatch.run_due_jobs()
    assert order["id"] in [offer["order_id"] for offer in world.offers(rider)]


def test_one_failing_job_does_not_stop_the_others(world):
    rider = world.riders()[0]
    redis_client.zadd(DISPATCH_QUEUE_KEY, {"not-an-order-id": 1})
    order = world.ready_order()
    dispatch.run_due_jobs()
    assert order["id"] in [offer["order_id"] for offer in world.offers(rider)]
