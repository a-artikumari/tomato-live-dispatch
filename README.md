# Tomato Live

[Live demo](https://tomato-live-dispatch-2n2q.onrender.com/) · [API reference](https://tomato-live-dispatch-2n2q.onrender.com/docs) · [Health](https://tomato-live-dispatch-2n2q.onrender.com/health) · [Metrics](https://tomato-live-dispatch-2n2q.onrender.com/metrics)

Allow the free instance time to wake up. Click **Run live demo** and watch the order advance from payment through delivery. Try a Hindi or English support prompt after assignment. The dashboard reports real service activity including demos. The rider diagram uses relative coordinates.


**Queue-driven food-delivery dispatch with real-time rider tracking.** Backend-first FastAPI service for the Tomato round-2 problem.

The API is exposed at `/docs` (Swagger UI), `/openapi.json`, and `/health`. The root page is an optional live tracking console that accepts a real customer JWT and order ID. **Run live demo** creates a new paid test order and drives a simulated rider via the real API. The dashboard subscribes to its SSE feed. Try asking about the order during the 40-second trip.

## Reviewer quick start

1. Open the [deployed dashboard](https://tomato-live-dispatch-2n2q.onrender.com/) and click **Run live demo**. This requires no shared login. Synthetic coordinates keep sample deliveries away from real city orders.
2. During the trip, ask "Where is my order?" or "Why is it late?". The support response uses authenticated status, delay and expired-offer history. The optional model selects tools. Facts come from the database.
3. For the API path use [Swagger](https://tomato-live-dispatch-2n2q.onrender.com/docs) and the evaluator hook below. The demo can sign only its own new synthetic order. Test with synthetic data only.

### Bonus verification

- **Batching**: GET /api/riders/{id}/route with the rider JWT returns outstanding stops and cumulative ETAs. A pickup must precede its own delivery. A shared trip is eligible only when the sum of pickup separation and destination separation fits the current budget.
- **Surge**: pending demand in a 0.05-degree box exceeding both one and the number of free riders within 3 km changes the budget from 2.5 to 4.5 km. The hard pickup radius, expiry and capacity still apply. The audit event dispatch_policy records the decision. These are tunable design choices, not official limits.
- **Rate limits**: per-process token buckets use the authenticated subject or IP. Location allows a burst of 20 and refills at 2/s. Support allows 15 and refills at 1/s. Demo allows 3 and refills every 20 seconds. Excess traffic returns 429 and Retry-After.
- Run city-load tests using a fresh local database. The dedicated surge test creates deterministic scarcity. The 300-order run observed 45 normal batch offers and no surge offers.

## Verified local results

A real HTTP run against Uvicorn on the development computer created 300 orders with 100 moving riders and delivered all 300, including concurrent duplicate accept requests.

| Measure | Observed |
|---|---:|
| Orders assigned / delivered | 300 / 300 |
| Elapsed | 26.28 s |
| Mean READY → assignment | 0.906 s |
| p95 READY → assignment | 2.251 s |
| Maximum observed rider load | 2 |
| Double assignment violations | 0 |
| Capacity violations | 0 |

See `simulation-result.json`. A separate real SSE check received three snapshots, with ETA changing from **358 s to 49 s** after a location ping and finally status DELIVERED. These are local observations, not a hosted performance guarantee. The previous revision passed 13 tests locally. This release adds tests for route optimality, metrics privacy and misleading Hindi support prompts. The Docker build runs pytest in a separate stage before packaging the runtime. Coverage includes recovering a queued order after restart with the same database and handling twelve simultaneous retries of one payment event. Emulator orders are delivered quickly to exercise the entire lifecycle, not to represent real delivery durations.

## Quick start

Python 3.10+ (Python 3.12 recommended). From the repository root:

```bash
python -m venv .venv
# Linux/macOS
source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
```

Copy `.env.example` to `.env`. Set a long randomly generated JWT_SECRET (`python -c "import secrets; print(secrets.token_urlsafe(48))"`), the payment secret and ENABLE_EVAL_HOOKS=true for an isolated evaluation instance. Never commit .env. For the contest deployment, use the exact webhook secret specified in the private contest brief. For local testing, choose any matching random value.

```bash
python run_local.py
```

Visit http://localhost:8000/docs and http://localhost:8000. The process starts a durable background worker on startup; it is **not** a request task or a serverless function. SQLite WAL/RTree ships with standard Python. One persistent service and one shared database file suffice for the evaluation workload.

### Docker

```bash
docker build -t tomato-live .
docker run --rm -p 8000:8000 --env-file .env -v tomato-data:/app/data -e DATABASE_PATH=/app/data/tomato.db tomato-live
```

If a host volume is newly mounted, ensure the non-root app user can write to it. Use a deployment health check at /health.

## Test logins and evaluator actors

Enable ENABLE_EVAL_HOOKS=true for the contest evaluation deployment. The hook is intentionally unauthenticated when enabled to support the evaluator. It is disabled by default and must not be used on a real customer system.

```http
POST /api/eval/actors
Content-Type: application/json

{"riders": 2, "restaurants": 1, "customers": 1, "near": {"lat":29.8543,"lng":77.888}, "rider_capacity":2}
```

The response contains `riders: [{id,token,capacity}]`, `restaurants: [{id,token}]`, and `customers: [{id,token}]`. Use the token corresponding to the correct role as `Authorization: Bearer <token>`. The returned actors are sufficient for every mandatory flow. Pass tokens directly to Swagger's Authorize dialog (without the Bearer prefix).

**Optional local logins:** set DEMO_PASSWORD in .env before startup, then POST /api/auth/login with `{"id":"demo-customer","password":"<your DEMO_PASSWORD>"}`. IDs: demo-customer, demo-restaurant, demo-rider, demo-admin. Rider must ping location. The shared demo password is intended only for isolated local testing; do not enable this on public deployment. Existing demo password is not rotated automatically. Admin access in production should be provisioned separately.

## Contract and lifecycle

All authenticated endpoints accept Bearer JWT. Errors use `{"error":{"code":"...","message":"...","details":[...]}}` (details appear for validation errors). HTTP 401/403 authentication/authorization, 404 unknown resource, 409 transition/idempotency/payment/offer conflict, 422 validation, 429 rate limit. IDs are opaque UUID strings. Monetary amounts use decimal currency units; persisted as integer minor units.

| Method | Endpoint | Role / purpose |
|---|---|---|
| POST | /api/eval/actors | Evaluation flag; returns actor tokens |
| POST | /api/auth/login | Optional local demo credentials |
| POST | /api/orders | Customer (admin on behalf); Idempotency-Key header |
| POST | /api/payments/webhook | Signed payment provider |
| POST | /api/orders/{id}/status | Restaurant, assigned rider, customer cancel, admin |
| POST | /api/riders/{id}/location | Rider self/admin |
| GET | /api/riders/{id}/offers | Rider self/admin |
| POST | /api/riders/{id}/offers/{offerId}/accept | Rider self/admin |
| GET | /api/orders/{id} | Order participants/admin |
| GET | /api/orders/{id}/track | Order participants/admin, SSE |
| POST | /api/support/ask | Customer/restaurant/admin, order-scoped |
| GET | /api/admin/metrics | Admin; status counts, queue and online riders |
| GET | /api/admin/delays | Admin; delay classification |

### Create an order

```http
POST /api/orders
Authorization: Bearer <customer JWT>
Idempotency-Key: order-001
Content-Type: application/json

{"restaurant_id":"<restaurant id>","items":[{"name":"Rice bowl","quantity":2,"price":125}],"total":250,"pickup":{"lat":29.8543,"lng":77.888},"dropoff":{"lat":29.865,"lng":77.899}}
```

First request returns 201, identical retry returns 200 and same ID; different payload with the same key returns 409. Totals are validated against priced items when supplied; the mock evaluator accepts explicit totals. Pickup/drop-off default to actor seed coordinates if omitted. Common coordinate aliases (`pickup_location`, `delivery_location`, flat `pickup_lat`/`pickup_lng`, `dropoff_lat`/`dropoff_lng`) are accepted.

### Payment

POST /api/payments/webhook with body exactly like:

```json
{"id":"payment-event-123","type":"payment.succeeded","data":{"order_id":"ORDER_ID","amount":250}}
```

Header format: `X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`. Sign the exact UTF-8 bytes that are sent. Timestamp must be within ±300 s. Signature uses constant-time comparison; amount must equal order total. The event ID and raw body hash are recorded transactionally. Exact duplicate delivery is acknowledged with duplicate=true and **no side effect**; altered duplicate ID, forged/stale or wrong amount fails. Payment secret is environment-only.

See `pay_order.py` for the mock provider command.

### Legal state transitions

```
PLACED --payment confirmed--> PLACED (paid=true)
PLACED --restaurant ACCEPTED--> ACCEPTED
ACCEPTED --restaurant READY--> READY (durable dispatch job)
READY --rider accepts offer--> READY (assigned rider)
READY --assigned rider PICKED_UP--> PICKED_UP
PICKED_UP --assigned rider DELIVERED--> DELIVERED
PLACED, ACCEPTED --customer/restaurant/admin CANCELLED--> CANCELLED
READY (unassigned) --admin CANCELLED--> CANCELLED
```

Body for status endpoint: `{"status":"READY"}`. Payment must precede ACCEPTED. Same-state retries by an authorized role are safe. DELIVERED/CANCELLED are terminal. A paid cancellation sets refund_required=true; actual refund integration is intentionally outside mock provider scope.

### Dispatch and location

Rider pings every 5 seconds: `{"lat":29.854,"lng":77.888}`.
The spatial index uses last known coordinates; last_seen older than 60 seconds is offline. Offers appear from GET /api/riders/{id}/offers with `offer_id` and `order_id` (plus expires_at). Offer is valid for 30 seconds by default. The worker reserves capacity while pending, expires offers, retries next nearest online rider and avoids recently expired riders for a cooldown. Accepting an expired offer returns 409 even if the worker has not yet processed expiry.

### Real-time tracking

```bash
curl -N -H "Authorization: Bearer <customer JWT>" http://localhost:8000/api/orders/<id>/track
```

SSE event name is `tracking`. Each event is a JSON snapshot containing id, status, rider_id, rider_location (lat, lng, timestamp, online), eta_seconds, eta_minutes, payment_status, version and other order fields. An initial snapshot is emitted immediately; changed snapshots follow within the configured 0.5-second poll interval. Location snapshots coalesce between polls, heartbeat comments keep the connection alive, and terminal state ends the stream. Reconnect by opening a fresh stream; snapshots are current rather than a full event replay. Never place JWT in query strings. The optional UI uses fetch streaming with an Authorization header.

ETA uses Haversine x1.25 road factor, city speed 20 km/h, pickup dwell and an approximate shared route with pickup-before-drop-off precedence for batched orders. ETA is null when there is no recent rider position, and zero when delivered. This is an estimate, not routing-service traffic prediction.

### Grounded support and operations

```json
{"order_id":"<order id>","question":"Why is my order late?"}
```

POST /api/support/ask calls read-only `get_order_status` and `classify_order_delay` tools against an authorized current DB snapshot. Final text is rendered directly from verified facts; unknown ETA is reported as unknown, not fabricated. Response includes answer, status, delay_reason, eta_seconds, grounded, mode and tool_calls. Configure OPENAI_API_KEY and OPENAI_MODEL for actual LLM tool selection; the model cannot select another customer's ID or author facts. With no key or provider failure, deterministic tool selection is fully functional and clearly identified in mode. The LLM path is optional and was not externally exercised in local testing.

Ops delay classes: PAYMENT_PENDING, RESTAURANT_ACCEPTANCE_PENDING, FOOD_PREPARATION, AWAITING_RIDER, RIDER_OFFLINE, AWAITING_PICKUP, IN_TRANSIT, DELIVERY_TAKING_LONGER, NONE. These are observed process stages or rule-based classifications, not claims of traffic or kitchen causes without data.

## Reproduce verification

```bash
python -m pytest -q
# While local server is running with ENABLE_EVAL_HOOKS=true and a known test secret:
# Set PAYMENT_WEBHOOK_SECRET in shell to exactly match the server.
python simulate.py --orders 200 --riders 100 --url http://127.0.0.1:8000
python simulate.py --orders 300 --riders 100 --deadline 120 --report simulation-result.json
python check_stream.py --url http://127.0.0.1:8000
```

Run simulations on an isolated fresh database; prior online riders can legitimately take offers and test agents will not poll them. The simulator uses moving location pings, signed payment webhooks, parallel create/accept operations, status transitions, and capacity checks. It is not a real-world route/traffic model. Integration tests include parallel workers, idempotency race, timestamped payment verification, access control, expiry/late accept, offline exclusion, concurrency and capacity release.

## Feature status

- M1 JWT, role/ownership authorization, validation, consistent errors — implemented and tested.
- M2 legal lifecycle and idempotent creation — implemented and tested.
- M3 RTree spatial indexing and 60-second offline detection — implemented and tested.
- M4 async durable worker, nearest eligible rider, 30-second offers, race-safe reservation — implemented and tested.
- M5 SSE plus dynamically calculated ETA — implemented; local real HTTP live-stream check passed.
- M6 HMAC payment, staleness, amount validation, idempotency — implemented and tested.
- M7 grounded tool calls and delay classifier — deterministic path tested; optional LLM provider requires key.
- G1 integration tests; G2 real HTTP simulator — implemented and verified.
- Bonus: token-bucket rate limiting; concurrent order batching with a shared-route ETA. Surge-aware matching expands the compatibility budget under queue pressure.

## Deployment and submission

See [DEPLOYMENT.md](DEPLOYMENT.md) and [ARCHITECTURE.md](ARCHITECTURE.md). Keep credentials in server environment variables. Use the Docker verification stage before deploying changes.

## AI usage log

See [AI_USAGE.md](AI_USAGE.md). Review and understand the code before making any authorship declaration. A contest ranking is not guaranteed.


## Supabase recovery

The live service uses a single SQLite WAL writer and RTree. With SUPABASE_BACKUP_DSN set, a background thread checks for changes every 15 seconds, compresses a consistent SQLite backup, encrypts it with Fernet and saves it in private PostgreSQL storage. Check /health for recovery, restored and checkpoint_at. A new instance validates and restores the snapshot before starting dispatch. A generation counter prevents stale instances overwriting a newer snapshot. Tests include wrong-key rejection and recovery of orders and the spatial index.

This design supports one ephemeral instance. A crash or overlapping rollout can lose recent writes. Snapshot costs grow with database size. For production use transactional PostgreSQL and PostGIS, separate key management and point-in-time backups. Keep JWT_SECRET stable across deploys because it derives the encryption key. See DEPLOYMENT.md.
## Observability

GET /api/operations provides aggregate recent activity and GET /metrics exposes Prometheus gauges. P95 uses the nearest rank among the last 100 assignments. The latest 100 offers determine surge and batch counts. The samples can overlap. HTTP responses carry X-Request-ID for matching a request to structured logs. The timing measures time to response headers, excluding streaming duration.
