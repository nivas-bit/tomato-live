"""Customer support answers, and the delay report for ops."""
import json
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import UUID

import anthropic
from fastapi import APIRouter
from pydantic import AliasChoices, BaseModel, Field

from app.auth import CurrentUser, User, require_role
from app.config import settings
from app.db import pool
from app.errors import AppError
from app.orders import load_order
from app.redis_client import check_rate_limit
from app.tracking import snapshot

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/support", tags=["support"])


# ---------- why is it late? ----------

# reason -> (how long this step may take, what the customer is told)
DELAY_REASONS = {
    "PAYMENT_PENDING": (5, "we have not received your payment yet"),
    "RESTAURANT_NOT_ACCEPTED": (5, "the restaurant has not accepted the order yet"),
    "KITCHEN_SLOW": (20, "the restaurant is taking longer than usual to prepare it"),
    "NO_RIDER_AVAILABLE": (3, "we are still looking for a rider nearby"),
    "RIDER_SLOW_TO_PICK_UP": (10, "the rider has not picked it up yet"),
    "DELIVERY_SLOW": (30, "the rider is taking longer than usual on the way"),
}


def delay_reason(order: dict) -> str | None:
    """Which step is the order stuck in, and has it been there too long?"""
    status = order["status"]
    if status == "PLACED" and order["payment_status"] == "pending":
        reason, since = "PAYMENT_PENDING", order["placed_at"]
    elif status == "PLACED":
        reason, since = "RESTAURANT_NOT_ACCEPTED", order["paid_at"]
    elif status == "ACCEPTED":
        reason, since = "KITCHEN_SLOW", order["accepted_at"]
    elif status == "READY" and order["rider_id"] is None:
        reason, since = "NO_RIDER_AVAILABLE", order["ready_at"]
    elif status == "READY":
        reason, since = "RIDER_SLOW_TO_PICK_UP", order["ready_at"]
    elif status == "PICKED_UP":
        reason, since = "DELIVERY_SLOW", order["picked_up_at"]
    else:
        return None  # delivered or cancelled
    allowed = timedelta(minutes=DELAY_REASONS[reason][0])
    return reason if datetime.now(timezone.utc) - since > allowed else None


# ---------- facts from the database ----------

def order_facts(order: dict) -> dict:
    """Everything the assistant is allowed to know about one order."""
    live = snapshot(order)
    reason = delay_reason(order)
    return {
        "order_id": str(order["id"]),
        "status": order["status"],
        "payment_status": order["payment_status"],
        "items": [f"{item['quantity']} x {item['name']}" for item in order["items"]],
        "placed_at": order["placed_at"].isoformat(timespec="minutes"),
        "rider_assigned": order["rider_id"] is not None,
        "rider_online": bool(live["rider_location"] and live["rider_location"]["online"]),
        "eta_minutes": None if live["eta_seconds"] is None else round(live["eta_seconds"] / 60),
        "is_late": reason is not None,
        "delay_reason": reason,
        "delay_explanation": DELAY_REASONS[reason][1] if reason else None,
    }


def latest_order_id(user: User) -> UUID:
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT id FROM orders WHERE customer_id = %s ORDER BY placed_at DESC LIMIT 1",
            (user.id,),
        ).fetchone()
    if row is None:
        raise AppError(404, "not_found", "You have no orders yet")
    return row["id"]


STATUS_TEXT = {
    "PLACED": "has been placed and is waiting for the restaurant",
    "ACCEPTED": "is being prepared by the restaurant",
    "READY": "is ready and waiting to be picked up",
    "PICKED_UP": "is on its way to you",
    "DELIVERED": "has been delivered",
    "CANCELLED": "was cancelled",
}


def plain_answer(facts: dict) -> str:
    """The answer when there is no LLM: built only from the facts."""
    answer = f"Your order {STATUS_TEXT[facts['status']]}."
    if facts["eta_minutes"] is not None:
        answer += f" Estimated arrival: about {max(1, facts['eta_minutes'])} min."
    if facts["is_late"]:
        answer += f" It is running late because {facts['delay_explanation']}. Sorry about that."
    return answer


