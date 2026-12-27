# Architecture and engineering decisions

## System context

```mermaid
flowchart LR
  C[Customer] --> API[FastAPI REST and JWT]
  R[Restaurant] --> API
  D[Rider 5s pings] --> API
  P[Mock payment provider] -->|HMAC raw body| API
  API -->|transaction: order and job| DB[(SQLite WAL)]
  API -->|upsert position| GEO[(RTree spatial index)]
  GEO --- DB
  W[Background dispatch worker] -->|poll durable jobs| DB
  W -->|nearest fresh rider| GEO
  DB -->|encrypted snapshot on change| PG[(Supabase PostgreSQL)]
  PG -->|restore on fresh boot| DB
  W -->|reserve capacity + expiring offer| DB
  DB -->|authorized snapshot| SSE[SSE gateway]
  SSE --> C
  DB -->|read-only tools| S[Support and delay classifier]
  S --> C
```

One always-running service, independent worker thread, durable DB queue. Multiple threads/processes sharing the same local DB can safely contend; one instance is the recommended deployment. Worker never runs as part of the HTTP request. READY transaction atomically changes status and inserts a queue job, avoiding the commit/enqueue crash window.

## Data model

| Table | Purpose / invariants |
|---|---|
| actors | ID, role, capacity, seed coordinates, optional hashed demo password |
| locations | One row per rider; lat/lng/seen; indexed by rider ID |
| geo_index | SQLite RTree virtual table; insert/update/delete triggers mirror locations |
| orders | State machine; amount in minor units; rider FK nullable; timestamps and coordinates |
| idempotency | Primary key (customer ID, key); payload fingerprint + order ID |
| offers | State, rider, order, expires; unique partial indexes on pending and accepted state per order |
| dispatch_jobs | Primary key order ID; due time index and attempts; durable queue |
| payments | Unique event ID and body hash; order ID; received timestamp |
| order_events | Append-only domain event audit sequence; indexed by order |

## Dispatch algorithm and concurrency proof

1. The API transitions a paid order to READY and enqueues a unique job atomically.
2. A background worker polls due jobs. Processing uses a short BEGIN IMMEDIATE SQLite transaction (the writer lock is acquired before reads that decide assignment).
3. Existing pending offer is checked. If expired or offline, mark it EXPIRED; otherwise schedule the job for expiry. Every order has at most one pending offer (unique partial index).
4. Spatial bounding box lookup on RTree filters candidate locations. Haversine ranks exact distances within configurable radius. Exclude stale riders and recently expired offers.
5. Compute rider load = active assigned READY/PICKED_UP + unexpired pending offers. Only offer if load < capacity. Insert the pending offer and reschedule job to expiration in the same transaction.
6. Accept handler acquires the same writer lock, checks current server time against expires, verifies rider online and capacity, conditionally updates order where rider_id IS NULL and status READY, then converts the reserved offer to ACCEPTED and removes the job. Reservation → assignment is load-neutral.
7. Duplicate accept of same accepted offer returns the same assignment. Different rider cannot accept because offers are rider-scoped; expired acceptance returns 409. DELIVERED releases assigned capacity automatically. Worker retries unassigned READY jobs.

No two workers can simultaneously commit conflicting reservations: writer transactions serialize globally. Partial unique indexes reject competing pending/accepted offers even if a future code path attempts to insert them. Conditional order update is a second guard. In a crash before commit, all changes roll back; after commit, the durable job remains or is removed consistently. Server clocks determine offers, not rider clocks.

Capacity includes reservations deliberately — without this, a single rider could receive multiple offers for the final slot. An expired offer stops consuming capacity immediately even before the background worker updates its state.

## Realtime and batching

Each SSE client receives initial state and changed snapshots, polling every 500ms and a 10-second heartbeat. A read transaction gives a consistent view. Each assigned order gets current rider position plus route ETA. For two active orders, the route planner evaluates all legal pickup and delivery sequences (six at most). It minimizes total predicted duration, then summed customer wait. Larger batches use nearest eligible stops to bound computation. No other customer's order ID is included in a customer's ETA.

