import hashlib
import hmac
import json
import os
import random
import statistics
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx

BASE_URL = os.getenv("TOMATO_BASE_URL", "https://api-production-e6f315ff.up.railway.app").rstrip("/")
WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")

NUM_RIDERS = int(os.getenv("NUM_RIDERS", "100"))
NUM_RESTAURANTS = int(os.getenv("NUM_RESTAURANTS", "10"))
NUM_CUSTOMERS = int(os.getenv("NUM_CUSTOMERS", "60"))
NUM_ORDERS = int(os.getenv("NUM_ORDERS", "300"))
RIDER_CAPACITY = int(os.getenv("RIDER_CAPACITY", "2"))
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "15"))

# Use an isolated coordinate box per run so leftover riders from earlier tests don't interfere
CENTER_LAT = float(os.getenv("CENTER_LAT", "13.0827"))  # Chennai (fresh vs Hyderabad/Bangalore)
CENTER_LNG = float(os.getenv("CENTER_LNG", "80.2707"))


def sign_webhook(raw_body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    ts = int(time.time())
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1))))
    return s[idx]


def main():
    run_id = uuid.uuid4().hex[:8]
    limits = httpx.Limits(max_keepalive_connections=MAX_WORKERS, max_connections=MAX_WORKERS + 10)
    print(f"Target: {BASE_URL} | run_id={run_id} | workers={MAX_WORKERS}")

    with httpx.Client(base_url=BASE_URL, timeout=30.0, limits=limits) as client:
        # 1. Spawn actors
        print(f"1) Spawning {NUM_RIDERS} riders, {NUM_RESTAURANTS} restaurants, {NUM_CUSTOMERS} customers...")
        r = client.post(
            "/api/eval/actors",
            json={
                "riders": NUM_RIDERS,
                "restaurants": NUM_RESTAURANTS,
                "customers": NUM_CUSTOMERS,
                "near": {"lat": CENTER_LAT, "lng": CENTER_LNG},
                "rider_capacity": RIDER_CAPACITY,
            },
        )
        r.raise_for_status()
        actors = r.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]

        # Give each rider a deterministic position near the center
        rider_pos = {
            rd["id"]: (
                CENTER_LAT + random.uniform(-0.015, 0.015),
                CENTER_LNG + random.uniform(-0.015, 0.015),
            )
            for rd in riders
        }

        def ping_rider(rd: dict) -> tuple[bool, float]:
            lat, lng = rider_pos[rd["id"]]
            t0 = time.perf_counter()
            resp = client.post(
                f"/api/riders/{rd['id']}/location",
                json={"lat": lat, "lng": lng},
                headers={"Authorization": f"Bearer {rd['token']}"},
            )
            ms = (time.perf_counter() - t0) * 1000
            return resp.status_code == 200, ms

        # 2. Initial GPS pings
        print(f"2) Pinging initial GPS positions for {NUM_RIDERS} riders...")
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            ping_results = list(ex.map(ping_rider, riders))
        ok_pings = sum(1 for ok, _ in ping_results if ok)
        ping_ms = [ms for _, ms in ping_results]
        print(f"   Riders online: {ok_pings}/{NUM_RIDERS} | p50={pct(ping_ms, 50):.1f}ms p95={pct(ping_ms, 95):.1f}ms")

        # 3. Create, pay (+ 10% duplicate webhook replay), accept, ready orders
        print(f"3) Creating, paying, accepting, and readying {NUM_ORDERS} orders concurrently...")
        order_latencies: list[float] = []
        failures = Counter()
        dup_webhooks_deduped = 0

        def process_order(i: int) -> tuple[bool, bool, float]:
            cust = customers[i % len(customers)]
            rest = restaurants[i % len(restaurants)]
            cust_hdr = {"Authorization": f"Bearer {cust['token']}"}
            rest_hdr = {"Authorization": f"Bearer {rest['token']}"}

            body = {
                "restaurant_id": rest["id"],
                "items": [{"name": "Biryani", "quantity": 1, "price": 250}],
                "dropoff_lat": CENTER_LAT + random.uniform(-0.015, 0.015),
                "dropoff_lng": CENTER_LNG + random.uniform(-0.015, 0.015),
            }
            t0 = time.perf_counter()
            r_ord = client.post("/api/orders", json=body, headers={**cust_hdr, "Idempotency-Key": f"{run_id}-ord-{i}"})
            ord_ms = (time.perf_counter() - t0) * 1000
            if r_ord.status_code not in (200, 201):
                return False, False, ord_ms
            order = r_ord.json()
            order_id = order["id"]

            raw_evt = json.dumps(
                {
                    "id": f"evt_{run_id}_{i}",
                    "type": "payment.succeeded",
                    "data": {"order_id": order_id, "amount": float(order["total"])},
                }
            ).encode("utf-8")
            sig = sign_webhook(raw_evt)
            r_wh = client.post(
                "/api/payments/webhook",
                content=raw_evt,
                headers={"Content-Type": "application/json", "X-Signature": sig},
            )
            if r_wh.status_code != 200:
                return False, False, ord_ms

            deduped = False
            if i % 10 == 0:  # 30 duplicate webhooks out of 300
                r_rep = client.post(
                    "/api/payments/webhook",
                    content=raw_evt,
                    headers={"Content-Type": "application/json", "X-Signature": sig},
                )
                deduped = r_rep.status_code == 200 and r_rep.json().get("status") == "already_processed"

            for st in ("ACCEPTED", "READY"):
                r_st = client.post(f"/api/orders/{order_id}/status", json={"status": st}, headers=rest_hdr)
                if r_st.status_code != 200:
                    return False, deduped, ord_ms

            return True, deduped, ord_ms

        t_stage3 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            ord_results = list(ex.map(process_order, range(NUM_ORDERS)))
        stage3_s = time.perf_counter() - t_stage3

        ready_ok = 0
        for ok, deduped, ms in ord_results:
            order_latencies.append(ms)
            if ok:
                ready_ok += 1
            else:
                failures["order_flow_failed"] += 1
            if deduped:
                dup_webhooks_deduped += 1

        print(f"   Orders READY: {ready_ok}/{NUM_ORDERS} in {stage3_s:.1f}s | failures={dict(failures)}")
        print(
            f"   POST /api/orders latency: p50={pct(order_latencies, 50):.1f}ms | "
            f"p95={pct(order_latencies, 95):.1f}ms | avg={statistics.mean(order_latencies):.1f}ms"
        )
        print(f"   Duplicate webhooks deduplicated: {dup_webhooks_deduped}/{NUM_ORDERS // 10}")

        # 4. Refresh rider TTLs so all 100 are online during dispatch & accept rounds
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            list(ex.map(ping_rider, riders))
        time.sleep(3.0)

        print("4) Letting ARQ dispatch & riders accept offers...")
        assigned_orders: set[str] = set()
        total_409 = 0

        def poll_and_accept(rd: dict) -> tuple[list[str], int]:
            hdr = {"Authorization": f"Bearer {rd['token']}"}
            r_off = client.get(f"/api/riders/{rd['id']}/offers", headers=hdr)
            if r_off.status_code != 200:
                return [], 0
            offers = r_off.json().get("offers", [])
            accepted_ids: list[str] = []
            c409 = 0
            for off in offers:
                r_acc = client.post(
                    f"/api/riders/{rd['id']}/offers/{off['offer_id']}/accept",
                    json={},
                    headers=hdr,
                )
                if r_acc.status_code == 200:
                    accepted_ids.append(off["order_id"])
                elif r_acc.status_code == 409:
                    c409 += 1
            return accepted_ids, c409

        for rnd in range(1, 4):
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
                acc_results = list(ex.map(poll_and_accept, riders))
            rnd_acc = 0
            rnd_409 = 0
            for ids, c409 in acc_results:
                for oid in ids:
                    assigned_orders.add(oid)
                rnd_acc += len(ids)
                rnd_409 += c409
            total_409 += rnd_409
            print(f"   Round {rnd}: accepted={rnd_acc}, rejected_409={rnd_409}")
            time.sleep(2.0)

        print("\n=== HTTPX LOAD TEST SUMMARY ===")
        print(f"Orders READY:       {ready_ok}/{NUM_ORDERS} in {stage3_s:.1f}s")
        print(f"Unique assignments: {len(assigned_orders)} (max capacity = {NUM_RIDERS * RIDER_CAPACITY})")
        print(f"Duplicate 409s:     {total_409} (blocked cleanly)")


if __name__ == "__main__":
    main()