# ---------- the LLM ----------

SYSTEM_PROMPT = """You are the support assistant of Tomato Live, a food delivery app.
Answer questions about the customer's order, such as "where is my order?" and "why is it late?".
Always call get_order first, and use only the facts it returns. Never guess a time, place or reason.
If the facts do not answer the question, say so. You cannot cancel, change or refund orders.
Reply in one to three short, friendly sentences of plain text, without internal codes or ids."""

TOOLS = [{
    "name": "get_order",
    "description": "Current status, rider, ETA and delay reason of the order the customer asks about.",
    # No parameters: the server decides which order, so the model cannot be
    # talked into looking up somebody else's.
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
}]

MAX_LLM_TURNS = 4


def llm_answer(question: str, user: User, order_id: UUID) -> str:
    """Ask the model, run the tool when it wants facts, repeat until it answers."""
    client = anthropic.Anthropic(
        api_key=settings.anthropic_api_key, timeout=10, max_retries=0  # fail fast
    )
    messages = [{"role": "user", "content": question}]
    used_tool = False
    for _ in range(MAX_LLM_TURNS):
        reply = client.messages.create(
            model=settings.support_model,
            max_tokens=4000,
            output_config={"effort": "low"},  # short answers, quick replies
            system=SYSTEM_PROMPT,
            tools=TOOLS,
            messages=messages,
        )
        if reply.stop_reason == "tool_use":
            messages.append({"role": "assistant", "content": reply.content})
            results = []
            for block in reply.content:
                if block.type == "tool_use":
                    # load_order checks again that the order is this customer's.
                    facts = order_facts(load_order(user, order_id))
                    results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": json.dumps(facts),
                    })
            messages.append({"role": "user", "content": results})
            used_tool = True
            continue
        text = "".join(block.text for block in reply.content if block.type == "text").strip()
        if reply.stop_reason != "end_turn" or not text or not used_tool:
            # Refused, cut off, or answered without looking at the order.
            raise RuntimeError(f"No usable answer (stop_reason={reply.stop_reason})")
        return text
    raise RuntimeError("The model kept calling tools")


# ---------- endpoints ----------

class AskBody(BaseModel):
    question: str = Field(
        min_length=1, max_length=1000, examples=["Where is my order?"],
        validation_alias=AliasChoices("question", "message", "query"),
    )
    order_id: UUID | None = None  # defaults to the customer's latest order


@router.post("/ask")
def ask(body: AskBody, user: CurrentUser):
    require_role(user, "customer")
    check_rate_limit(f"support:{user.id}", 20)  # each question may cost money
    order_id = body.order_id or latest_order_id(user)
    facts = order_facts(load_order(user, order_id))

    answer, source = plain_answer(facts), "database"
    if settings.anthropic_api_key:
        try:
            answer, source = llm_answer(body.question, user, order_id), "llm"
        except (anthropic.AnthropicError, RuntimeError) as exc:
            log.warning("LLM failed, using the plain answer: %s", exc)
    return {
        "answer": answer,
        "source": source,
        "order_id": order_id,
        "status": facts["status"],
        "delay_reason": facts["delay_reason"],
    }


@router.get("/delays")
def delay_report(user: CurrentUser):
    """For ops: unfinished orders that are late right now, with the reason."""
    require_role(user, "admin")
    with pool.connection() as conn:
        orders = conn.execute(
            "SELECT * FROM orders WHERE status NOT IN ('DELIVERED', 'CANCELLED')"
            " ORDER BY placed_at DESC LIMIT 1000"
        ).fetchall()
    late = [
        {"order_id": order["id"], "status": order["status"], "reason": reason}
        for order in orders
        if (reason := delay_reason(order))
    ]
    return {"counts": Counter(row["reason"] for row in late), "orders": late}
