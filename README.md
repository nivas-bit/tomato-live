# Tomato Live

Backend for food order dispatch and live tracking.
FastAPI, PostgreSQL and Redis. Design and trade-offs: [ARCHITECTURE.md](ARCHITECTURE.md).

- Live app: https://tomato-live-vrzt.onrender.com
- API docs: https://tomato-live-vrzt.onrender.com/docs
- Health: https://tomato-live-vrzt.onrender.com/health

## Run it locally (Docker)

1. Copy `.env.example` to `.env` and fill in `JWT_SECRET`, `WEBHOOK_SECRET` and `DEMO_PASSWORD`.
2. `docker compose up --build`
3. Open http://localhost:8000/docs

## Test logins

When `DEMO_PASSWORD` is set, these accounts exist and all use that password:

| Role | Email |
|---|---|
| Customer | `customer@tomato.test` |
| Restaurant | `restaurant@tomato.test` |
| Rider | `rider@tomato.test` |
| Admin | `admin@tomato.test` |

`POST /api/auth/login` returns a token. In `/docs`, press **Authorize** and paste it.
The password for the live app is not in this repository; it is given with the submission.

Automated tests can create their own users with `POST /api/eval/actors`.

## Try the whole flow

1. **Customer:** `POST /api/orders` with an `Idempotency-Key` header:
   ```json
   {"restaurant_id": "<id>", "items": [{"name": "Paneer Tikka", "quantity": 2}],
    "dropoff": {"lat": 12.98, "lng": 77.60}}
   ```
   The restaurant id is in its login response. Its menu: `GET /api/restaurants/{id}/menu`.
2. **Payment provider:** signed `POST /api/payments/webhook`.
3. **Restaurant:** `POST /api/orders/{id}/status` with `ACCEPTED`, then `READY`.
4. **Rider:** `POST /api/riders/{id}/location`, then `GET .../offers` and accept.
5. **Customer:** `GET /api/orders/{id}/track` streams every change.
6. **Rider:** status `PICKED_UP`, then `DELIVERED`.

`scripts/simulate.py` plays all of these steps for many users at once.

## Tests

```
docker compose up -d db redis
python -m venv .venv
.venv\Scripts\activate          (Linux/Mac: source .venv/bin/activate)
pip install -r requirements-dev.txt
pytest
```

Tests use their own database (`tomato_test`) and Redis database 1, and empty
both. Without Docker, set `TEST_DATABASE_URL` and `TEST_REDIS_URL`.

## Load simulation

With the app running and `WEBHOOK_SECRET` set in the terminal:

```
python scripts/simulate.py --url http://localhost:8000
python scripts/simulate.py --url http://localhost:8000 --orders 300 --seconds 120
```

100 riders move, ping every 5 seconds and send every accept twice at the same
moment. Results on a laptop, with web server, worker and databases together:

| | 200 orders in 30 s | 300 orders in 2 minutes |
|---|---|---|
| Delivered | 200 | 300 |
| **Double assignments** | **0** | **0** |
| Ready to rider assigned, median | 0.8 s | 0.9 s |
| Ready to rider assigned, slowest | 1.4 s | 3.4 s |
| Server or network errors | 0 | 0 |

The live app on Render's free instance also delivered all 300 orders with 0
double assignments and 0 errors, but slowly: riders were assigned after a
median of 40 s. With 20 riders and 40 orders in 40 s the median was 1.0 s.

## Deploy (Render)

1. Push this repository to GitHub.
2. In Render choose **New > Blueprint** and select the repository.
3. Enter `WEBHOOK_SECRET` and `ANTHROPIC_API_KEY` when asked. Without an LLM
   key, type `none`: support then answers from the database.
4. Open `https://<your-app>.onrender.com/health`. All checks should say `ok`.
5. Find `DEMO_PASSWORD` under the service's **Environment** tab.

Migrations run every time the container starts. A free Render web service
sleeps after 15 idle minutes and takes about a minute to wake.

## Feature status

| Feature | Status |
|---|---|
| Auth, roles, own data only, one error format | Done |
| Orders, idempotency, state machine | Done |
| Signed payment webhook, replay and amount checks | Done |
| Locations in Redis, offline after 60 s | Done |
| Dispatch: offers, 30 s timeout, retry, sweeper | Done |
| No double assignment, enforced in the database | Done, with race tests |
| Live tracking (SSE) with ETA | Done |
| Support answers and delay reasons | Done; the LLM path is tested with a fake model |
| Simulator | Done |
| Rate limiting (600 requests per minute per user) | Done |
| Live deployment | Done, on Render |

## AI usage log

| What | Tool | How it was used |
|---|---|---|
| Specification: endpoints, rules, build order | Me | Given to the AI as the brief |
| Application code, tests, simulator, deploy files, docs | AI coding assistant | Written from my specification |
| Dispatch tuning | AI coding assistant | The first simulation was slow (median 23 s to find a rider) because all orders went to the nearest rider. Open offers now count when choosing. |
| Support answers at runtime | Claude API | Answers customers using one tool that reads their order |