## Location ingestion scale

Pings upsert only one row and two spatial-index bounds, rather than append a new history record every five seconds. At 100 riders that is 20 writes/s; at 2,000 riders that is ~400 writes/s. Index narrow candidates, then compute exact distances. SQLite WAL allows readers during writes, but a single writer serializes updates. RTree covers city-level bounding-box search efficiently. Offline status uses last_seen > now-60 rather than requiring a periodic status update for every actor.

Requests are short: no model or external network calls while holding a write lock. The worker's idle poll uses a read lock. SSE read snapshots use separate connections. The simulator's measured load includes pings, payments, order lifecycle and concurrent accepts.

## Trade-offs and next steps

- 50,000 orders/day averages ~0.58 orders/s, but peak traffic and thousands of rider pings require real capacity testing. The current single-host architecture demonstrated contest load locally, not production-scale HA.
- SQLite RTree is a persistent spatial store similar in purpose to Redis GEO/PostGIS; one writer is simple and robust for the evaluator. With multiple hosts, migrate to PostgreSQL/PostGIS plus row-level locks or Redis GEO + transactional PostgreSQL, a durable outbox/queue, shared rate limits and pub/sub fan-out. Do not place SQLite WAL on a network filesystem.
- SSE uses polling and latest snapshots rather than durable event replay, reducing complexity but potentially coalescing transitions between polls. For production, publish order events from the outbox via Redis Streams or another broker; track event IDs and reconnect cursors.
- ETA is a deterministic heuristic, not a traffic-aware maps API. For production, introduce a route matrix service, observed speed, traffic and learned preparation time.
- Mock payment provider verifies raw-body HMAC and event ID uniqueness; no real financial settlement or refund. Real catalog pricing and reconciliation belong on the server.
- Evaluation actor creation is intentionally public only under a flag. Production needs registration/provisioning, refresh/revocation, per-role user management, provider IP/security controls, request-size limits and distributed rate limits.
- Optional model is allowed only to select known, order-bound tools. Deterministic rendering is a safety boundary against hallucinations. Use a real provider key to demonstrate the model path; no key needed for the rest.
- Demo credentials are optional local-only. Never use one shared demo password on a live production system.

## Walkthrough points

- **Why async?** READY returns after durable queue insertion; worker processes dispatch separately, eliminating request latency and allowing durable retries.
- **Why can two parallel requests not double-assign?** BEGIN IMMEDIATE, capacity reservation and conditional assignment in the same transaction; DB partial unique indexes backstop the invariant.
- **Late acceptance?** Server compares current time immediately after taking lock. Expired token cannot assign even if worker is delayed; next job can offer another rider.
- **Location writes?** Constant-size upserts and RTree bounding-box filter; timestamp-based freshness. WAL separation for readers; for multi-instance production move to dedicated geospatial cache and DB.
- **Payment replay?** HMAC covers exact raw bytes/timestamp. Event ID key allows safe duplicate acknowledgments with no repeated transition; different body using same event ID rejected.
- **Grounded AI?** User/role ownership checked before tools; status and ETA from a consistent snapshot. The model cannot author status. Delay codes correspond to explicit rules.


## Surge and routes

The worker compares unreserved local jobs with nearby idle supply. Under pressure it permits a wider separation between compatible orders, subject to unchanged rider capacity and pickup radius. Dispatch decisions are recorded in order_events. Only the owning rider or an administrator may retrieve the combined route. The live demo uses synthetic actors and real HTTP handlers in-process. Its driver is ephemeral. See README for exact budgets.
## Recovery boundary

SQLite handles the live queue and transactions. A background thread checks for changes every 15 seconds. PostgreSQL stores an authenticated encrypted snapshot. A revision check prevents older instances overwriting new snapshots. In-flight changes can be lost on abrupt restarts or overlapping deploys. The checkpoint is for recovery on one instance. See DEPLOYMENT.md for provisioning.
