# Architecture

One Docker image runs two processes: the web server and the dispatch worker.
PostgreSQL holds the truth. Redis holds what is fast-changing and replaceable.

```mermaid
flowchart LR
    C[Customer] & R[Restaurant] & D[Rider] & P[Payment provider] --> W[Web server<br/>FastAPI]
    W <--> PG[(PostgreSQL<br/>users, orders, offers, payments)]
    W -- rider pings --> G[(Redis<br/>GEO + last seen)]
    W -- order is READY --> Q[(Redis<br/>job queue)]
    Q --> K[Worker<br/>dispatch + sweeper]
    K --> G
    K <--> PG
    W -- something changed --> S[(Redis<br/>pub/sub)]
    S --> W
    W -- SSE --> C
    W -- question + tool --> L[Claude API]
```

## Modules

| File | Job |
|---|---|
| `auth.py` | Accounts, passwords (scrypt), JWT, roles |
| `orders.py` | Create orders, idempotency, state machine |
| `payments.py` | Signed webhook |
| `riders.py` | Location pings, offers, accept |
| `dispatch.py` | Queue, rider choice, offers, accept transaction, sweeper |
| `worker.py` | The loop that runs dispatch |
| `tracking.py` | Distance, ETA, SSE |
| `support.py` | LLM answers, delay reasons, ops report |
| `eval.py` | Test actors, only when enabled |

## Order states

```mermaid
stateDiagram-v2
    [*] --> PLACED
    PLACED --> ACCEPTED: restaurant, only when paid
    ACCEPTED --> READY: restaurant
    READY --> PICKED_UP: assigned rider
    PICKED_UP --> DELIVERED: assigned rider
    PLACED --> CANCELLED: customer, restaurant, admin
    ACCEPTED --> CANCELLED: restaurant, admin
    READY --> CANCELLED: admin
```

A role that can never make a move gets 403. A move that is wrong for the
current state gets 409. Cancelling a paid order sets `payment_status` to
`refund_due`; sending the money back is outside this project.

## Data model

| Table | Holds | Important rule |
|---|---|---|
| `users` | everyone who can log in | unique email |
| `restaurants`, `menu_items` | place, prices | prices come from here, not from the customer |
| `riders` | capacity, active orders | CHECK: 0 <= active <= capacity |
| `orders` | state, total, one time per step | UNIQUE (customer, idempotency key) |
| `offers` | who was asked, until when | partial unique indexes: one pending and one accepted per order |
| `payment_events` | processed webhook ids | primary key blocks replays |

## How dispatch works

1. READY puts the order id in a Redis sorted set, scored by due time.
2. The worker takes due orders and calls `process_order`. It locks the order row,
   reads the real state, and does the one thing needed: nothing, wait, expire
   the old offer, or make a new one. Then it queues the next look: in 30 s when
   an offer is out, in 5 s when no rider was free.
3. It chooses among online riders with free capacity within 5 km: first those
   asked least often for this order, then those whose open offers do not
   already fill them, then the nearest.
4. The rider accepts. One transaction, three conditional updates: order has no
   rider, offer still open, rider below capacity. If any changes 0 rows,
   everything rolls back and the rider gets 409.

**Why no order gets two riders.** Every flow locks the order row first, so
accept, timeout and cancel on one order happen one after the other. The unique
indexes and the CHECK would refuse a wrong write even if the code had a bug.

**Why jobs can run twice.** A job only says "look at this order". The decision
comes from the locked row, so a second run finds nothing to do.

**What if a job is lost?** Every 10 s the sweeper queues all READY orders
without a rider that are not in the queue. Redis can be wiped and dispatch
still recovers. Riders reappear with their next ping.

## Trade-offs

| Choice | Gain | Cost |
|---|---|---|
| Plain SQL, no ORM | locks and conditions are visible | SQL is written by hand |
| Sorted set as the queue | delays and retries in one structure | the worker checks 5 times per second |
| Web and worker in one container | one cheap deployment | they scale together |
| Pings only in Redis | no database load | no route history |
| Trackers re-read the order after a signal | never shows wrong or old state | one small query per change per viewer |
| Items stored as JSON in the order | one row, prices frozen at purchase | harder to report on single dishes |
| JWT without a session table | no lookup per request | a token works until it expires (24 h) |
| Delay reasons by fixed rules | predictable, free, testable | limits are guesses until tuned |
| Straight-line ETA at 20 km/h | no map service needed | ignores roads and traffic |

## Known limits

- An assigned rider who goes offline keeps the order. Ops sees it in the delay
  report; there is no automatic reassignment.
- Dispatch stops offering an order after 30 minutes without a rider. It stays
  READY and is reported as `NO_RIDER_AVAILABLE`.
- Menus are fixed at sign-up; there is no menu editor.
- While `EVAL_ACTORS_ENABLED` is true, anyone can create test accounts, and
  orders may contain items with their own price. Turn it off in production.
- Rate limits are per account, so they do not stop floods without a login.
