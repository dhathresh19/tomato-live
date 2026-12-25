import concurrent.futures
import hashlib
import hmac
import json
import random
import statistics
import time
import urllib.error
import urllib.request
from collections import Counter

BASE = "http://127.0.0.1:8000"
SECRET = "whsec_aiopen_r2_test"

NUM_RIDERS = 100
NUM_RESTAURANTS = 10
NUM_CUSTOMERS = 60
NUM_ORDERS = 300
RIDER_CAPACITY = 2
MAX_WORKERS = 20

CENTER_LAT, CENTER_LNG = 17.3850, 78.4867


def http_json(method, path, body=None, token=None, headers=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", **(headers or {})}
    if token:
        h["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ms = (time.perf_counter() - t0) * 1000
            return resp.status, json.loads(resp.read()), ms
    except urllib.error.HTTPError as e:
        ms = (time.perf_counter() - t0) * 1000
        raw = e.read()
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw.decode(errors="ignore")}
        return e.code, payload, ms
    except Exception as e:
        ms = (time.perf_counter() - t0) * 1000
        return 0, {"error": str(e)}, ms


def send_webhook(event_id, order_id, amount):
    body = json.dumps({
        "id": event_id,
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": amount},
    }).encode()
    ts = int(time.time())
    sig = hmac.new(SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(
        BASE + "/api/payments/webhook",
        data=body,
        headers={"Content-Type": "application/json", "X-Signature": f"t={ts},v1={sig}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status, json.loads(resp.read())


def pct(values, p):
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, int(len(s) * p))
    return round(s[idx], 1)


def main():
    print(f"1) Spawning {NUM_RIDERS} riders, {NUM_RESTAURANTS} restaurants, {NUM_CUSTOMERS} customers...")
    s, actors, _ = http_json("POST", "/api/eval/actors", {
        "riders": NUM_RIDERS,
        "restaurants": NUM_RESTAURANTS,
        "customers": NUM_CUSTOMERS,
        "near": {"lat": CENTER_LAT, "lng": CENTER_LNG},
        "rider_capacity": RIDER_CAPACITY,
    })
    assert s == 200, f"Actor creation failed: {s} {actors}"
    riders = actors["riders"]
    restaurants = actors["restaurants"]
    customers = actors["customers"]

    # 2) Initial location pings so all 100 riders are online in Redis GEO
    print("2) Pinging initial GPS positions for 100 riders...")
    def ping_rider(r):
        lat = CENTER_LAT + random.uniform(-0.02, 0.02)
        lng = CENTER_LNG + random.uniform(-0.02, 0.02)
        st, _, ms = http_json("POST", f"/api/riders/{r['id']}/location", {"lat": lat, "lng": lng}, r["token"])
        return st, ms

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        ping_results = list(ex.map(ping_rider, riders))
    ping_ms = [ms for st, ms in ping_results if st == 200]
    print(f"   Riders online: {len(ping_ms)}/{NUM_RIDERS} | p50={pct(ping_ms, 0.5)}ms p95={pct(ping_ms, 0.95)}ms")

    # 3) Create 300 orders concurrently, pay (with 10% duplicate webhooks), ACCEPT & READY
    print(f"3) Creating, paying, accepting, and readying {NUM_ORDERS} orders concurrently...")
    run_tag = time.time_ns()
    order_latencies = []
    ready_count = 0
    dup_webhooks = 0
    failures = Counter()

    def process_order(i):
        cust = random.choice(customers)
        rest = random.choice(restaurants)
        key = f"sim_{run_tag}_{i}"
        body = {
            "restaurant_id": rest["id"],
            "items": [{"name": "Combo Meal", "quantity": 1, "price": 250}],
            "dropoff_lat": CENTER_LAT + random.uniform(-0.03, 0.03),
            "dropoff_lng": CENTER_LNG + random.uniform(-0.03, 0.03),
        }
        st, order, ms = http_json("POST", "/api/orders", body, cust["token"], {"Idempotency-Key": key})
        if st not in (200, 201):
            return ("create", st), ms, False

        # Test idempotency on ~10% of orders
        if i % 10 == 0:
            st_dup, order_dup, _ = http_json("POST", "/api/orders", body, cust["token"], {"Idempotency-Key": key})
            if st_dup != 200 or order_dup.get("id") != order["id"]:
                return ("idempotency_mismatch", st_dup), ms, False

        evt_id = f"sim_evt_{run_tag}_{i}"
        wst, _ = send_webhook(evt_id, order["id"], 250)
        if wst != 200:
            return ("webhook", wst), ms, False

        dup_done = False
        if i % 10 == 0:
            _, dup_res = send_webhook(evt_id, order["id"], 250)
            dup_done = dup_res.get("status") == "already_processed"

        st_acc, _, _ = http_json("POST", f"/api/orders/{order['id']}/status", {"status": "ACCEPTED"}, rest["token"])
        if st_acc != 200:
            return ("accept", st_acc), ms, dup_done

        st_rdy, _, _ = http_json("POST", f"/api/orders/{order['id']}/status", {"status": "READY"}, rest["token"])
        if st_rdy != 200:
            return ("ready", st_rdy), ms, dup_done

        return ("ok", 200), ms, dup_done

    t_start = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        results = list(ex.map(process_order, range(NUM_ORDERS)))
    elapsed = time.perf_counter() - t_start

    for (stage, code), ms, dup_done in results:
        order_latencies.append(ms)
        if dup_done:
            dup_webhooks += 1
        if stage == "ok":
            ready_count += 1
        else:
            failures[f"{stage}:{code}"] += 1

    print(f"   Orders READY: {ready_count}/{NUM_ORDERS} in {elapsed:.1f}s | failures={dict(failures)}")
    print(f"   POST /api/orders latency: p50={pct(order_latencies, 0.5)}ms | p95={pct(order_latencies, 0.95)}ms | avg={statistics.mean(order_latencies):.1f}ms")
    print(f"   Duplicate webhooks deduplicated: {dup_webhooks}/{NUM_ORDERS // 10}")

    # 4) Let ARQ dispatch work, while riders poll offers & accept (with intentional double-accept attempts)
    print("4) Letting ARQ dispatch & riders accept offers...")
    time.sleep(3)
    accepted_total = 0
    conflict_409 = 0

    for _round in range(6):
        def poll_and_accept(r):
            st, data, _ = http_json("GET", f"/api/riders/{r['id']}/offers", token=r["token"])
            if st != 200:
                return 0, 0
            acc, conf = 0, 0
            for off in data.get("offers", []):
                # Double-fire accept on every offer to test race protection live
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as race_ex:
                    futs = [
                        race_ex.submit(http_json, "POST", f"/api/riders/{r['id']}/offers/{off['offer_id']}/accept", None, r["token"])
                        for _ in range(2)
                    ]
                    for f in futs:
                        ast, _, _ = f.result()
                        if ast == 200:
                            acc += 1
                        elif ast == 409:
                            conf += 1
            return acc, conf

        with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
            round_res = list(ex.map(poll_and_accept, riders))
        round_acc = sum(a for a, _ in round_res)
        round_conf = sum(c for _, c in round_res)
        accepted_total += round_acc
        conflict_409 += round_conf
        print(f"   Round {_round + 1}: accepted={round_acc}, rejected_409={round_conf}")
        if round_acc == 0 and _round >= 2:
            break
        time.sleep(2)

    print(f"\n=== SIMULATOR SUMMARY ===")
    print(f"Orders READY:       {ready_count}/{NUM_ORDERS}")
    print(f"Unique assignments: {accepted_total} (max capacity = {NUM_RIDERS * RIDER_CAPACITY})")
    print(f"Duplicate 409s:     {conflict_409} (blocked cleanly)")


if __name__ == "__main__":
    main()