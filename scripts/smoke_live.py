import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
import uuid

BASE_URL = "https://api-production-e6f315ff.up.railway.app"
WEBHOOK_SECRET = "whsec_aiopen_r2_test"


def req(method: str, path: str, body: dict | None = None, token: str | None = None, headers: dict | None = None):
    url = f"{BASE_URL}{path}"
    raw = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"Content-Type": "application/json"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    if headers:
        hdrs.update(headers)
    r = urllib.request.Request(url, data=raw, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8")
        try:
            return e.code, json.loads(text)
        except json.JSONDecodeError:
            return e.code, text


def sign_webhook(raw_body: bytes, secret: str) -> str:
    ts = str(int(time.time()))
    payload = f"{ts}.".encode("utf-8") + raw_body
    sig = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def main():
    # 1. Health check
    status, data = req("GET", "/health")
    print(f"1. GET /health -> {status} {data}")
    assert status == 200 and data.get("postgres") == "ok" and data.get("redis") == "ok"

    # 2. Eval actors (adjust payload if your eval.py uses different defaults)
    # 2. Eval actors
    status, actors = req(
        "POST",
        "/api/eval/actors",
        {
            "customers": 1,
            "restaurants": 1,
            "riders": 1,
            "near": {"lat": 17.4375, "lng": 78.4483},
            "rider_capacity": 2,
        },
    )
    print(f"2. POST /api/eval/actors -> {status}")
    assert status == 200, actors

    customer = actors["customers"][0]
    restaurant = actors["restaurants"][0]
    rider = actors["riders"][0]

    # 3. Put rider online near restaurant
    lat = restaurant.get("lat", 17.4375)
    lng = restaurant.get("lng", 78.4483)
    status, loc = req("POST", f"/api/riders/{rider['id']}/location", {"lat": lat, "lng": lng}, token=rider["token"])
    print(f"3. POST /api/riders/:id/location -> {status} {loc}")
    assert status == 200

    # 4. Idempotent order creation
    idem_key = f"live-smoke-{uuid.uuid4()}"
    order_body = {
        "restaurant_id": restaurant["id"],
        "items": [{"name": "Masala Dosa", "qty": 1, "price": 250.0}],
        "dropoff_lat": lat + 0.01,
        "dropoff_lng": lng + 0.01,
    }
    s1, o1 = req("POST", "/api/orders", order_body, token=customer["token"], headers={"Idempotency-Key": idem_key})
    s2, o2 = req("POST", "/api/orders", order_body, token=customer["token"], headers={"Idempotency-Key": idem_key})
    print(f"4. POST /api/orders idempotency -> {s1}/{s2} same_id={o1['id'] == o2['id']}")
    assert s1 == 201 and s2 == 200 and o1["id"] == o2["id"]
    order_id = o1["id"]

    # 5. Accept before payment must fail (409)
    status, err = req("POST", f"/api/orders/{order_id}/status", {"status": "ACCEPTED"}, token=restaurant["token"])
    print(f"5. Accept before payment -> {status} {err}")
    assert status == 409

    # 6. Payment webhook (bad sig -> 401, valid -> 200, replay -> 200 already_processed)
    wh_body = {
        "id": f"evt_{uuid.uuid4().hex}",
        "type": "payment.succeeded",
        "data": {
            "order_id": order_id,
            "amount": float(o1["total"]),
        },
    }
    raw_wh = json.dumps(wh_body).encode("utf-8")
    r_bad = urllib.request.Request(
        f"{BASE_URL}/api/payments/webhook",
        data=raw_wh,
        headers={"Content-Type": "application/json", "X-Signature": "t=0,v1=deadbeef"},
        method="POST",
    )
    try:
        urllib.request.urlopen(r_bad, timeout=20)
        raise AssertionError("Bad signature should have returned 401")
    except urllib.error.HTTPError as e:
        print(f"6a. Webhook bad sig -> {e.code}")
        assert e.code == 401

    sig_header = sign_webhook(raw_wh, WEBHOOK_SECRET)
    for label in ("6b. Webhook valid", "6c. Webhook replay"):
        r_ok = urllib.request.Request(
            f"{BASE_URL}/api/payments/webhook",
            data=raw_wh,
            headers={"Content-Type": "application/json", "X-Signature": sig_header},
            method="POST",
        )
        with urllib.request.urlopen(r_ok, timeout=20) as resp:
            print(f"{label} -> {resp.status} {resp.read().decode('utf-8')}")
            assert resp.status == 200

    # 7. Move order to READY (triggers ARQ dispatch_order on worker)
    for st in ("ACCEPTED", "READY"):
        status, res = req("POST", f"/api/orders/{order_id}/status", {"status": st}, token=restaurant["token"])
        print(f"7. Status -> {st}: {status}")
        assert status == 200, res

    # 8. Poll rider offers & accept
    offer = None
    for _ in range(15):
        status, offers_data = req("GET", f"/api/riders/{rider['id']}/offers", token=rider["token"])
        matches = [o for o in offers_data.get("offers", []) if o.get("order_id") == order_id]
        if matches:
            offer = matches[0]
            break
        time.sleep(1)
    assert offer is not None, "Timed out waiting for ARQ worker to create rider offer"
    print(f"8a. Offer received by rider: {offer['offer_id']}")

    status, acc = req(
        "POST",
        f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
        {},
        token=rider["token"],
    )
    print(f"8b. Accept offer -> {status} {acc}")
    assert status == 200

    # 9. Quick SSE snapshot check
    sse_req = urllib.request.Request(
        f"{BASE_URL}/api/orders/{order_id}/track",
        headers={"Authorization": f"Bearer {customer['token']}"},
    )
    with urllib.request.urlopen(sse_req, timeout=15) as resp:
        first_chunk = resp.readline().decode("utf-8").strip()
        second_chunk = resp.readline().decode("utf-8").strip()
        print(f"9. SSE open -> {resp.status} | {first_chunk} {second_chunk}")
        assert resp.status == 200

    # 10. AI Support check
    status, sup = req(
        "POST",
        "/api/support/ask",
        {"order_id": order_id, "question": "Where is my order?"},
        token=customer["token"],
    )
    print(f"10. AI Support DEBUG -> status={status} body={sup!r}")
    print(f"10. AI Support -> {status} tools={len(sup.get('tool_calls', []))}")
    assert status == 200 and len(sup.get("tool_calls", [])) > 0

    print("\nALL 10 LIVE CHECKS PASSED!")


if __name__ == "__main__":
    main()