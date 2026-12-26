# Tomato Live — Architecture

This document covers the system topology, data model, Redis keyspace, core concurrency flows, and engineering trade-offs behind **Tomato Live**.

- **Live API:** https://api-production-e6f315ff.up.railway.app
- **OpenAPI Docs:** https://api-production-e6f315ff.up.railway.app/docs
- **Overview & Benchmarks:** [README.md](https://www.google.com/search?q=.%2FREADME.md)

---

## 1. System Diagram

```mermaid
flowchart TB
    Client["Clients & Evaluator<br/>(HTTP / SSE)"] --> API["FastAPI Service (api)<br/>Uvicorn · Async I/O"]

    API -->|"ACID Writes &<br/>SELECT ... FOR UPDATE"| PG[("PostgreSQL 17<br/>Source of Truth")]
    API -->|"GEOADD / GEOSEARCH /<br/>TTL Presence / Publish"| Redis[("Redis 7<br/>GEO · Cache · Pub/Sub · Queue")]
    API -.->|"Enqueue dispatch_order"| Redis

    Redis -.->|"Consume Jobs<br/>(dispatch_order, expire_offer)"| Worker["ARQ Worker (worker)<br/>Async Background Tasks"]
    Worker -->|"GEO Lookup (outside DB locks)"| Redis
    Worker -->|"Offers, Locks & Retries"| PG

    Redis -->|"Pub/Sub: order:&lt;id&gt;:track"| SSE["SSE Stream<br/>GET /api/orders/{id}/track"]
    SSE --> Client
```

### Service Boundaries

| Service | Responsibility | Scaling Profile |
|---|---|---|
| **`api`** | Auth (JWT), order lifecycle, raw-body HMAC payment webhooks, rider GPS pings, SSE tracking, support tool orchestration | Stateless; scales horizontally behind load balancer |
| **`worker`** | Consumes `dispatch_order` and deferred `expire_offer` (`_defer_by=30s`) jobs; handles retries when no rider is available | Dedicated async process; keeps API latency isolated from dispatch loops |
| **`postgres`** | Source of truth for orders, audit events, payments, idempotency keys, riders, offers, and assignments | Strict relational constraints + partial unique indexes |
| **`redis`** | Geospatial nearest-rider lookup, ephemeral presence/location hashes, Pub/Sub fanout, and ARQ job broker | In-memory fast path; rebuilt automatically from live rider pings |

---

## 2. Data Model

- **Primary keys:** **`UUIDv7`** (`uuid6.uuid7()`) — globally unique, non-enumerable, and roughly time-ordered for B-tree index locality.
- **Currency:** **`Numeric(10, 2)`** — exact decimal arithmetic, avoiding IEEE-754 floating-point rounding bugs.
- **Order status enum:** `PLACED` → `ACCEPTED` → `READY` → `PICKED_UP` → `DELIVERED` (or `CANCELLED`).

```mermaid
erDiagram
    USERS ||--o{ ORDERS : places
    USERS ||--o{ IDEMPOTENCY_KEYS : scopes
    RIDERS ||--o{ DELIVERY_OFFERS : receives
    RIDERS ||--o{ ASSIGNMENTS : holds
    ORDERS ||--o{ ORDER_EVENTS : records
    ORDERS ||--o{ PAYMENTS : settles
    ORDERS ||--o{ DELIVERY_OFFERS : dispatches
    ORDERS ||--o| ASSIGNMENTS : assigns

    ORDERS {
        uuid id PK
        uuid customer_id FK
        uuid restaurant_id FK
        enum status
        numeric total_amount
        float dropoff_lat
        float dropoff_lng
        timestamp created_at
    }

    IDEMPOTENCY_KEYS {
        uuid id PK
        uuid customer_id FK
        string key
        uuid order_id FK
        timestamp created_at
    }

    PAYMENTS {
        uuid id PK
        uuid order_id FK
        string provider_event_id UK
        numeric amount
        string status
        timestamp created_at
    }

    ORDER_EVENTS {
        uuid id PK
        uuid order_id FK
        string event_type
        string from_status
        string to_status
        timestamp created_at
    }

    RIDERS {
        uuid id PK
        int capacity
        timestamp created_at
    }

    DELIVERY_OFFERS {
        uuid id PK
        uuid order_id FK
        uuid rider_id FK
        string status
        timestamp expires_at
    }

    ASSIGNMENTS {
        uuid id PK
        uuid order_id FK
        uuid rider_id FK
        timestamp assigned_at
        timestamp completed_at
    }
```

### Critical Database Constraints

| Constraint | Definition | What It Prevents |
|---|---|---|
| `uq_customer_idempotency_key` | `UNIQUE(customer_id, key)` | Duplicate orders on client retries (`POST /api/orders` replays return `200` with original order) |
| `payments.provider_event_id` | `UNIQUE` | Double-processing retried payment webhooks (`200 {"status": "already_processed"}`) |
| `uq_offer_order_rider` | `UNIQUE(order_id, rider_id)` | Repeatedly offering the exact same order to the same rider |
| `uq_active_assignment_per_order` | `UNIQUE(order_id) WHERE completed_at IS NULL` | Double assignment of an active order even under simultaneous rider accepts |

---

## 3. Redis Keyspace & Presence Design

| Key / Pattern | Type | TTL | Purpose |
|---|---|---|---|
| `riders:geo` | Sorted Set (GEO) | None | Stores `(lng, lat)` positions for nearby rider queries (`GEOSEARCH`) |
| `rider:online:<id>` | String | `EX = 60s` | Liveness heartbeat; refreshed on every GPS ping |
| `rider:loc:<id>` | Hash | `EX = 300s` | Latest `lat`, `lng`, and timestamp for fast snapshot & support lookups |
| `order:<id>:track` | Pub/Sub Channel | Ephemeral | Fanout channel delivering live rider coordinates & status updates to SSE clients |
| ARQ Queue Keys | Lists / Sorted Sets | Managed by ARQ | Pending `dispatch_order` jobs and deferred `expire_offer` timers |

### Lazy `ZREM` Cleanup
Redis does **not** support per-member TTLs inside a Sorted Set, so `riders:geo` has no expiry. When querying nearby riders:
1. Run `GEOSEARCH` on `riders:geo` (`limit=100`, ordered by distance).
2. Pipeline `EXISTS rider:online:<id>` for all returned candidates in a single round trip.
3. Return only online riders and lazily call **`ZREM riders:geo <id>`** for expired members.

---

## 4. Core Concurrency & Real-Time Flows

### 4.1 Dispatch, Pending-Offer Reservation & Lock Ordering

```mermaid
sequenceDiagram
    participant API as FastAPI (api)
    participant Q as Redis / ARQ
    participant W as ARQ Worker
    participant DB as PostgreSQL
    participant R as Rider Client

    API->>DB: Mark order READY + append OrderEvent
    API->>Q: Enqueue dispatch_order(order_id)
    Q->>W: Deliver dispatch_order
    W->>Q: GEOSEARCH riders:geo + pipeline EXISTS (outside DB locks)
    W->>DB: Check active_assignments + pending_offers < rider.capacity
    W->>DB: Insert DeliveryOffer (PENDING)
    W->>Q: Enqueue expire_offer(offer_id, _defer_by=30s)

    R->>API: POST /api/riders/{id}/offers/{offer_id}/accept
    API->>DB: SELECT ... FOR UPDATE (Order -> Rider -> Offer)
    API->>DB: Verify capacity & insert Assignment (partial unique guard)
    API-->>R: 200 Assigned (or 409 Conflict if already claimed/full)
```

- **Offer herding fix:** Counting both `active_assignments` and `pending_offers` against `rider.capacity` ensures concurrent orders spread across the fleet instead of piling onto the closest few riders. In local 300-order benchmarks, this cut `409` contention by **96%** (`4,752` → `170–186`, and `46` live).
- **Deadlock prevention:** Every accept transaction acquires row locks strictly in **`Order → Rider → Offer`** order.
- **No-rider retry:** If no eligible online rider has spare capacity, the worker re-enqueues `dispatch_order` with `RETRY_NO_RIDER_SECONDS = 5`.
- **Offer expiry:** Unanswered offers expire automatically after `30s` via ARQ's deferred `expire_offer` task and trigger re-dispatch.

### 4.2 Signed Payment Webhook Verification
1. Read **raw request bytes** before JSON parsing.
2. Parse `X-Signature: t=<unix_ts>,v1=<hex>` and reject timestamps outside a **300-second** replay window.
3. Compute HMAC-SHA256 over `f"{ts}.".encode() + raw_body` using `PAYMENT_WEBHOOK_SECRET` and compare with `hmac.compare_digest`.
4. Insert into `payments` guarded by unique `provider_event_id`:
   - First delivery: commit payment, return `200 {"status": "processed"}`.
   - Replay/retry: catch conflict cleanly, return `200 {"status": "already_processed"}`.

### 4.3 Live Tracking (SSE) & Tool-Backed Support
- **`GET /api/orders/{order_id}/track`** immediately emits an `event: snapshot` payload (`order_id`, `status`, `rider_id`, `lat`, `lng`, `distance_km`, `eta_minutes` using Haversine at `25.0 km/h`), subscribes to `order:<id>:track`, emits `: keep-alive` heartbeats, and sets `X-Accel-Buffering: no` so reverse proxies do not buffer chunks.
- **`POST /api/support/ask`** executes four live backend tools and returns the structured `tool_calls` trace alongside the final answer:
  1. `get_order_status`
  2. `get_latest_rider_location`
  3. `calculate_delivery_eta`
  4. `get_order_delay_reason`

---

## 5. Engineering Trade-offs

| Decision | Chosen | Alternative Considered | Rationale |
|---|---|---|---|
| **Job Queue** | **ARQ** | Celery | Native `asyncio` matches FastAPI/asyncpg with one concurrency model and lighter memory footprint. |
| **Live Updates** | **SSE** | WebSockets | Order tracking is server-to-client push only; SSE works cleanly over standard HTTP/1.1 & proxies with simple reconnect semantics. |
| **Geo Indexing** | **Redis GEO + lazy `ZREM`** | PostGIS | High-frequency GPS pings are ephemeral write-heavy traffic; keeping them in Redis avoids hammering Postgres on every heartbeat. |
| **Dispatch Strategy** | **Pending-offer reservation** | Broadcast to nearest rider | Eliminates thundering herd (`409`s dropped by **96%** locally; **200/200** capacity filled live with only `46` conflicts). |
| **Hosting** | **Railway (4 services)** | Vercel / Serverless | Always-on ARQ worker, long-lived SSE connections, and managed Postgres/Redis do not fit short-lived serverless functions. |
| **DSN Normalization** | `async_database_url` + `RedisSettings.from_dsn` | Hardcoded host/port fields | Prevents environment drift between local Docker Compose and managed PaaS credentials (`postgres://` / authenticated Redis). |

---

## 6. Failure Modes & Mitigations

- **Two riders accept the same order simultaneously:** Fixed lock order (`Order → Rider → Offer`) plus partial unique index `uq_active_assignment_per_order` guarantees at most one active assignment; the loser receives `409`.
- **Rider goes offline abruptly:** `rider:online:<id>` expires after `60s`, excluded by the pipelined `EXISTS` check and lazily pruned via `ZREM`. (Observed live during the `56.7s` `urllib` load test when 12 riders aged out cleanly.)
- **Client or webhook gateway retries:** Dedicated `idempotency_keys` table protects order creation; unique `payments.provider_event_id` deduplicates payment webhooks.
- **Database/Redis transient contention under burst:** Redis GEO lookup runs **outside** Postgres transactions; connection reuse (`httpx` keep-alive) cut live 300-order wall time from `56.7s` to `23.8s`.
