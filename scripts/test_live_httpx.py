import hashlib
import hmac
import json
import os
import time
import uuid

import httpx

BASE_URL = os.getenv("TOMATO_BASE_URL", "https://api-production-e6f315ff.up.railway.app").rstrip("/")
WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")


def sign_webhook(raw_body: bytes, secret: str = WEBHOOK_SECRET, ts: int | None = None) -> str:
    ts = ts if ts is not None else int(time.time())
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def timed(label: str, fn):
    t0 = time.perf_counter()
    result = fn()
    ms = (time.perf_counter() - t0) * 1000
    print(f"[{ms:6.1f} ms] {label}")
    return result


def main():
    run_id = uuid.uuid4().hex[:8]
    limits = httpx.Limits(max_keepalive_connections=10, max_connections=20)

    with httpx.Client(base_url=BASE_URL, timeout=30.0, limits=limits) as client:
        # 1. Health check (also warms up the TCP + TLS connection)
        r = timed("1. GET /health", lambda: client.get("/health"))
        assert r.status_code == 200, r.text
        health = r.json()
        assert health.get("postgres") == "ok" and health.get("redis") == "ok", health

        # 2. Spawn eval actors
        r = timed(
            "2. POST /api/eval/actors",
            lambda: client.post(
                "/api/eval/actors",
                json={
                    "riders": 1,
                    "restaurants": 1,
                    "customers": 1,
                    "near": {"lat": 12.9716, "lng": 77.5946},
                    "rider_capacity": 2,
                },
            ),
        )
        assert r.status_code == 200, r.text
        actors = r.json()
        customer = actors["customers"][0]
        restaurant = actors["restaurants"][0]
        rider = actors["riders"][0]

        cust_hdr = {"Authorization": f"Bearer {customer['token']}"}
        rest_hdr = {"Authorization": f"Bearer {restaurant['token']}"}
        rider_hdr = {"Authorization": f"Bearer {rider['token']}"}

        # 3. Rider goes online in Redis GEO
        r = timed(
            "3. POST /api/riders/:id/location",
            lambda: client.post(
                f"/api/riders/{rider['id']}/location",
                json={"lat": 12.9716, "lng": 77.5946},
                headers=rider_hdr,
            ),
        )
        assert r.status_code == 200 and r.json().get("online") is True, r.text

        # 4. Idempotent order creation (201 then 200, same order ID)
        idem_key = f"httpx-{run_id}"
        order_body = {
            "restaurant_id": restaurant["id"],
            "items": [{"name": "Biryani", "quantity": 1, "price": 250}],
            "dropoff_lat": 12.9716,
            "dropoff_lng": 77.5946,
        }
        r1 = timed(
            "4a. POST /api/orders (create)",
            lambda: client.post("/api/orders", json=order_body, headers={**cust_hdr, "Idempotency-Key": idem_key}),
        )
        r2 = timed(
            "4b. POST /api/orders (idempotent replay)",
            lambda: client.post("/api/orders", json=order_body, headers={**cust_hdr, "Idempotency-Key": idem_key}),
        )
        assert r1.status_code == 201 and r2.status_code == 200, (r1.text, r2.text)
        o1, o2 = r1.json(), r2.json()
        assert o1["id"] == o2["id"], (o1, o2)
        order_id = o1["id"]

        # 5. Payment gate: cannot accept before payment succeeds
        r = timed(
            "5. POST /api/orders/:id/status ACCEPTED (expect 409)",
            lambda: client.post(f"/api/orders/{order_id}/status", json={"status": "ACCEPTED"}, headers=rest_hdr),
        )
        assert r.status_code == 409, r.text

        # 6. Signed payment webhook (bad sig -> 401, valid -> 200 processed, replay -> 200 already_processed)
        raw_evt = json.dumps(
            {
                "id": f"evt_{run_id}",
                "type": "payment.succeeded",
                "data": {"order_id": order_id, "amount": float(o1["total"])},
            }
        ).encode("utf-8")

        r_bad = timed(
            "6a. POST /api/payments/webhook (bad sig -> 401)",
            lambda: client.post(
                "/api/payments/webhook",
                content=raw_evt,
                headers={"Content-Type": "application/json", "X-Signature": sign_webhook(raw_evt, secret="wrong")},
            ),
        )
        assert r_bad.status_code == 401, r_bad.text

        valid_sig = sign_webhook(raw_evt)
        r_ok = timed(
            "6b. POST /api/payments/webhook (valid -> processed)",
            lambda: client.post(
                "/api/payments/webhook",
                content=raw_evt,
                headers={"Content-Type": "application/json", "X-Signature": valid_sig},
            ),
        )
        assert r_ok.status_code == 200 and r_ok.json().get("status") == "processed", r_ok.text

        r_rep = timed(
            "6c. POST /api/payments/webhook (replay -> already_processed)",
            lambda: client.post(
                "/api/payments/webhook",
                content=raw_evt,
                headers={"Content-Type": "application/json", "X-Signature": valid_sig},
            ),
        )
        assert r_rep.status_code == 200 and r_rep.json().get("status") == "already_processed", r_rep.text

        # 7. Move order ACCEPTED -> READY (enqueues dispatch_order on ARQ worker)
        for st in ("ACCEPTED", "READY"):
            r = timed(
                f"7. POST /api/orders/:id/status -> {st}",
                lambda s=st: client.post(f"/api/orders/{order_id}/status", json={"status": s}, headers=rest_hdr),
            )
            assert r.status_code == 200, r.text

        # 8. Poll rider offers & accept
        offer = None
        t0 = time.perf_counter()
        for _ in range(15):
            r = client.get(f"/api/riders/{rider['id']}/offers", headers=rider_hdr)
            assert r.status_code == 200, r.text
            matches = [o for o in r.json().get("offers", []) if o.get("order_id") == order_id]
            if matches:
                offer = matches[0]
                break
            time.sleep(0.5)
        assert offer is not None, "Timed out waiting for ARQ worker to offer order"
        print(f"[{(time.perf_counter() - t0) * 1000:6.1f} ms] 8a. Offer received from ARQ worker ({offer['offer_id']})")

        r = timed(
            "8b. POST /api/riders/:id/offers/:offer_id/accept",
            lambda: client.post(
                f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                json={},
                headers=rider_hdr,
            ),
        )
        assert r.status_code == 200, r.text

        # 9. SSE live snapshot
        t0 = time.perf_counter()
        with client.stream("GET", f"/api/orders/{order_id}/track", headers=cust_hdr) as resp:
            assert resp.status_code == 200
            lines = []
            for line in resp.iter_lines():
                if line:
                    lines.append(line)
                if len(lines) >= 2:
                    break
        print(f"[{(time.perf_counter() - t0) * 1000:6.1f} ms] 9. GET /api/orders/:id/track (SSE) -> {' | '.join(lines)}")

        # 10. AI Support (verifies all 4 tool calls on an assigned order)
        r = timed(
            "10. POST /api/support/ask",
            lambda: client.post(
                "/api/support/ask",
                json={"order_id": order_id, "question": "Where is my order?"},
                headers=cust_hdr,
            ),
        )
        assert r.status_code == 200, r.text
        sup = r.json()
        assert len(sup.get("tool_calls", [])) == 4, sup
        print(f"    -> answer: {sup['answer']}")

        print(f"\nALL 10 LIVE HTTPX CHECKS PASSED (run_id={run_id})")


if __name__ == "__main__":
    main()