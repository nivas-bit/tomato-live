"""The payment provider calls this webhook when a payment succeeds."""
import hashlib
import hmac
import time
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, ValidationError

from app.config import settings
from app.db import pool
from app.errors import AppError
from app.redis_client import notify

router = APIRouter(prefix="/api/payments", tags=["payments"])

MAX_AGE_SECONDS = 300


class PaymentData(BaseModel):
    order_id: UUID
    amount: Decimal = Field(ge=0, max_digits=12, decimal_places=2)


class PaymentEvent(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    type: str = Field(max_length=100)
    data: dict


def verify_signature(raw_body: bytes, header: str | None) -> None:
    """Header format: t=<unix seconds>,v1=<hex HMAC of "<t>.<raw body>">"""
    try:
        parts = dict(part.strip().split("=", 1) for part in (header or "").split(","))
        timestamp, received = parts["t"], parts["v1"]
        age = abs(time.time() - int(timestamp))
    except (ValueError, KeyError):
        raise AppError(401, "invalid_signature", "Missing or malformed X-Signature header")

    signed = timestamp.encode() + b"." + raw_body
    expected = hmac.new(settings.webhook_secret.encode(), signed, hashlib.sha256).hexdigest()
    # compare_digest takes the same time wherever the first difference is,
    # so an attacker cannot guess the signature one character at a time.
    if not hmac.compare_digest(expected.encode(), received.encode()):
        raise AppError(401, "invalid_signature", "Signature does not match")
    if age > MAX_AGE_SECONDS:
        raise AppError(401, "stale_signature", "Signature timestamp is too old")


async def read_raw_body(request: Request) -> bytes:
    return await request.body()


WEBHOOK_EXAMPLE = {
    "id": "evt_1",
    "type": "payment.succeeded",
    "data": {"order_id": "00000000-0000-0000-0000-000000000000", "amount": 299},
}


@router.post(
    "/webhook",
    openapi_extra={"requestBody": {"required": True, "content": {
        "application/json": {"schema": {"type": "object"}, "example": WEBHOOK_EXAMPLE}
    }}},
)
def payment_webhook(
    raw_body: Annotated[bytes, Depends(read_raw_body)],
    x_signature: Annotated[str | None, Header()] = None,
):
    # Check the exact bytes we received, before trusting anything in them.
    verify_signature(raw_body, x_signature)
    try:
        event = PaymentEvent.model_validate_json(raw_body)
        if event.type != "payment.succeeded":
            return {"status": "ignored"}
        payment = PaymentData.model_validate(event.data)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors())

    # One transaction: if any check fails, the event id is not kept either,
    # so the provider may send a corrected event again.
    with pool.connection() as conn:
        order = conn.execute(
            "SELECT status, payment_status, total FROM orders WHERE id = %s FOR UPDATE",
            (payment.order_id,),
        ).fetchone()
        if order is None:
            raise AppError(404, "not_found", "Order not found")
        is_new = conn.execute(
            "INSERT INTO payment_events (id, type, order_id, amount) VALUES (%s, %s, %s, %s)"
            " ON CONFLICT (id) DO NOTHING",
            (event.id, event.type, payment.order_id, payment.amount),
        ).rowcount
        if not is_new:
            return {"status": "duplicate"}  # 200, so the provider stops retrying
        if payment.amount != order["total"]:
            raise AppError(400, "amount_mismatch", "Amount does not equal the order total")
        if order["payment_status"] != "pending":
            return {"status": "already_paid"}

        # Money that arrives for a cancelled order has to go back.
        new_status = "refund_due" if order["status"] == "CANCELLED" else "paid"
        conn.execute(
            "UPDATE orders SET payment_status = %s, paid_at = now() WHERE id = %s",
            (new_status, payment.order_id),
        )
    notify(f"order:{payment.order_id}")
    return {"status": "processed"}
