# Tomato Live — Order Dispatch & Live Tracking Backend

Production-style order dispatch, payment webhook, real-time tracking (SSE), and tool-backed support backend built for **Round 2 of the Accio Jobs India AI Open**.

- **Live API:** https://api-production-e6f315ff.up.railway.app
- **Interactive OpenAPI Docs:** https://api-production-e6f315ff.up.railway.app/docs
- **Health Check:** https://api-production-e6f315ff.up.railway.app/health
- **Architecture Deep Dive:** [ARCHITECTURE.md](https://www.google.com/search?q=.%2FARCHITECTURE.md)

---

## Architecture & Stack

| Component | Choice | Why |
|---|---|---|
| API | **FastAPI + Uvicorn + Pydantic v2** | Async I/O, strict schema validation, automatic `/docs` |
| Database | **PostgreSQL 17 + SQLAlchemy Async (`asyncpg`)** | ACID source of truth, `Numeric(10, 2)` for money, `UUIDv7` primary keys |
| Cache / GEO / PubSub | **Redis 7 (`redis.asyncio`)** | Geospatial nearest-rider lookup, TTL online presence, Pub/Sub fanout, job broker |
| Background Worker | **ARQ** | Native `asyncio` worker matching FastAPI; horizontal scaling for I/O-bound dispatch |
| Deployment | **Docker Compose / Railway (4 services)** | Separate `api`, `worker`, `postgres`, and `redis` services |

### Services
1. **`api`** — Stateless FastAPI server handling auth, orders, signed webhooks, rider location pings, SSE tracking streams, and support queries.
2. **`worker`** — Dedicated ARQ worker consuming `dispatch_order` and deferred `expire_offer` jobs from Redis.
3. **`postgres`** — Source of truth with strict relational and partial-unique concurrency guards.
4. **`redis`** — Shared state for `riders:geo`, TTL presence/location keys, `order:<id>:track` Pub/Sub channels, and the ARQ queue.

---

## Feature Status

| Requirement | Feature | Status | Notes |
|---|---|---|---|
| **M1** | Auth & Role-Based Access | Complete | JWT register/login/`me` + evaluator seeding hook (`POST /api/eval/actors`) |
| **M2** | Order State Machine & Idempotency | Complete | `Idempotency-Key` table, `SELECT ... FOR UPDATE`, `409 PAYMENT_REQUIRED`, immutable `OrderEvent` log |
| **M3** | Signed Payment Webhooks | Complete | Raw-body HMAC-SHA256 (`X-Signature`), 300s replay window, `provider_event_id` deduplication |
| **M4** | Rider GPS & Presence | Complete | Redis GEO (`riders:geo`), 60s `rider:online:<id>` TTL, 300s location hash, lazy `ZREM` cleanup |
| **M5** | Async Dispatch & Concurrency | Complete | ARQ worker, pending-offer reservation, fixed lock order (`Order -> Rider -> Offer`), partial unique active-assignment index |
| **M6** | Live Tracking (SSE) | Complete | Initial `snapshot` + Redis Pub/Sub stream, Haversine ETA (`25.0 km/h`), `: keep-alive`, `X-Accel-Buffering: no` |
| **M7** | Tool-Backed Support Assistant | Complete | `POST /api/support/ask` with 4 backend tools and explicit `tool_calls` trace |
| **Ops** | Production Deployment | Complete | 4 live services on Railway; verified 10/10 E2E and 300-order concurrent load test |

---

## Key Features & Engineering Decisions

### 1. Order State Machine & Idempotency
- Order transitions follow `PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED` (or `CANCELLED`) under `SELECT ... FOR UPDATE`.
- Accepting an order before payment succeeds returns **`409 PAYMENT_REQUIRED`**.
- `POST /api/orders` enforces `Idempotency-Key` via a dedicated `idempotency_keys` table (`UNIQUE(customer_id, key)`), returning `201` on creation and `200` with the same order on replay.
- Every state change writes an immutable `OrderEvent` audit record.

### 2. Signed Payment Webhooks (Replay & Tamper Safe)
- `POST /api/payments/webhook` verifies the **raw request body** with **HMAC-SHA256** (`hmac.compare_digest` for constant-time comparison).
- Expects header `X-Signature: t=<unix_ts>,v1=<hex>` and rejects timestamps outside a **300-second** replay window.
- Deduplicates events on unique `payments.provider_event_id` — retries return **`200 {"status": "already_processed"}`** cleanly.

### 3. Geospatial Rider Presence & Lazy Cleanup
- `riders:geo` (Redis Sorted Set, **no TTL**, `(lng, lat)` ordering) stores candidate coordinates.
- `rider:online:<id>` (`EX=60`) acts as the liveness heartbeat; `rider:loc:<id>` hash (`EX=300`) stores latest coordinates and timestamp.
- Nearby lookup pipelines `EXISTS` checks against `rider:online:<id>` and performs lazy **`ZREM`** cleanup for expired riders without touching the database.

### 4. Deadlock-Free Dispatch & Offer Herding Fix
- Redis GEO lookup runs **outside** database locks (`limit=100`).
- **Pending-offer reservation:** `offer_next_rider` checks `active_assignments + pending_offers >= rider.capacity` before creating an offer, preventing dozens of orders from piling onto the same nearest riders.
- **Accept concurrency guard:** `accept_offer` locks rows in a **fixed order (`Order -> Rider -> Offer`)** using `SELECT ... FOR UPDATE` to prevent deadlocks, backed by partial unique index `uq_active_assignment_per_order` (`UNIQUE(order_id) WHERE completed_at IS NULL`).
- **Offer expiry & retry:** ARQ schedules `expire_offer` with `_defer_by=30s` and retries unassigned orders after `5s`.

### 5. Real-Time Tracking via SSE
- `GET /api/orders/{order_id}/track` sends an initial **snapshot** event and then streams live location and status updates from Redis Pub/Sub (`order:<id>:track`).
- Computes Haversine distance and ETA (assuming `25.0 km/h` average speed), emits `: keep-alive` heartbeats, and sets `X-Accel-Buffering: no`.

### 6. Tool-Backed Support Assistant
- `POST /api/support/ask` executes 4 real backend tools and returns both a human-readable answer and an explicit `tool_calls` trace:
  - `get_order_status`
  - `get_latest_rider_location`
  - `calculate_delivery_eta`
  - `get_order_delay_reason`

---

## Benchmarks & Load Testing

Scenario: **100 riders, 10 restaurants, 60 customers, 300 concurrent orders (`rider_capacity = 2`, max fleet capacity = `200`).**

| Run | Orders READY | `POST /api/orders` (`p50` / `p95`) | Duplicate Webhooks | Unique Assignments | Duplicate `409`s |
|---|---|---|---|---|---|
| Local Docker *(before pending-offer reservation)* | `300/300` in `15.2s` | `288.8ms` / `371.8ms` | `30/30` | `16` *(Round 1)* | `4,752` |
| Local Docker *(after pending-offer reservation)* | `300/300` in `12.9–14.5s` | `236–248ms` / `345–489ms` | `30/30` | `100–102` *(Round 1)* | `170–186` *(-96%)* |
| Live Railway *(`urllib`, no keep-alive, 10 workers)* | `300/300` in `56.7s` | `418.9ms` / `531.8ms` | `30/30` | `88 / 200` | `132` |
| **Live Railway *(`httpx` keep-alive, 15 workers, TTL refresh)*** | **`300/300` in `23.8s`** | **`277.0ms` / `397.3ms`** | **`30/30`** | **200 / 200 *(100%)*** | **`46`** |

### Key Findings
- **Fixing offer herding** with pending-offer reservation cut `409` contention by **96%** (`4,752` → `170–186` locally, `46` live) and increased Round-1 assignments **6.25x** locally (`16` → `100+`).
- **Connection reuse (`httpx` keep-alive)** cut live 300-order wall time by **2.38x** (`56.7s` → `23.8s`) and dropped live `POST /api/orders` `p50` from `418.9ms` to `277.0ms` by eliminating per-request TCP+TLS handshakes.
- **Live TTL verification:** During the slower `56.7s` `urllib` run, 12 riders hit the `60s` `rider:online:<id>` expiry and stopped receiving offers automatically; refreshing rider heartbeats before dispatch in `simulator_httpx.py` filled **200/200** slots cleanly with zero over-assignment.

---

## Core Endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Postgres & Redis liveness check |
| `POST` | `/api/auth/register` / `/login` / `GET /me` | JWT authentication |
| `POST` | `/api/eval/actors` | Evaluator hook to seed actors (gated by `ENABLE_EVAL_HOOKS`) |
| `POST` | `/api/orders` | Idempotent order creation (`Idempotency-Key`) |
| `GET` | `/api/orders/{order_id}` | Fetch order state and details |
| `POST` | `/api/orders/{order_id}/status` | State machine transitions (payment-gated before `ACCEPTED`) |
| `GET` | `/api/orders/{order_id}/track` | Live Server-Sent Events (SSE) tracking stream |
| `POST` | `/api/payments/webhook` | Raw-body HMAC-SHA256 payment webhook |
| `POST` | `/api/riders/{rider_id}/location` | Rider GPS ping (Redis GEO + Pub/Sub) |
| `GET` | `/api/riders/nearby` | Online riders sorted by distance |
| `GET` | `/api/riders/{rider_id}/offers` | Rider's pending dispatch offers |
| `POST` | `/api/riders/{rider_id}/offers/{offer_id}/accept` | Concurrency-safe offer acceptance |
| `POST` | `/api/support/ask` | Tool-backed order status & delay support |

---

## Test Logins & Seeding

No static passwords are hardcoded in the repository. Evaluators and reviewers can generate fresh authenticated actors in one call using the enabled seeding hook:

```bash
curl -X POST https://api-production-e6f315ff.up.railway.app/api/eval/actors \
  -H "Content-Type: application/json" \
  -d '{
    "riders": 2,
    "restaurants": 1,
    "customers": 1,
    "near": { "lat": 12.9716, "lng": 77.5946 },
    "rider_capacity": 2
  }'
```

Each returned rider, restaurant, and customer object includes its `id` and a ready-to-use JWT under the **`token`** field (pass as `Authorization: Bearer <token>`).

You can also register and log in manually via `POST /api/auth/register` and `POST /api/auth/login` from the interactive Swagger UI at `/docs`.

For signed webhook testing, use the non-production test secret configured for grading:
- `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test`
- Header format: `X-Signature: t=<unix_timestamp>,v1=<hex_hmac_sha256_of_ts.raw_body>`

---

## Local Setup

```powershell
cp .env.example .env
docker compose up --build
```

- API: `http://localhost:8000` (`/docs`, `/health`)
- Postgres is exposed on host port `5433` (internal Docker network stays `postgres:5432`).
- Local Compose defaults in `.env.example` use database `tomato_live` with user `tomato` and password `tomato`.

### Environment Variables (`.env.example`)
- `DATABASE_URL` — Postgres URL (`postgres://` / `postgresql://` is automatically normalized to `postgresql+asyncpg://`)
- `REDIS_URL` — Redis DSN (parsed via `RedisSettings.from_dsn` for ARQ auth compatibility)
- `ENABLE_EVAL_HOOKS=true` — Enables `POST /api/eval/actors` for automated grading
- `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test` — HMAC-SHA256 signing secret for the payment webhook test suite

> Production secrets (`DATABASE_URL`, `REDIS_URL`, JWT signing keys) are injected via Railway service references and never committed to git.

---

## Verification Scripts

```powershell
# End-to-end live verification (10 checks with httpx keep-alive)
uv run --with httpx scripts/test_live_httpx.py

# 300-order concurrent load test against live Railway
uv run --with httpx scripts/simulator_httpx.py
```

---

## AI Usage Log

| Stage | How AI Was Used | Human Verification & Ownership |
|---|---|---|
| Architecture & Learning | Explained Docker Compose networking, Redis GEO/TTL/PubSub patterns, ARQ worker lifecycle, and deadlock-free row-lock ordering | Chose the 4-service Railway topology, implemented code across 6 commit days (Dec 21–26, 2026), and completed full code walkthrough |
| Debugging & Concurrency | Diagnosed offer herding from simulator logs and TLS handshake overhead between `urllib` and `httpx` | Implemented pending-offer reservation, bumped nearby search limit (`50` → `100`), fixed Railway Postgres/Redis DSN handling, and fixed the `eta_minutes` key typo in `support_service.py` |
| Testing & Docs | Drafted test script scaffolds (`test_live_httpx.py`, `simulator_httpx.py`) and structured `README.md` / `ARCHITECTURE.md` | Executed all local and live Railway benchmarks, verified 10/10 E2E checks and 200/200 capacity fill, and audited final docs and git history |
