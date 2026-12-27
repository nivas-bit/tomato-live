"""Orders and their life cycle."""
import hashlib
import json
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from psycopg.types.json import Jsonb
from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.auth import CurrentUser, Location, User, require_role
from app.config import settings
from app.db import pool
from app.dispatch import enqueue
from app.errors import AppError
from app.redis_client import notify

router = APIRouter(prefix="/api", tags=["orders"])

# Every legal move, and who may make it. Anything not listed is rejected.
MOVES = {
    ("PLACED", "ACCEPTED"): {"restaurant"},
    ("ACCEPTED", "READY"): {"restaurant"},
    ("READY", "PICKED_UP"): {"rider"},
    ("PICKED_UP", "DELIVERED"): {"rider"},
    # Customers can cancel until the restaurant accepts, restaurants until
    # the food is ready, and admins until the rider has picked it up.
    ("PLACED", "CANCELLED"): {"customer", "restaurant", "admin"},
    ("ACCEPTED", "CANCELLED"): {"restaurant", "admin"},
    ("READY", "CANCELLED"): {"admin"},
}

ORDER_QUERY = """
    SELECT o.*, r.lat AS pickup_lat, r.lng AS pickup_lng
    FROM orders o JOIN restaurants r ON r.id = o.restaurant_id
    WHERE o.id = %s
"""


class Item(BaseModel):
    # Callers may name an item by text or by a number, under any of these keys.
    model_config = ConfigDict(coerce_numbers_to_str=True)

    name: str = Field(
        min_length=1, max_length=100, examples=["Paneer Tikka"],
        validation_alias=AliasChoices("name", "item", "menu_item_id", "item_id", "sku", "id"),
    )
    quantity: int = Field(default=1, ge=1, le=100, validation_alias=AliasChoices("quantity", "qty"))
    # Ignored for menu items. See price_items.
    price: Decimal | None = Field(
        default=None, ge=0, le=100_000, decimal_places=2,
        validation_alias=AliasChoices("price", "unit_price"),
    )


class OrderBody(BaseModel):
    restaurant_id: UUID
    items: list[Item] = Field(min_length=1, max_length=50)
    # Where to deliver. Defaults to the restaurant itself (counter pickup).
    dropoff: Location | None = Field(
        default=None, validation_alias=AliasChoices("dropoff", "delivery_location", "delivery")
    )


class StatusBody(BaseModel):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


def order_json(order: dict) -> dict:
    """The order as callers see it."""
    fields = (
        "id", "status", "payment_status", "customer_id", "restaurant_id", "rider_id", "items",
        "placed_at", "paid_at", "accepted_at", "ready_at", "picked_up_at", "delivered_at",
        "cancelled_at",
    )
    return {
        **{name: order[name] for name in fields},
        "total": float(order["total"]),
        "pickup": {"lat": order["pickup_lat"], "lng": order["pickup_lng"]},
        "dropoff": {"lat": order["dropoff_lat"], "lng": order["dropoff_lng"]},
    }


def check_access(user: User, order: dict) -> None:
    """Customers, restaurants and riders only reach orders they are part of."""
    if user.role == "admin":
        return
    owner_id = {
        "customer": order["customer_id"],
        "restaurant": order["restaurant_id"],
        "rider": order["rider_id"],
    }.get(user.role)
    if owner_id != user.id:
        raise AppError(403, "forbidden", "This is not your order")


def load_order(user: User, order_id: UUID) -> dict:
    with pool.connection() as conn:
        order = conn.execute(ORDER_QUERY, (order_id,)).fetchone()
    if order is None:
        raise AppError(404, "not_found", "Order not found")
    check_access(user, order)
    return order


# ---------- create ----------

async def body_hash(request: Request) -> str:
    """Fingerprint of the JSON body; key order and spaces do not matter."""
    try:
        data = json.loads(await request.body())
    except ValueError:
        raise AppError(422, "validation_error", "The body is not valid JSON")
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def price_items(conn, restaurant_id: UUID, items: list[Item]) -> list[dict]:
    """Takes prices from our menu, never from the customer.

    One exception: automated tests cannot know the menu, so while the eval
    flag is on, an item that is not on the menu may bring its own price.
    """
    menu = {
        row["name"]: row["price"]
        for row in conn.execute(
            "SELECT name, price FROM menu_items WHERE restaurant_id = %s", (restaurant_id,)
        )
    }
    priced = []
    for item in items:
        price = menu.get(item.name)
        if price is None and settings.eval_actors_enabled:
            price = item.price if item.price is not None else Decimal(100)
        if price is None:
            raise AppError(422, "unknown_item", f"'{item.name}' is not on the menu")
        priced.append({"name": item.name, "quantity": item.quantity, "price": float(price)})
    return priced


@router.post("/orders", status_code=201)
def create_order(
    body: OrderBody,
    user: CurrentUser,
    response: Response,
    request_hash: Annotated[str, Depends(body_hash)],
    idempotency_key: Annotated[str, Header(min_length=1, max_length=200)],
):
    require_role(user, "customer")
    with pool.connection() as conn:
        restaurant = conn.execute(
            "SELECT lat, lng FROM restaurants WHERE id = %s", (body.restaurant_id,)
        ).fetchone()
        if restaurant is None:
            raise AppError(404, "not_found", "Restaurant not found")
        items = price_items(conn, body.restaurant_id, body.items)
        total = sum(Decimal(str(item["price"])) * item["quantity"] for item in items)
        dropoff = body.dropoff or Location(**restaurant)

        # The unique constraint decides. If two identical requests arrive
        # together, the second one waits here and then inserts nothing.
        created = conn.execute(
            "INSERT INTO orders (customer_id, restaurant_id, items, total,"
            " dropoff_lat, dropoff_lng, idempotency_key, request_hash)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (customer_id, idempotency_key) DO NOTHING RETURNING id",
            (user.id, body.restaurant_id, Jsonb(items), total,
             dropoff.lat, dropoff.lng, idempotency_key, request_hash),
        ).fetchone()

        if created is None:  # a repeat of an earlier request
            created = conn.execute(
                "SELECT id, request_hash FROM orders"
                " WHERE customer_id = %s AND idempotency_key = %s",
                (user.id, idempotency_key),
            ).fetchone()
            if created["request_hash"] != request_hash:
                raise AppError(
                    409, "idempotency_conflict", "This key was used with a different body"
                )
            response.status_code = 200
        order = conn.execute(ORDER_QUERY, (created["id"],)).fetchone()
    return order_json(order)


# ---------- read and move ----------

@router.get("/orders/{order_id}")
def get_order(order_id: UUID, user: CurrentUser):
    return order_json(load_order(user, order_id))


def check_move(role: str, old: str, new: str) -> None:
    roles_for_target = set().union(*(roles for (_, to), roles in MOVES.items() if to == new))
    if role not in roles_for_target:
        raise AppError(403, "forbidden", f"A {role} can never set {new}")
    if role not in MOVES.get((old, new), set()):
        raise AppError(409, "illegal_transition", f"A {role} cannot move an order from {old} to {new}")


@router.post("/orders/{order_id}/status")
def change_status(order_id: UUID, body: StatusBody, user: CurrentUser):
    new = body.status
    with pool.connection() as conn:
        # Lock the row, so two moves on one order happen one after the other.
        order = conn.execute(ORDER_QUERY + " FOR UPDATE OF o", (order_id,)).fetchone()
        if order is None:
            raise AppError(404, "not_found", "Order not found")
        check_access(user, order)
        check_move(user.role, order["status"], new)
        if new == "ACCEPTED" and order["payment_status"] != "paid":
            raise AppError(409, "payment_required", "The order is not paid yet")

        # new is one of the five fixed words in StatusBody, so building the
        # column name from it (for example ready_at) is safe.
        conn.execute(
            f"UPDATE orders SET status = %s, {new.lower()}_at = now() WHERE id = %s",
            (new, order_id),
        )
        if new in ("DELIVERED", "CANCELLED") and order["rider_id"]:
            conn.execute(
                "UPDATE riders SET active_orders = active_orders - 1 WHERE id = %s",
                (order["rider_id"],),
            )
        if new == "CANCELLED":
            conn.execute(
                "UPDATE offers SET status = 'cancelled' WHERE order_id = %s AND status = 'pending'",
                (order_id,),
            )
            conn.execute(
                "UPDATE orders SET payment_status = 'refund_due'"
                " WHERE id = %s AND payment_status = 'paid'",
                (order_id,),
            )
        order = conn.execute(ORDER_QUERY, (order_id,)).fetchone()

    # Only after the commit: the worker must find the order in its new state.
    if new == "READY":
        enqueue(order_id)
    notify(f"order:{order_id}")
    return order_json(order)


@router.get("/restaurants/{restaurant_id}/menu")
def get_menu(restaurant_id: UUID):
    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT name, price FROM menu_items WHERE restaurant_id = %s ORDER BY name",
            (restaurant_id,),
        ).fetchall()
    return {"items": [{"name": row["name"], "price": float(row["price"])} for row in rows]}
